# WS47: CUDA VMM Driver Compatibility, Quantized Allocator Warmup Bypass, and 16 GB VRAM Hybrid Offload Fallback

**Date**: 2026-11-30  
**Branch**: `feat/ws47-cuda-driver-compat-and-vram-fitting`  
**Status**: Completed  

## 1. Problem Statement & Production Telemetry

After deploying WS46 (`d8864f2`), activating Gemma 4 12B (`quantization_mode="nf4"`) failed with:

```text
RuntimeError: Operation not supported by CUDA driver [quantization=nf4, 4bit_active=True, dtype=torch.bfloat16, vram_free_before=13.69/15.77 GiB]
```

at `transformers.modeling_utils.caching_allocator_warmup`:
```python
_ = torch.empty(int(byte_count // 2), dtype=torch.float16, device=device, requires_grad=False)
```

### Root-Cause Breakdown
1. **CUDA VMM Driver Incompatibility (`PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True`)**:
   - WS46 introduced `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` in `llm_api/torch_compat.py` and `deploy/fabric_deploy.py` (`reason-inference.service`).
   - PyTorch's `expandable_segments` backend relies on CUDA Driver Virtual Memory Management APIs (`cuMemCreate` / `cuMemAddressReserve`), which raise `RuntimeError: Operation not supported by CUDA driver` (`CUDA_ERROR_NOT_SUPPORTED`) on WSL2 and certain Linux/NVIDIA driver combinations on the very first CUDA allocation (`torch.empty(...)` inside `caching_allocator_warmup`).
2. **Contiguous Pre-Allocation Hazard in `transformers.modeling_utils.caching_allocator_warmup` on `13.69 / 15.77 GiB` VRAM**:
   - The WS46 telemetry confirms `quantization=nf4`, `4bit_active=True`, and `dtype=torch.bfloat16` are now properly active, and that the host GPU has **`13.69 GiB` free out of `15.77 GiB` total** before model load (~`2.08 GiB` consumed by OS/display/system processes).
   - `transformers` 5.x clamps `caching_allocator_warmup` against `total_device_memory - 1.2 GiB` (`14.57 GiB`) rather than `free_device_memory` (`13.69 GiB`).
   - Furthermore, during dynamic BitsAndBytes 4-bit (`nf4`/`fp4`) or 8-bit loading, `convert_and_load_state_dict_in_model` materializes each shard tensor in `bfloat16` on `cuda:0` before quantizing it into `Params4bit` and releasing the `bfloat16` source tensor. Pre-allocating one monolithic `9–14 GiB` contiguous block in PyTorch's standard `cudaMalloc` caching allocator starves unreserved driver memory and causes tail-fragmentation OOMs when large terminal tensors (`embed_tokens`, `lm_head`, or `embed_tokens_per_layer`) are quantized.
3. **Tight Margin for Gemma 4 12B Per-Layer Embeddings (`~13.37 GiB` vs `13.69 GiB` Free VRAM)**:
   - Standard Gemma 4 12B in NF4 + BF16 occupies `~7.2–8.5 GiB` and fits comfortably in `13.69 GiB` once `expandable_segments` is removed and monolithic warmup is bypassed.
   - However, Gemma 4 variants with Per-Layer Embeddings (`embed_tokens_per_layer`) reach `~13.37 GiB`, leaving only `~0.32 GiB` margin below `13.69 GiB` free VRAM. If `device_map={"": 0}` still hits `torch.OutOfMemoryError`, `AIService.load_models()` should automatically retry with a 4-bit-aware GPU+CPU hybrid `device_map` (`llm_int8_enable_fp32_cpu_offload=True`) keeping ~11.5–12.2 GiB of hot `Linear4bit` layers on `cuda:0` and offloading overflow tables/layers to CPU RAM in `bfloat16`.

## 2. Specification & Architectural Changes

### 2.1 Remove & Actively Sanitize `expandable_segments` (`llm_api/torch_compat.py`, `deploy/fabric_deploy.py`)
- Remove `"PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True"` from `enforce_library_network_guardrails()` in `llm_api/torch_compat.py`.
- Add `sanitize_cuda_allocator_env()` in `llm_api/torch_compat.py` (invoked by `apply_torch_compatibility_shims()` prior to `torch` CUDA initialization):
  - Unless `VERBAL_ALLOW_CUDA_EXPANDABLE_SEGMENTS=1` is explicitly set, inspect both `PYTORCH_CUDA_ALLOC_CONF` and `PYTORCH_ALLOC_CONF` and strip any `expandable_segments:...` option while preserving any unrelated comma-separated allocator flags (or deleting the env var if empty). This guarantees immediate recovery even if an older systemd environment or `.env` file still exports `expandable_segments:True`.
- Remove `Environment=PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` and the `ExecStart` `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` assignment from `reason-inference.service` in `deploy/fabric_deploy.py`.

### 2.2 Smart `caching_allocator_warmup` Guard & `RAGService` CPU Pinning (`llm_api/torch_compat.py`, `background_resources/rag_service.py`)
- Enhance `patch_transformers_allocator_warmup()` in `llm_api/torch_compat.py`:
  - Bypass `caching_allocator_warmup` completely (without calling `torch.empty`) whenever:
    1. Dynamic quantization is active (`hf_quantizer is not None`), so layer-by-layer `bf16 -> nf4` conversion allocates right-sized pools incrementally without monolithic pool lock-in, OR
    2. Available GPU VRAM on any target CUDA device is `< 20 GiB` (consumer 8–16 GB cards where `total_device_memory - 1.2 GiB` exceeds `free_device_memory`).
  - When warmup does execute on `>= 20 GiB` unquantized setups, catch both `torch.OutOfMemoryError` and `RuntimeError` so warmup can never abort `from_pretrained`.
- In `background_resources/rag_service.py`, include `"inference"` alongside `("web", "worker", "scheduler")` when defaulting `HuggingFaceEmbeddings` to `device="cpu"` (unless `REASON_EMBEDDING_DEVICE` is explicitly configured), ensuring `reason-inference` reserves 100% of GPU VRAM for the primary LLM.

### 2.3 Automatic 4-Bit-Aware Hybrid GPU+CPU Offload Fallback on OOM (`llm_api/ai_service.py`)
- Add helper `_build_bnb_hybrid_offload_kwargs(...)` in `llm_api/ai_service.py`:
  - Triggered only when primary `device_map={"": 0}` raises `torch.OutOfMemoryError` (or CUDA OOM `RuntimeError`) on a CUDA BitsAndBytes (`nf4`, `fp4`, `int8`) load and `VERBAL_DISABLE_CPU_OFFLOAD_FALLBACK` is not set.
  - Flushes Python GC and `torch.cuda.empty_cache()`, queries fresh `torch.cuda.mem_get_info(0)` and Linux `/proc/meminfo` `MemAvailable`, reserves `1.5 GiB` of free VRAM for KV cache & activations (`gpu_budget_mib`), and allocates up to 80% of available host RAM (`cpu_budget_gib`).
  - Clones `BitsAndBytesConfig` with `llm_int8_enable_fp32_cpu_offload=True`.
  - Instantiates a zero-memory `meta` skeleton (`init_empty_weights()` + `AutoConfig.from_pretrained` + `AutoHfQuantizer.from_config` + `preprocess_model` + `tie_weights()`) and calls `transformers.modeling_utils._get_device_map(meta_model, "auto", max_memory={0: f"{gpu_budget_mib}MiB", "cpu": f"{cpu_budget_gib}GiB"}, hf_quantizer=hf_q)` so `Linear4bit` sizes are computed accurately and CPU-dispatched modules remain clean `bfloat16` `Linear`/embedding modules rather than unsupported CPU 4-bit modules.
  - Retries `AutoModelForCausalLM.from_pretrained` with the explicit `dict` `device_map` and logs the exact GPU vs CPU module split.

## 3. Verification Plan
1. Unit tests in `llm_api/tests.py` (`WS47CudaDriverCompatAndVRAMFittingTests` + updated WS46 test):
   - Verify `apply_torch_compatibility_shims()` does NOT set `expandable_segments:True` and actively strips inherited `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` (while preserving other flags like `max_split_size_mb:256`).
   - Verify `caching_allocator_warmup` is bypassed completely (never invoking inner `torch.empty` warmup) when `hf_quantizer` is provided or free VRAM `< 20 GiB`, and catches `RuntimeError` / `OutOfMemoryError` otherwise.
   - Verify `AIService.load_models()` retries automatically with hybrid GPU+CPU offload (`llm_int8_enable_fp32_cpu_offload=True` + explicit `dict` `device_map`) when primary `device_map={"": 0}` raises `torch.cuda.OutOfMemoryError`, and still surfaces rich `quant_diag` errors if the fallback also fails.
2. Deployment unit tests in `deploy/tests.py`:
   - Verify `reason-inference.service` does NOT contain `expandable_segments:True` in either `Environment=` or `ExecStart=`.
3. Full test execution via `../../py312/bin/python manage.py test llm_api deploy`.

# WS46: NF4 / 4-Bit Quantization Synchronization, Reload Signaling, and 16 GB VRAM Headroom Hardening

## Status
Completed (`feat/ws46-nf4-quantization-and-vram-headroom`)

## Background & Diagnosed Failure Mechanisms

When switching from Gemma 4 4B (`google/gemma-4-E4B-it`) to Gemma 4 12B (`google/gemma-4-12B-it`) on a 16 GB GPU with NF4 quantization and `load_in_4bit` requested, model loading fails due to excessive memory demand. Investigation across `llm_api`, `LocalAIModel`, and `transformers 5.21.0` revealed five compounding causes:

1. **Bidirectional `quantization_mode` vs `load_in_4bit` Admin Desync (`llm_api/models.py`)**:
   - `LocalAIModelAdmin` exposes both `quantization_mode` and the legacy `load_in_4bit` checkbox on the same form.
   - `LocalAIModel.save()` previously ran:
     ```python
     if not self.load_in_4bit and self.quantization_mode in [NF4, FP4]:
         self.quantization_mode = NONE
     elif self.load_in_4bit and self.quantization_mode == NONE:
         self.quantization_mode = NF4
     ```
   - **Failure A**: If a model record previously had `load_in_4bit = False` (e.g., from `none`, `int8`, `awq`, or `gguf_*`), selecting `4-bit NormalFloat (NF4)` in the Admin dropdown without also checking `load_in_4bit` caused `save()` to **silently overwrite `quantization_mode` back to `'none'`** (loading 12B unquantized in 16-bit = ~23–24 GiB VRAM).
   - **Failure B**: Conversely, if `quantization_mode` was `'awq'`, `'gptq'`, `'int8'`, or `'gguf_*'` and the user checked `load_in_4bit = True`, `save()` did not update `quantization_mode` to `NF4`, and `AIService.load_models()` ignored `load_in_4bit` completely—leaving `quantization_config = None` (~23–24 GiB unquantized load).

2. **Missing Reload Signal When Editing Active `LocalAIModel` or Retrying Failed `SystemConfiguration` (`llm_api/models.py`)**:
   - Updating `quantization_mode`, `load_in_4bit`, or `compute_dtype` on the `LocalAIModel` already assigned to `SystemConfiguration.active_local_model` never notified `reason-inference` (`/internal/reload-model/`).
   - Furthermore, re-saving `SystemConfiguration` when `active_local_model` was unchanged (`old_local_model == instance.active_local_model`) skipped `/internal/reload-model/` even if the inference server had failed its previous load (`model_loaded == False`).

3. **Omitted `dtype` When `quantization_config` Is Active (`llm_api/ai_service.py`)**:
   - `AIService.load_models()` only passed `torch_dtype` in the `else:` branch when `quantization_config is None`.
   - Because BitsAndBytes 4-bit only quantizes `nn.Linear` layers, non-quantized embeddings (`embed_tokens`: ~1B params; Gemma 4 `embed_tokens_per_layer` PLE tables: up to ~3.2B params), vision/audio embeddings, and norms rely on `dtype`. Passing `dtype=torch_dtype` (`bfloat16` / `float16`) unconditionally ensures non-quantized weights never inflate to `float32` (which doubles embedding VRAM from ~6 GiB to ~12 GiB on PLE architectures).

4. **CUDA Allocator Fragmentation & `transformers 5.21.0` Monolithic `caching_allocator_warmup` OOM (`llm_api/torch_compat.py`, `llm_api/ai_service.py`)**:
   - `AIService.load_models()` did not proactively purge `self.model` / `self.outline_pipeline` + `gc.collect()` + `torch.cuda.empty_cache()` inside `self._lock` prior to calling `from_pretrained`.
   - In `transformers 5.21.0`, `caching_allocator_warmup()` (`modeling_utils.py:5139`) clamps its pre-allocation buffer to `total_device_memory - 1.2 GiB` rather than `free_device_memory`, and calls `torch.empty(...)` as a single contiguous allocation without catching `torch.OutOfMemoryError`. On a 16 GB GPU where 1.5–2.5 GB is reserved by CUDA context/OS or fragmented after unloading a 4B model, that optional warmup step raises `OutOfMemoryError` before layer-by-layer 4-bit loading even starts.
   - Setting `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` and wrapping `caching_allocator_warmup` so warmup `OutOfMemoryError` degrades gracefully (clearing cache and proceeding to streaming 4-bit weight loading) eliminates false warmup OOMs.

5. **Opaque Quantization & VRAM Diagnostics**:
   - `reason-inference.log` and `AIService.load_error` did not report the resolved `quantization_mode`, `load_in_4bit`, `dtype`, `Linear4bit` module count, or free/total GPU VRAM before and after loading, forcing guesswork when diagnosing OOMs.

---

## Remediation Plan

1. **Full Removal of Redundant `load_in_4bit` Field (`llm_api/models.py`, `llm_api/admin.py`, Migration `0024`)**:
   - Removed the redundant `load_in_4bit` field from `LocalAIModel` (and `LocalAIModelAdmin`) so `quantization_mode` is the single, unambiguous source of truth, backed by a `RemoveField` migration and `loaddata --ignorenonexistent` in `restore_backup.sh` for old backup compatibility.
   - Track `_loaded_quantization_mode`, `_loaded_compute_dtype`, and `_loaded_hf_model_id` in `LocalAIModel.from_db()` and `save()` so updating precision/quantization/model ID on the currently active PyTorch model triggers `/internal/reload-model/` automatically.
   - Update `SystemConfigurationAdmin.save_model()` so re-saving `SystemConfiguration` with `hosting_backend == 'pytorch'` triggers `/internal/reload-model/` if `/internal/ping/` reports the model is not currently loaded.
   - Pruned unused native Cython wheels (`editdistance-0.6.2-cp310/cp313-*.whl`) from `resources/wheels/` and untracked redundant generated `staticfiles/` and `.idea/` directories from Git.

2. **Explicit `dtype`, `load_in_4bit` Fallback, Pre-Load VRAM Purge & Telemetry (`llm_api/ai_service.py`)**:
   - Proactively release any resident `self.model` / `self.outline_pipeline` and clear CUDA cache inside `load_models()` before `from_pretrained`.
   - Honor `load_in_4bit=True` as an NF4 fallback if `quantization_mode` was left on a non-PyTorch mode (e.g. `gguf_*`), and log explicit warnings for unsupported PyTorch quantization modes.
   - Pass `dtype=torch_dtype` alongside `quantization_config` on `AutoModelForCausalLM.from_pretrained`.
   - Log pre-load VRAM (`free / total GiB`), resolved quantization parameters, post-load `Linear4bit` / `Linear8bitLt` layer counts, and post-load VRAM allocation; attach `[quantization=..., 4bit_active=..., dtype=..., vram_free_before=...]` context to `load_error` on failure.

3. **CUDA Expandable Segments & Fault-Tolerant Warmup (`llm_api/torch_compat.py`, `deploy/fabric_deploy.py`)**:
   - Default `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` in `apply_torch_compatibility_shims()` and `reason-inference.service`.
   - Patch `transformers.modeling_utils.caching_allocator_warmup` idempotently so any `torch.OutOfMemoryError` during optional pre-allocation warmup logs a warning, calls `torch.cuda.empty_cache()`, and lets `from_pretrained` continue with streaming 4-bit quantization.

4. **Post-Reboot Stopped Container Handling (`start_background_services.sh`)**:
   - Handle stopped (`Exited`) containers created under legacy compose project `verbal` via `docker start` instead of colliding on container names.

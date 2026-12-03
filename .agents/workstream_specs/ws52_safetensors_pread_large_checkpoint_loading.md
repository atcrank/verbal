# WS52: Safetensors `pread` Streaming for Large Checkpoint Loading (Gemma 4 12B on Linux)

**Date**: 2026-12-03  
**Branch**: `feat/ws52-safetensors-pread-large-checkpoint-loading`  
**Status**: Completed  

## 1. Problem Statement

Activating `google/gemma-4-12B-it` on the PyTorch backend (NF4 or FP4, `4bit_active=True`, `dtype=bfloat16`, `13.68 GiB` VRAM free) failed with:

```text
unable to mmap 23919549408 bytes: Cannot allocate memory
```

at `AIService.load_models()` -> `_load_causal_lm_with_oom_fallback()`, while Gemma 4 4B loaded fine.

### Root Cause
- `23,919,549,408` bytes is the on-disk BF16 `.safetensors` checkpoint size, not a VRAM request. The failure is a **host virtual-memory `mmap` failure (`ENOMEM`)** raised before any tensor is read or quantized.
- `transformers 5.21.0` (`modeling_utils.py:4477-4486`) hardcodes `safe_open(..., backend="mmap")` on Linux and only uses `backend="pread"` on macOS (MPS) and Windows—precisely because mmap reserves commit charge for the entire file.
- Mapping ~8 GB (4B) fits under the host commit limit; mapping ~24 GB (12B) alongside PostgreSQL, Docker, Granian, and CUDA context does not.
- Because the error is a CPU-side `SafetensorError`/`OSError`, the WS47 CUDA OOM hybrid-offload fallback never triggers.
- `from_pretrained(disable_mmap=True)` is *not* a fix: `transformers 5.21.0` implements it as `_safe_load_bytes(fh.read())`, reading the whole 24 GB file into RAM.

## 2. Remediation

### 2.1 `patch_safetensors_pread_loading()` (`llm_api/torch_compat.py`)
- Wraps `safetensors.safe_open` as well as the `safe_open` symbol bound at import time inside `transformers.modeling_utils`, `transformers.modeling_layers`, and `transformers.integrations.accelerate`.
- Rewrites `backend="mmap"` (or unspecified backend) to `backend="pread"` so each tensor slice is streamed with positional reads, reserving no file-sized virtual mapping. Combined with `transformers` disabling the async loader thread pool during on-the-fly quantization, peak host RAM stays at roughly one tensor.
- Leaves explicit non-mmap backends untouched (e.g. MPS `pread` + `device="mps"`).
- Falls back to the original `safe_open` call if the installed `safetensors` rejects the `backend` keyword (`TypeError`) or `pread` (`ValueError`/`SafetensorError` mentioning backend).
- Idempotent (`_verbal_ws52_wrapped` marker) and returns native `safe_open` handles (context manager + hashable, as required by `all_pointer` in `transformers`).
- Override with `VERBAL_SAFETENSORS_BACKEND=mmap` to restore stock behaviour.

### 2.2 Activation
- Called from `apply_torch_compatibility_shims()` (when `transformers` is already imported).
- Called with `force_import=True` from `AIService.load_models()` immediately before `from_pretrained`, alongside `patch_transformers_allocator_warmup`.

## 3. Verification (`llm_api/tests.py::WS52SafetensorsPreadLoadingTests`)
1. Patch rebinds `transformers.modeling_utils.safe_open` / `modeling_layers.safe_open` and is idempotent.
2. `backend="mmap"` and missing backend are rewritten to `pread`; explicit MPS `pread` preserved.
3. `VERBAL_SAFETENSORS_BACKEND=mmap` opt-out leaves calls untouched.
4. `TypeError` from older `safetensors` falls back to the original call.
5. Real round-trip: a tiny `.safetensors` file loads through the patched symbol with correct tensors.
6. `AIService.load_models()` applies the patch before `from_pretrained`.

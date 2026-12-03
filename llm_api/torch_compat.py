"""
Runtime guardrails for PyTorch, transformers, and sentence-transformers under CUDA 12.8.

Why this module exists:
1. Unconditional `torchao` quarantine (unless `VERBAL_ALLOW_TORCHAO=1`):
   - Reason targets CUDA 12.8 (`torch>=2.6.0,<2.9.0`) and uses BitsAndBytes (`nf4`, `fp4`, `int8`),
     AWQ, GPTQ, or GGUF—never `torchao`. Rather than monkey-patching PyTorch 2.9+ FP8/C++ symbols
     onto older `torch` builds, `torchao` is uninstalled at deploy time and blocked at import time.
   - `torchao` uses lazy top-level imports in `torchao/__init__.py`, so a naive `try: import torchao`
     check succeeds at startup, leaving `transformers.utils.import_utils.is_torchao_available()` True.
   - Later, during Gemma 4 12B NF4 `from_pretrained(..., BitsAndBytesConfig(...))`, `transformers`
     imports `torchao.quantization` / `torchao.dtypes` (`AffineQuantizedTensor` subclass checks),
     which fails with C++ ABI errors against PyTorch 2.6–2.8 or conflicts with BitsAndBytes `Params4bit`.
   - In `reason-worker`, `sentence_transformers` also eagerly imports `transformers.trainer`, and
     `langchain_huggingface.HuggingFaceEmbeddings` catches ANY transitive `ImportError` (such as a
     broken `torchao` submodule) and rewrites it into the misleading message:
     `"Could not import sentence_transformers python package"`.
   - Setting `sys.modules["torchao"] = None` per PEP 451 makes `importlib.util.find_spec("torchao")`
     return `None` and halts any `import torchao` with `ModuleNotFoundError` without executing any
     `torchao` Python or C++ code, even if a transitive dependency reinstalled `torchao` in the venv.
2. CUDA allocator environment sanitization, library telemetry lockdown, `< 20 GiB` / quantized
   `caching_allocator_warmup` protection for 16 GB GPUs, and `safetensors` `pread` checkpoint
   streaming on Linux so multi-ten-GB BF16 checkpoints (e.g. Gemma 4 12B at 24 GB) do not fail
   host virtual-memory `mmap` commit checks before 4-bit quantization.
"""
import importlib
import logging
import os
import sys

logger = logging.getLogger(__name__)


def quarantine_torchao() -> None:
    """
    Blocks `torchao` imports process-wide via PEP 451 (`sys.modules['torchao'] = None`)
    unless `VERBAL_ALLOW_TORCHAO=1` is explicitly set in the environment.
    """
    allow_flag = os.environ.get("VERBAL_ALLOW_TORCHAO", "").strip().lower()
    if allow_flag in ("1", "true", "yes"):
        return

    # Purge any already-loaded torchao submodules and place the PEP 451 None sentinel
    for mod_name in list(sys.modules.keys()):
        if mod_name == "torchao" or mod_name.startswith("torchao."):
            if mod_name != "torchao":
                sys.modules.pop(mod_name, None)
    sys.modules["torchao"] = None

    # If `transformers` was already imported before this shim ran, also override its
    # availability helpers directly (since `transformers.utils` binds them at import time).
    tu_import = sys.modules.get("transformers.utils.import_utils")
    if tu_import is not None:
        tu_import.is_torchao_available = lambda *args, **kwargs: False
        if hasattr(tu_import, "_torchao_available"):
            tu_import._torchao_available = False

    tu_pkg = sys.modules.get("transformers.utils")
    if tu_pkg is not None and hasattr(tu_pkg, "is_torchao_available"):
        tu_pkg.is_torchao_available = lambda *args, **kwargs: False


def sanitize_cuda_allocator_env() -> None:
    """
    Removes `expandable_segments:...` from `PYTORCH_CUDA_ALLOC_CONF` and `PYTORCH_ALLOC_CONF`
    unless `VERBAL_ALLOW_CUDA_EXPANDABLE_SEGMENTS=1` is explicitly set.

    Why this is required:
    PyTorch's `expandable_segments:True` allocator relies on CUDA Driver Virtual Memory
    Management APIs (`cuMemCreate` / `cuMemAddressReserve`), which raise
    `RuntimeError: Operation not supported by CUDA driver` (`CUDA_ERROR_NOT_SUPPORTED`)
    on WSL2 and certain Linux NVIDIA driver configurations at the very first CUDA allocation.
    Sanitizing these variables before PyTorch initializes CUDA guarantees recovery even if
    an older shell, `.env`, or systemd unit exported `expandable_segments:True`.
    """
    allow_flag = os.environ.get("VERBAL_ALLOW_CUDA_EXPANDABLE_SEGMENTS", "").strip().lower()
    if allow_flag in ("1", "true", "yes"):
        return

    for var_name in ("PYTORCH_CUDA_ALLOC_CONF", "PYTORCH_ALLOC_CONF"):
        raw_val = os.environ.get(var_name)
        if not raw_val or "expandable_segments" not in raw_val.lower():
            continue
        kept_tokens = [
            token.strip()
            for token in raw_val.split(",")
            if token.strip() and not token.strip().lower().startswith("expandable_segments")
        ]
        if kept_tokens:
            os.environ[var_name] = ",".join(kept_tokens)
        else:
            os.environ.pop(var_name, None)


def enforce_library_network_guardrails() -> None:
    """
    Disables uncommanded third-party library telemetry, implicit token refresh calls,
    and Hugging Face Hub agent-harness registry probes (`/api/agent-harnesses`).

    Why this is required:
    - `huggingface_hub` (>= 1.x) invokes `detect_agent()` -> `_fetch_registry()` ->
      `GET {HF_ENDPOINT}/api/agent-harnesses` inside `build_hf_headers()` whenever
      `HF_HUB_DISABLE_TELEMETRY` is falsy. Against internal Artifactory mirrors, that
      endpoint returns HTTP 404, is never written to the disk cache, and repeats on
      every worker process that constructs Hub headers.
    - `huggingface_hub` also evaluates `constants.HF_HUB_DISABLE_TELEMETRY` and
      `constants.HF_HUB_DISABLE_IMPLICIT_TOKEN` at import time, so we set both the
      process environment variables AND the live module attributes / `_registry` sentinel.
    """
    telemetry_defaults = {
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "DISABLE_TELEMETRY": "1",
        "DO_NOT_TRACK": "1",
        "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
        "TRANSFORMERS_NO_ADVISORY_WARNINGS": "1",
        "UNSLOTH_DISABLE_STATISTICS": "1",
        "ANONYMIZED_TELEMETRY": "False",
        "SCARF_NO_ANALYTICS": "true",
        "LANGCHAIN_TRACING_V2": "false",
    }
    for env_key, env_val in telemetry_defaults.items():
        os.environ.setdefault(env_key, env_val)

    try:
        import huggingface_hub.constants as hf_constants
        hf_constants.HF_HUB_DISABLE_TELEMETRY = True
        hf_constants.HF_HUB_DISABLE_IMPLICIT_TOKEN = True
    except ImportError:
        pass

    try:
        import huggingface_hub.utils._detect_agent as detect_agent_mod
        detect_agent_mod._registry = {"standardEnvVars": [], "harnesses": {}}
    except ImportError:
        pass


# Below 20 GiB free VRAM, transformers' `total_device_memory - 1.2 GiB` clamp routinely
# exceeds actual `free_device_memory` (e.g., 14.57 GiB requested vs 13.69 GiB free on a 16 GB card).
_WARMUP_MIN_FREE_VRAM_BYTES = 20 * 1024 ** 3


def patch_transformers_allocator_warmup(force_import: bool = False) -> None:
    """
    Guards `transformers.modeling_utils.caching_allocator_warmup` against contiguous CUDA
    pre-allocation OOMs, tail fragmentation, and CUDA driver errors on 16 GB GPUs.

    Specifically:
    1. Skips monolithic warmup whenever `hf_quantizer` is active (e.g. BitsAndBytes NF4/FP4/INT8),
       preserving unreserved CUDA driver headroom for temporary BF16 -> 4-bit shard conversion.
    2. Skips monolithic warmup whenever free GPU VRAM is `< 20 GiB`, avoiding `transformers` 5.x's
       bug where `byte_count` is clamped to `total_device_memory - 1.2 GiB` instead of `free_device_memory`.
    3. Catches both `torch.OutOfMemoryError` and `RuntimeError` if warmup runs on larger unquantized GPUs.
    """
    if not force_import and "transformers.modeling_utils" not in sys.modules:
        return

    try:
        import torch
        import transformers.modeling_utils as mu
    except ImportError:
        return

    current_warmup = getattr(mu, "caching_allocator_warmup", None)
    if current_warmup is None or getattr(current_warmup, "_verbal_ws47_wrapped", False):
        return

    orig_warmup = getattr(current_warmup, "_verbal_inner_fn", current_warmup)

    def _safe_caching_allocator_warmup(*args, **kwargs):
        hf_quantizer = kwargs.get("hf_quantizer", args[2] if len(args) > 2 else None)
        if hf_quantizer is not None:
            logger.debug(
                "Skipping transformers contiguous CUDA allocator warmup for quantized load "
                "(preserving unreserved VRAM for incremental weight quantization)."
            )
            return None

        if torch.cuda.is_available():
            try:
                free_b, _total_b = torch.cuda.mem_get_info(0)
                if free_b < _WARMUP_MIN_FREE_VRAM_BYTES:
                    logger.debug(
                        "Skipping transformers contiguous CUDA allocator warmup on %.2f GiB free VRAM (< 20 GiB).",
                        free_b / (1024 ** 3),
                    )
                    return None
            except (RuntimeError, NotImplementedError, AttributeError):
                return None

        try:
            return _safe_caching_allocator_warmup._verbal_inner_fn(*args, **kwargs)
        except (torch.OutOfMemoryError, RuntimeError) as warmup_err:
            logger.warning(
                "⚠️ Skipping transformers contiguous CUDA allocator warmup (%s); "
                "proceeding with incremental layer-by-layer model loading.",
                warmup_err,
            )
            if torch.cuda.is_available():
                try:
                    torch.cuda.empty_cache()
                except RuntimeError:
                    pass
            return None

    _safe_caching_allocator_warmup._verbal_safe_wrapped = True
    _safe_caching_allocator_warmup._verbal_ws47_wrapped = True
    _safe_caching_allocator_warmup._verbal_inner_fn = orig_warmup
    mu.caching_allocator_warmup = _safe_caching_allocator_warmup


_SAFETENSORS_TRANSFORMERS_TARGETS = (
    "transformers.modeling_utils",
    "transformers.modeling_layers",
    "transformers.integrations.accelerate",
)


def _wrap_safe_open_for_pread(fn):
    """
    Wraps a `safetensors.safe_open` callable so default and `"mmap"` calls stream
    tensor slices via `backend="pread"` unless `VERBAL_SAFETENSORS_BACKEND=mmap`.
    """
    if fn is None or getattr(fn, "_verbal_ws52_wrapped", None) is True:
        return fn

    orig_fn = fn

    def _pread_safe_open(*args, **kwargs):
        inner = _pread_safe_open._verbal_inner_fn
        env_pref = os.environ.get("VERBAL_SAFETENSORS_BACKEND", "").strip().lower()
        if env_pref == "mmap":
            return inner(*args, **kwargs)

        requested_backend = kwargs.get("backend")
        target_backend = env_pref or "pread"
        if requested_backend is None or str(requested_backend).strip().lower() == "mmap":
            call_kwargs = {**kwargs, "backend": target_backend}
        else:
            call_kwargs = dict(kwargs)

        try:
            return inner(*args, **call_kwargs)
        except TypeError as exc:
            if "backend" not in call_kwargs or "backend" not in str(exc):
                raise
            logger.debug(
                "Installed safetensors.safe_open rejected 'backend' keyword (%s); "
                "retrying without 'backend'.",
                exc,
            )
            fallback_kwargs = {k: v for k, v in kwargs.items() if k != "backend"}
            return inner(*args, **fallback_kwargs)
        except Exception as exc:
            exc_msg = str(exc).lower()
            if call_kwargs.get("backend") != kwargs.get("backend") and (
                "pread" in exc_msg or "backend" in exc_msg
            ):
                logger.warning(
                    "safetensors.safe_open rejected backend=%r (%s); falling back to original call.",
                    call_kwargs.get("backend"),
                    exc,
                )
                return inner(*args, **kwargs)
            raise

    _pread_safe_open._verbal_ws52_wrapped = True
    _pread_safe_open._verbal_inner_fn = orig_fn
    return _pread_safe_open


def patch_safetensors_pread_loading(force_import: bool = False) -> None:
    """
    Rewrites `safetensors.safe_open` default / `"mmap"` calls to `backend="pread"` across
    `safetensors` and `transformers` loader modules so large BF16 checkpoints (such as
    `google/gemma-4-12B-it` at ~24 GB) stream one tensor slice at a time instead of failing
    with Linux/WSL2 `unable to mmap ... bytes: Cannot allocate memory` (`ENOMEM`).

    Set `VERBAL_SAFETENSORS_BACKEND=mmap` to opt out and restore stock `mmap` behavior.

    >>> calls = []
    >>> def fake_open(*args, **kwargs):
    ...     calls.append(kwargs.get("backend"))
    ...     return "ok"
    >>> wrapped = _wrap_safe_open_for_pread(fake_open)
    >>> wrapped("/tmp/x.safetensors", framework="pt", device="cpu", backend="mmap")
    'ok'
    >>> wrapped("/tmp/x.safetensors", framework="pt")
    'ok'
    >>> calls
    ['pread', 'pread']
    """
    try:
        import safetensors
    except ImportError:
        safetensors = None

    if safetensors is not None and hasattr(safetensors, "safe_open"):
        safetensors.safe_open = _wrap_safe_open_for_pread(safetensors.safe_open)

    for mod_name in _SAFETENSORS_TRANSFORMERS_TARGETS:
        mod = sys.modules.get(mod_name)
        if mod is None and force_import:
            try:
                mod = importlib.import_module(mod_name)
            except ImportError:
                continue
        if mod is not None and hasattr(mod, "safe_open"):
            mod.safe_open = _wrap_safe_open_for_pread(mod.safe_open)


def apply_torch_compatibility_shims() -> None:
    """
    Applies `torchao` import quarantine, CUDA allocator env sanitization, third-party
    telemetry/network guardrails, `< 20 GiB` / quantized allocator warmup protection,
    and `safetensors` `pread` checkpoint streaming.
    Idempotent and safe to invoke at early Django settings startup as well as service modules.
    """
    quarantine_torchao()
    sanitize_cuda_allocator_env()
    enforce_library_network_guardrails()
    patch_transformers_allocator_warmup(force_import=False)
    patch_safetensors_pread_loading(force_import=False)

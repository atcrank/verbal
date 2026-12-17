import logging
logger = logging.getLogger(__name__)

import os

# Guard: blank HF_ENDPOINT (from .env sourcing) breaks huggingface_hub's URL builder.
# Must be cleaned before any huggingface_hub import.
if not os.environ.get("HF_ENDPOINT"):
    os.environ.pop("HF_ENDPOINT", None)
import gc
import json
import requests
import re
from django.conf import settings

import torch
from .torch_compat import apply_torch_compatibility_shims
apply_torch_compatibility_shims()

from transformers import (
    AutoTokenizer,
    AutoModelForCausalLM,
    pipeline,
    BitsAndBytesConfig,
    GenerationConfig,
    StoppingCriteria,
    StoppingCriteriaList,
    TextIteratorStreamer,
)
import outlines
from outlines import models as outline_models

import spacy
from pydantic import BaseModel
import typing
import threading
import time
from dataclasses import dataclass, field

@dataclass
class GenerationMetrics:
    output_tokens: int = 0
    total_duration_ms: float = 0.0
    tokens_per_second: float = 0.0
    time_to_first_token_ms: float | None = None
    prompt_eval_tokens_per_second: float | None = None


class GenerationCancelledError(Exception):
    """Raised when an in-flight streaming LLM generation is cancelled by the user."""

    def __init__(self, partial_text: str = "", message: str = "Generation cancelled by user"):
        super().__init__(message)
        self.partial_text = partial_text


class _EventStoppingCriteria(StoppingCriteria):
    """Hugging Face StoppingCriteria that halts model.generate() as soon as cancel_event is set."""

    def __init__(self, cancel_event: threading.Event):
        self.cancel_event = cancel_event

    def __call__(self, input_ids, scores, **kwargs) -> bool:
        return self.cancel_event.is_set()

DEFAULT_CHAT_TEMPLATE = (
    "{% for message in messages %}"
    "{{ '<|im_start|>' + message['role'] + '\n' + message['content'] + '<|im_end|>\n' }}"
    "{% endfor %}"
    "{% if add_generation_prompt %}{{ '<|im_start|>assistant\n' }}{% endif %}"
)

_last_generation_metrics = threading.local()

def get_last_generation_metrics() -> GenerationMetrics | None:
    return getattr(_last_generation_metrics, 'metrics', None)

def _extract_text_from_content(content) -> str:
    """Extracts plain text from either string or multimodal list message content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return str(content or "")


def _merge_message_content(first, second):
    """Merges string or OpenAI multimodal list message contents without type errors."""
    if isinstance(first, list) or isinstance(second, list):
        blocks = []
        for item in (first, second):
            if isinstance(item, list):
                blocks.extend(item)
            elif item:
                text_val = str(item)
                if text_val.strip():
                    blocks.append({"type": "text", "text": text_val})
        return blocks
    first_str = str(first or "")
    second_str = str(second or "")
    if first_str and second_str:
        return f"{first_str}\n\n{second_str}"
    return first_str or second_str


def _sanitize_messages(msgs):
    if not isinstance(msgs, list):
        return msgs
    sanitized = []
    sys_parts = []
    seen_non_system = False
    for m in msgs:
        role = m.get('role')
        if role == 'system':
            content = _extract_text_from_content(m.get('content', '')).strip()
            if not seen_non_system:
                if content and content not in sys_parts:
                    sys_parts.append(content)
            elif content:
                # Preserve mid-conversation system observations (e.g. tool outputs, summaries) in chronological order
                sanitized.append({'role': 'user', 'content': content})
        else:
            seen_non_system = True
            sanitized.append(dict(m))

    sys_prompt = "\n\n---\n\n".join(sys_parts).strip()
    if sys_prompt:
        if sanitized and sanitized[0].get('role') == 'user':
            sanitized[0]['content'] = _merge_message_content(sys_prompt, sanitized[0].get('content', ''))
        else:
            sanitized.insert(0, {'role': 'user', 'content': sys_prompt})

    # Merge consecutive roles for strict alternating templates like Gemma
    merged = []
    for m in sanitized:
        if merged and merged[-1].get('role') == m.get('role'):
            merged[-1]['content'] = _merge_message_content(merged[-1].get('content', ''), m.get('content', ''))
        else:
            merged.append(dict(m))
    return merged

nlp = spacy.blank("en")
nlp.add_pipe("sentencizer")

if torch.cuda.is_available():
    logger.info('✅ Success! PyTorch can see the GPU.')
    device_count = torch.cuda.device_count()

    # Get the compute capability of the primary GPU (device 0)
    major, minor = torch.cuda.get_device_capability(0)

    # Turing architecture (like 1660 Ti) is 7.5. Ampere (30-series) and newer are 8.0+.
    # Flash Attention 2 is only well-supported on Compute Capability 8.0 and higher.
    if major < 8:
        logger.info(f'⚠️ GPU with old compute capability ({major}.{minor}) detected. Disabling Flash Attention for compatibility.')
        torch.backends.cuda.enable_flash_sdp(False)
        torch.backends.cuda.enable_mem_efficient_sdp(False)
        torch.backends.cuda.enable_math_sdp(True)  # Use the math kernel as a fallback

    logger.info(f'CUDA Devices Available: {device_count}')
    for i in range(device_count):
        logger.info(f'Device {i}: {torch.cuda.get_device_name(i)}')
    # This shows the CUDA version PyTorch was built with
    logger.info(f'PyTorch was built with CUDA version: {torch.version.cuda}')
else:
    logger.info('❌ Failure. PyTorch cannot see the GPU.')


def _get_available_system_ram_gib() -> int:
    """Returns 80% of available host RAM in GiB (minimum 8 GiB) using /proc/meminfo."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as mem_f:
            for line in mem_f:
                if line.startswith("MemAvailable:"):
                    kib = int(line.split()[1])
                    avail_bytes = kib * 1024
                    return max(8, int((avail_bytes * 0.80) // (1024 ** 3)))
    except (OSError, ValueError, IndexError):
        pass
    return 16


def _is_cuda_oom_error(err: BaseException) -> bool:
    """Identifies PyTorch CUDA out-of-memory exceptions across OutOfMemoryError and RuntimeError."""
    if isinstance(err, torch.OutOfMemoryError):
        return True
    if isinstance(err, RuntimeError) and "out of memory" in str(err).lower():
        return True
    return False


def _clone_bnb_config_for_cpu_offload(quantization_config: BitsAndBytesConfig) -> BitsAndBytesConfig:
    """Clones a BitsAndBytesConfig with `llm_int8_enable_fp32_cpu_offload=True` for hybrid GPU+CPU placement."""
    if getattr(quantization_config, "load_in_4bit", False):
        return BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type=getattr(quantization_config, "bnb_4bit_quant_type", "nf4"),
            bnb_4bit_use_double_quant=getattr(quantization_config, "bnb_4bit_use_double_quant", True),
            bnb_4bit_compute_dtype=getattr(quantization_config, "bnb_4bit_compute_dtype", torch.bfloat16),
            llm_int8_enable_fp32_cpu_offload=True,
        )
    return BitsAndBytesConfig(
        load_in_8bit=True,
        llm_int8_enable_fp32_cpu_offload=True,
    )


def _infer_bnb_hybrid_device_map(
    model_id: str,
    quantization_config: BitsAndBytesConfig,
    torch_dtype: torch.dtype,
    local_files_only: bool = True,
    token: str | None = None,
) -> dict:
    """
    Computes an explicit 4-bit/8-bit-aware GPU+CPU `device_map` dictionary on a zero-memory
    `meta` skeleton so `from_pretrained` keeps hot `Linear4bit` layers on `cuda:0` within
    safe free VRAM while keeping CPU-offloaded modules (e.g. Gemma 4 `embed_tokens_per_layer`
    or tail layers) in native 16-bit precision.
    """
    from accelerate import init_empty_weights
    from transformers import AutoConfig
    from transformers.modeling_utils import _get_device_map
    from transformers.quantizers import AutoHfQuantizer

    free_b, total_b = torch.cuda.mem_get_info(0)
    # Reserve 1.5 GiB headroom on GPU 0 for KV cache, activations, and temporary quantization shards
    headroom_b = int(1.5 * (1024 ** 3))
    gpu_budget_mib = max(1024, int((free_b - headroom_b) // (1024 ** 2)))
    cpu_budget_gib = _get_available_system_ram_gib()
    max_memory = {0: f"{gpu_budget_mib}MiB", "cpu": f"{cpu_budget_gib}GiB"}
    logger.info(
        "🧭 Computing 4-bit-aware GPU+CPU hybrid device_map for '%s' "
        "(VRAM free=%.2f/%.2f GiB -> GPU budget=%d MiB, CPU budget=%d GiB)...",
        model_id,
        free_b / (1024 ** 3),
        total_b / (1024 ** 3),
        gpu_budget_mib,
        cpu_budget_gib,
    )

    cfg = AutoConfig.from_pretrained(model_id, local_files_only=local_files_only, token=token)
    hf_q = AutoHfQuantizer.from_config(quantization_config, pre_quantized=False)
    with init_empty_weights():
        meta_model = AutoModelForCausalLM.from_config(cfg, dtype=torch_dtype)
        hf_q.preprocess_model(model=meta_model, dtype=torch_dtype, device_map="auto")
    meta_model.tie_weights()
    device_map = _get_device_map(meta_model, "auto", max_memory=max_memory, hf_quantizer=hf_q)
    del meta_model
    return dict(device_map)


class AIService:
    """A singleton to hold all our AI models and data."""
    class DefaultOutlineResponse(BaseModel):
        response_content: str

    _IMPORT_TIME_ROLE = getattr(settings, "VERBAL_ROLE", "standalone")
    role = _IMPORT_TIME_ROLE
    inference_url = getattr(settings, "INFERENCE_URL", "http://127.0.0.1:8001/api/llm")
    model_id = None
    model = None
    load_state = "idle"
    loading_model_id = None
    load_started_at = None
    load_error = None
    classifier = None
    outline_pipeline = None
    terminators = None
    embedding_model = None
    tokenizer = None
    default_outline_response = DefaultOutlineResponse
    _generator_cache = {}
    _lock = threading.RLock()  # "Reentrant thread lock"

    def __init__(self):
        cls_role = self.__class__.role
        if cls_role == self.__class__._IMPORT_TIME_ROLE:
            self.role = getattr(settings, "VERBAL_ROLE", cls_role)
        else:
            self.role = cls_role
        self.inference_url = getattr(settings, "INFERENCE_URL", self.__class__.inference_url)
        self._lock = threading.RLock()
        self._generator_cache = {}
        self.load_state = "idle"
        self.loading_model_id = None
        self.load_started_at = None
        self.load_error = None

    def run_model_load_safely(self):
        """
        Thread-safe model loader wrapper used by startup and reload background threads.
        Tracks explicit load_state ('loading' -> 'loaded'|'idle'|'error'), logs exceptions,
        and closes thread-local database connections on exit.
        """
        from django.db import connections
        self.load_state = "loading"
        self.load_started_at = time.monotonic()
        self.load_error = None
        with self._lock:
            try:
                self.load_models()
            except Exception as exc:
                self.load_state = "error"
                if not self.load_error:
                    self.load_error = f"{type(exc).__name__}: {exc}"
                self.model = None
                self.outline_pipeline = None
                logger.exception(f"❌ Background AI model load failed: {self.load_error}")
            finally:
                self.loading_model_id = None
                try:
                    for conn in connections.all():
                        if not conn.in_atomic_block:
                            conn.close()
                except Exception:
                    pass



    def _resolve_tokenizer_source(self, config) -> tuple[str | None, bool]:
        """
        Determines ``(tokenizer_id, allow_remote)`` for CPU/inference tokenization.

        Enforces strict local-cache-only resolution (`allow_remote=False`) unless
        `settings.ALLOW_UNCOMMANDED_HF_DOWNLOADS` is explicitly enabled, ensuring
        web/worker/inference processes never make uncommanded Hugging Face HTTP calls.
        """
        client_roles = ("web", "worker", "scheduler")
        allow_remote_default = bool(getattr(settings, "ALLOW_UNCOMMANDED_HF_DOWNLOADS", False))

        # When running in inference or standalone mode with PyTorch backend,
        # we ALWAYS require the tokenizer matching the active PyTorch model.
        if (
            self.role not in client_roles
            and config
            and config.hosting_backend == "pytorch"
            and config.active_local_model
        ):
            return config.active_local_model.hf_model_id, False

        if self.model_id and self.role not in client_roles:
            return self.model_id, allow_remote_default

        if config and getattr(config, "system_tokenizer", None):
            return config.system_tokenizer.hf_model_id, allow_remote_default

        if (
            config
            and getattr(config, "use_mini_model_for_utilities", True)
            and (getattr(config, "active_mini_model_id", None) or config.hosting_backend == "llamacpp")
        ):
            return None, False

        if config and config.hosting_backend == "pytorch" and config.active_local_model:
            return config.active_local_model.hf_model_id, False

        if config and config.hosting_backend == "vllm" and config.active_vllm_model:
            return config.active_vllm_model.hf_model_id, False

        return "google/gemma-4-E2B-it", False

    def load_models(self, target_local_model=None):
        from .diagnostics import check_hf_model_cached, load_hf_with_cache_first

        self.load_state = "loading"
        self.load_started_at = time.monotonic()
        self.load_error = None

        token = os.getenv("HF_TOKEN")
        self.model_id = None
        config = None

        try:
            from .models import SystemConfiguration
            config = SystemConfiguration.get_solo()
            if target_local_model is not None:
                self.model_id = target_local_model.hf_model_id
                self.loading_model_id = self.model_id
                self.active_local_model_id = target_local_model.pk
                logger.info(
                    "📂 WS54 node-local load requested for LocalAIModel(id=%s): %s",
                    target_local_model.pk,
                    self.model_id,
                )
            elif config:
                if config.active_mini_model:
                    logger.info(f"CPU Mini-Model configured: {config.active_mini_model.name} ({config.active_mini_model.gguf_filename})")

                if config.hosting_backend == 'vllm':
                    logger.info('📂 System Config: vLLM is enabled. Bypassing PyTorch load.')
                elif config.hosting_backend == 'ollama':
                    logger.info('📂 System Config: Ollama is enabled. Bypassing PyTorch load.')
                elif config.hosting_backend == 'llamacpp':
                    logger.info('📂 System Config: llama.cpp is enabled. Bypassing PyTorch load.')
                elif config.hosting_backend == 'pytorch' and config.active_local_model:
                    self.model_id = config.active_local_model.hf_model_id
                    self.loading_model_id = self.model_id
                    self.active_local_model_id = config.active_local_model_id
                    logger.info(f'📂 System Config requests PyTorch load for: {self.model_id}')
        except Exception as e:
            self.load_state = "error"
            self.load_error = f"{type(e).__name__}: {e}"
            logger.error(f"❌ Failed to read SystemConfiguration during model load: {self.load_error}", exc_info=True)
            raise

        tokenizer_id, allow_remote_tok = self._resolve_tokenizer_source(config)
        if tokenizer_id is None:
            logger.info("⏭️ Bypassing Hugging Face tokenizer load (CPU Mini-Model active for utilities).")
            self.tokenizer = None
        else:
            logger.info(f'⚙️ Loading CPU tokenizer: {tokenizer_id} (allow_remote={allow_remote_tok})')
            try:
                self.tokenizer = load_hf_with_cache_first(
                    AutoTokenizer.from_pretrained,
                    tokenizer_id,
                    allow_remote=allow_remote_tok,
                    token=token,
                )
                if self.tokenizer.pad_token_id is None:
                    self.tokenizer.pad_token_id = self.tokenizer.eos_token_id
                if getattr(self.tokenizer, 'chat_template', None) is None:
                    logger.info(f"Tokenizer '{tokenizer_id}' has no chat_template defined; injecting default fallback ChatML template.")
                    self.tokenizer.chat_template = DEFAULT_CHAT_TEMPLATE
            except Exception as e:
                logger.warning(
                    f"⚠️ Could not load Hugging Face tokenizer '{tokenizer_id}' ({e}). "
                    "Token counting will use the CPU Mini-Model (llama.cpp) or fast character estimation."
                )
                self.tokenizer = None

        if self.role in ("web", "worker", "scheduler"):
            logger.info(f'💻 Running in proxy mode (Role: {self.role}). Tokenizer step complete, bypassing heavy LLM load.')
            self.load_state = "idle"
            self.loading_model_id = None

            # Verify HTTP connection
            try:
                ping_url = f"{self.inference_url.rstrip('/')}/internal/ping/"
                res = requests.get(ping_url, timeout=3.0)
                res.raise_for_status()
                logger.info('✅ Successfully connected to inference server.')
            except requests.exceptions.RequestException as e:
                logger.info(f'⚠️ WARNING: Cannot connect to inference server at {self.inference_url}. Ensure it is running! Error: {e}')
            return

        if not self.model_id:
            logger.info('🛑 No Local AI Model selected in System Configuration. Bypassing PyTorch to save VRAM.')
            self.load_state = "idle"
            self.loading_model_id = None
            return

        logger.info(f'Loading AI model {self.model_id} into memory...')
        self.loading_model_id = self.model_id

        # Proactively release any previously resident PyTorch model / Outlines wrapper and
        # flush CUDA cache so switching models (e.g. 4B -> 12B on 16 GB VRAM) starts clean.
        if getattr(self, "model", None) is not None or getattr(self, "outline_pipeline", None) is not None:
            logger.info("🧹 Releasing previously loaded PyTorch model from VRAM before loading new weights...")
            self.model = None
            self.outline_pipeline = None
        self._generator_cache.clear()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            if hasattr(torch.cuda, "ipc_collect"):
                torch.cuda.ipc_collect()

        from .torch_compat import (
            patch_safetensors_pread_loading,
            patch_transformers_allocator_warmup,
        )
        patch_transformers_allocator_warmup(force_import=True)
        patch_safetensors_pread_loading(force_import=True)

        quant_mode = "nf4"
        compute_dtype_pref = "auto"
        effective_local_model = target_local_model or (config.active_local_model if config else None)
        if effective_local_model:
            quant_mode = getattr(effective_local_model, 'quantization_mode', 'nf4') or 'nf4'
            compute_dtype_pref = getattr(effective_local_model, 'compute_dtype', 'auto') or 'auto'

        # Determine compute dtype
        compute_dtype = torch.float16
        if compute_dtype_pref == "bfloat16":
            compute_dtype = torch.bfloat16
        elif compute_dtype_pref == "float32":
            compute_dtype = torch.float32
        elif compute_dtype_pref == "float16":
            compute_dtype = torch.float16
        elif compute_dtype_pref == "auto":
            if torch.cuda.is_available() and torch.cuda.is_bf16_supported():
                compute_dtype = torch.bfloat16
                logger.info('Hardware supports bfloat16, using it for compute.')

        if quant_mode not in ("nf4", "fp4", "int8", "none", "awq", "gptq"):
            logger.warning(
                "⚠️ Model '%s' has non-PyTorch quantization_mode='%s'; "
                "falling back to unquantized %s for PyTorch backend.",
                self.model_id,
                quant_mode,
                compute_dtype,
            )
            quant_mode = "none"

        # Configure Quantization
        quantization_config = None
        torch_dtype = compute_dtype
        if torch.cuda.is_available():
            if quant_mode == "nf4":
                logger.info("Applying BitsAndBytes 4-bit NormalFloat (NF4) quantization.")
                quantization_config = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_use_double_quant=True,
                    bnb_4bit_compute_dtype=compute_dtype
                )
            elif quant_mode == "fp4":
                logger.info("Applying BitsAndBytes 4-bit Float (FP4) quantization.")
                quantization_config = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="fp4",
                    bnb_4bit_use_double_quant=True,
                    bnb_4bit_compute_dtype=compute_dtype
                )
            elif quant_mode == "int8":
                logger.info("Applying BitsAndBytes 8-bit quantization.")
                quantization_config = BitsAndBytesConfig(
                    load_in_8bit=True
                )
            elif quant_mode in ["none", "awq", "gptq"]:
                logger.info(f"Loading model without BitsAndBytes quantization (mode: {quant_mode}, dtype: {torch_dtype}).")
                quantization_config = None

        vram_free_gib = None
        vram_total_gib = None
        if torch.cuda.is_available():
            try:
                free_b, total_b = torch.cuda.mem_get_info(0)
                vram_free_gib = free_b / (1024 ** 3)
                vram_total_gib = total_b / (1024 ** 3)
                logger.info(
                    "📊 Pre-load GPU state for '%s': quantization=%s (4bit_active=%s), dtype=%s, "
                    "VRAM free=%.2f/%.2f GiB",
                    self.model_id,
                    quant_mode,
                    bool(quantization_config and getattr(quantization_config, "load_in_4bit", False)),
                    torch_dtype,
                    vram_free_gib,
                    vram_total_gib,
                )
            except Exception:
                pass

        device_map = {"": 0} if torch.cuda.is_available() else "cpu"
        # Always pass `dtype` explicitly (even when `quantization_config` is active) so
        # non-quantized parameters (embeddings, Gemma 4 per-layer embeddings, vision/audio
        # projectors, RMSNorms) use 16-bit compute precision rather than defaulting to FP32.
        load_kwargs = {
            "device_map": device_map,
            "low_cpu_mem_usage": True,
            "dtype": torch_dtype,
            "token": token,
        }
        if quantization_config is not None:
            load_kwargs["quantization_config"] = quantization_config

        is_4bit_active = bool(quantization_config and getattr(quantization_config, "load_in_4bit", False))
        vram_diag_suffix = (
            f", vram_free_before={vram_free_gib:.2f}/{vram_total_gib:.2f} GiB"
            if vram_free_gib is not None and vram_total_gib is not None
            else ""
        )
        quant_diag = f"[quantization={quant_mode}, 4bit_active={is_4bit_active}, dtype={torch_dtype}{vram_diag_suffix}]"

        self.load_error = None
        cache_status = check_hf_model_cached(self.model_id)

        def _load_causal_lm_with_oom_fallback(attempt_kwargs: dict, *, local_only: bool):
            try:
                return AutoModelForCausalLM.from_pretrained(self.model_id, **attempt_kwargs)
            except Exception as primary_err:
                disable_fallback = os.environ.get("VERBAL_DISABLE_CPU_OFFLOAD_FALLBACK", "").strip().lower() in (
                    "1",
                    "true",
                    "yes",
                )
                if (
                    disable_fallback
                    or not torch.cuda.is_available()
                    or quantization_config is None
                    or not _is_cuda_oom_error(primary_err)
                ):
                    raise

                logger.warning(
                    "⚠️ Primary all-GPU load for '%s' exceeded free VRAM (%s). "
                    "Flushing CUDA cache and retrying with 4-bit-aware GPU+CPU hybrid offload...",
                    self.model_id,
                    primary_err,
                )
                gc.collect()
                torch.cuda.empty_cache()

                hybrid_qcfg = _clone_bnb_config_for_cpu_offload(quantization_config)
                hybrid_device_map = _infer_bnb_hybrid_device_map(
                    model_id=self.model_id,
                    quantization_config=hybrid_qcfg,
                    torch_dtype=torch_dtype,
                    local_files_only=local_only,
                    token=token,
                )
                hybrid_kwargs = dict(attempt_kwargs)
                hybrid_kwargs["device_map"] = hybrid_device_map
                hybrid_kwargs["quantization_config"] = hybrid_qcfg
                loaded_model = AutoModelForCausalLM.from_pretrained(self.model_id, **hybrid_kwargs)

                hf_map = getattr(loaded_model, "hf_device_map", None) or hybrid_device_map
                gpu_mods = sum(1 for dev in hf_map.values() if dev not in ("cpu", "disk", "meta"))
                cpu_mods = sum(1 for dev in hf_map.values() if dev == "cpu")
                logger.info(
                    "✅ Hybrid GPU+CPU offload succeeded for '%s' (GPU modules=%d, CPU offloaded modules=%d).",
                    self.model_id,
                    gpu_mods,
                    cpu_mods,
                )
                return loaded_model

        try:
            # First attempt loading with local_files_only=True to prevent uncommanded Artifactory / Hugging Face queries
            # (which causes 404 errors on adapter_config.json on mirrors).
            local_kwargs = dict(load_kwargs)
            local_kwargs["local_files_only"] = True
            logger.info(f"Attempting to load PyTorch model '{self.model_id}' with local_files_only=True {quant_diag}...")
            self.model = _load_causal_lm_with_oom_fallback(local_kwargs, local_only=True)
            n_4bit = sum(1 for _, m in self.model.named_modules() if m.__class__.__name__ == "Linear4bit")
            n_8bit = sum(1 for _, m in self.model.named_modules() if m.__class__.__name__ == "Linear8bitLt")
            post_vram = ""
            if torch.cuda.is_available():
                try:
                    alloc_gib = torch.cuda.memory_allocated(0) / (1024 ** 3)
                    free_after_b, total_after_b = torch.cuda.mem_get_info(0)
                    post_vram = (
                        f", CUDA allocated={alloc_gib:.2f} GiB "
                        f"(free={free_after_b / (1024 ** 3):.2f}/{total_after_b / (1024 ** 3):.2f} GiB)"
                    )
                except Exception:
                    pass
            logger.info(
                f"✅ Loaded '{self.model_id}' from local cache "
                f"(Linear4bit={n_4bit}, Linear8bitLt={n_8bit}{post_vram})."
            )
        except Exception as local_err:
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            allow_uncommanded_remote = bool(getattr(settings, "ALLOW_UNCOMMANDED_HF_DOWNLOADS", False))
            if cache_status.cached_on_disk or not allow_uncommanded_remote:
                # Either model weights ARE cached locally (so local_err is a genuine OOM/ABI/dtype failure)
                # OR uncommanded runtime Hub downloads are disabled by policy (default).
                self.load_state = "error"
                self.loading_model_id = None
                if cache_status.cached_on_disk:
                    self.load_error = f"{type(local_err).__name__}: {str(local_err)} {quant_diag}"
                    logger.exception(f"❌ Failed to load cached PyTorch model '{self.model_id}': {self.load_error}")
                else:
                    self.load_error = (
                        f"{type(local_err).__name__}: {str(local_err)} "
                        f"(model '{self.model_id}' is not present in local HF_HOME cache; "
                        f"download it explicitly via Model Admin before activating) {quant_diag}"
                    )
                    logger.error(f"❌ Refusing uncommanded remote download for '{self.model_id}': {self.load_error}")
                self.model = None
                self.outline_pipeline = None
                raise
            logger.info(f"Local cache load for '{self.model_id}' failed ({local_err}); attempting remote/mirror fetch...")
            try:
                self.model = _load_causal_lm_with_oom_fallback(load_kwargs, local_only=False)
            except Exception as remote_err:
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                self.load_state = "error"
                self.loading_model_id = None
                self.load_error = f"{type(remote_err).__name__}: {str(remote_err)} {quant_diag}"
                logger.exception(f"❌ Failed to load PyTorch model '{self.model_id}': {self.load_error}")
                self.model = None
                self.outline_pipeline = None
                raise

        if self.tokenizer is not None:
            pad_id = getattr(self.tokenizer, 'pad_token_id', None) or getattr(self.tokenizer, 'eos_token_id', None)
            if pad_id is not None:
                self.model.config.pad_token_id = pad_id
            logger.info(" ".join([str(x) for x in ['✅ LLM model loaded successfully.', type(self.model)]]))

            self.outline_pipeline = outline_models.Transformers(self.model, self.tokenizer)
            logger.info(" ".join([str(x) for x in ['✅ Outline llm wrapper loaded', type(self.outline_pipeline)]]))

            terminators = [self.tokenizer.eos_token_id] if getattr(self.tokenizer, 'eos_token_id', None) is not None else []
            candidate_terminators = ["<|eot_id|>", "<|im_end|>", "<turn|>", "<end_of_turn>", "</s>", "<|endoftext|>"]
            for token_str in candidate_terminators:
                tok_id = self.tokenizer.convert_tokens_to_ids(token_str)
                if (
                    tok_id is not None
                    and tok_id != getattr(self.tokenizer, 'unk_token_id', None)
                    and tok_id != getattr(self.tokenizer, 'pad_token_id', None)
                ):
                    terminators.append(tok_id)
                    
            self.terminators = list(set(t for t in terminators if t is not None))
            logger.info(f"Registered {len(self.terminators)} turn terminator token(s): {self.terminators}")
        else:
            logger.warning(f"No tokenizer loaded for model '{self.model_id}'; Outline wrapper and terminator registration deferred.")
            self.terminators = []

        self.load_state = "loaded"
        self.loading_model_id = None
        logger.info('✅ AI models loaded successfully.')

    def unload_models(self):
        """Frees VRAM for model switching."""
        logger.info('🗑️ Unloading AI models...')
        self.load_error = None
        self.load_state = "idle"
        self.loading_model_id = None
        if hasattr(self, 'model') and self.model is not None:
            del self.model
        if hasattr(self, 'outline_pipeline') and self.outline_pipeline is not None:
            del self.outline_pipeline
        self._generator_cache.clear()
        self.model = None
        self.outline_pipeline = None
        
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            if hasattr(torch.cuda, 'ipc_collect'):
                torch.cuda.ipc_collect()
        logger.info('✅ VRAM cleared.')

    def set_active_adapter(self, adapter_path: str = None, adapter_name: str = None):
        """Swaps the active LoRA adapter on the loaded PyTorch model."""
        if not self.model or self.role in ("web", "worker", "scheduler"):
            return
            
        if not adapter_path and not adapter_name:
            # Disable adapter if none is requested
            if hasattr(self.model, "disable_adapters"):
                try:
                    self.model.disable_adapters()
                except Exception as e:
                    logger.debug(f"Could not disable adapters (perhaps none loaded): {e}")
            return
            
        # If model doesn't support PEFT natively, it might need to be wrapped.
        # But bitsandbytes models loaded via AutoModelForCausalLM usually support load_adapter if peft is installed.
        if not hasattr(self.model, "load_adapter"):
            logger.error("Model does not support PEFT adapters natively. Ensure 'peft' is installed.")
            return
            
        try:
            # If it's already loaded, just set it
            if hasattr(self.model, "active_adapters") and adapter_name in self.model.peft_config:
                self.model.set_adapter(adapter_name)
            else:
                # Load from disk/hub
                self.model.load_adapter(adapter_path, adapter_name=adapter_name)
                self.model.set_adapter(adapter_name)
            logger.info(f"✅ Successfully activated LoRA adapter: {adapter_name}")
        except Exception as e:
            logger.error(f"Failed to load adapter {adapter_name} from {adapter_path}: {e}")

    def _extract_prompts(self, messages):
        if isinstance(messages, str):
            return "", messages
        system_prompt = ""
        user_prompt = ""
        for m in messages:
            if isinstance(m, dict):
                role = m.get('role')
                raw_content = m.get('content', '')
            else:
                role = getattr(m, 'role', '') or getattr(m, 'type', '')
                raw_content = getattr(m, 'content', '')
            text_content = _extract_text_from_content(raw_content)
            if role == 'system':
                system_prompt += text_content + "\n"
            elif role in ('user', 'human'):
                user_prompt += text_content + "\n"
        return system_prompt.strip(), user_prompt.strip()

    def format_chat_prompt(self, messages, add_generation_prompt: bool = True) -> str:
        """
        Formats conversation messages into a prompt string using the tokenizer's chat template,
        falling back gracefully to plain text format if templating fails.
        """
        if not isinstance(messages, list):
            return str(messages)
            
        if self.tokenizer:
            if getattr(self.tokenizer, 'chat_template', None) is None:
                self.tokenizer.chat_template = DEFAULT_CHAT_TEMPLATE
            try:
                return self.tokenizer.apply_chat_template(
                    messages, tokenize=False, add_generation_prompt=add_generation_prompt
                )
            except Exception as e:
                logger.warning(f"apply_chat_template failed ({e}). Falling back to plain text prompt concatenation.")

        # Naive plain-text fallback
        sys_p, user_p = self._extract_prompts(messages)
        parts = []
        if sys_p:
            parts.append(f"System: {sys_p}")
        if user_p:
            parts.append(f"User: {user_p}")
        if add_generation_prompt:
            parts.append("Assistant:")
        return "\n\n".join(parts)

    def _log_generation(self, messages, generated_texts, log_kwargs=None, model_name=None):
        if log_kwargs is None:
            log_kwargs = {}
        if log_kwargs.get("skip_log"):
            return

        system_prompt, user_prompt = self._extract_prompts(messages)
        system_prompt = log_kwargs.get("system_prompt", system_prompt)
        user_prompt = log_kwargs.get("user_prompt", user_prompt)

        try:
            from .models import PromptResponseLog  # Lazy import avoids circular dependency
            
            input_tokens = self.count_conversation_tokens(messages)
            
            for text in generated_texts:
                if hasattr(text, 'model_dump_json'):
                    text_to_save = text.model_dump_json(indent=2)
                elif isinstance(text, (list, dict)):
                    import json
                    text_to_save = json.dumps(text, indent=2)
                else:
                    text_to_save = str(text)
                
                output_tokens = self.count_conversation_tokens([{"role": "assistant", "content": text_to_save}])
                
                # Fetch metrics if available
                metrics = get_last_generation_metrics()
                duration_ms = metrics.total_duration_ms if metrics else None
                tps = metrics.tokens_per_second if metrics else None
                
                # Fetch model name if not explicitly provided or returned as Unknown
                if not model_name or model_name == "Unknown":
                    model_name = "Unknown"
                    try:
                        from .models import SystemConfiguration
                        config = SystemConfiguration.get_solo()
                        if config:
                            if config.hosting_backend == 'vllm' and config.active_vllm_model:
                                model_name = config.active_vllm_model.name
                            elif config.hosting_backend == 'ollama' and config.active_ollama_model:
                                model_name = config.active_ollama_model.name
                            elif config.hosting_backend == 'llamacpp':
                                if getattr(config, 'active_mini_model', None):
                                    model_name = config.active_mini_model.name
                                elif config.active_llamacpp_model:
                                    model_name = config.active_llamacpp_model.name
                            elif config.hosting_backend == 'pytorch' and config.active_local_model:
                                model_name = config.active_local_model.name
                    except Exception:
                        pass
                
                # Use proxy provided output tokens if we have it, else our fallback estimation
                if metrics and metrics.output_tokens > 0:
                    output_tokens = metrics.output_tokens
                
                # Retrieve conversation state_tree snapshot if available
                state_tree_snapshot = log_kwargs.get("state_tree_snapshot")
                if state_tree_snapshot is None and log_kwargs.get("conversation_id"):
                    try:
                        from llm_api.models import Conversation
                        conv = Conversation.objects.filter(id=log_kwargs.get("conversation_id")).first()
                        if conv and conv.state_tree:
                            import copy
                            state_tree_snapshot = copy.deepcopy(conv.state_tree)
                    except Exception:
                        pass
                if state_tree_snapshot is None:
                    state_tree_snapshot = {}

                target_log_id = log_kwargs.get("initial_log_id")
                log_kind = log_kwargs.get("log_kind")
                if not log_kind:
                    log_kind = PromptResponseLog.LogKind.TRACE if log_kwargs.get("reasoning_step_id") else PromptResponseLog.LogKind.TURN

                log = None
                if target_log_id:
                    log = PromptResponseLog.objects.filter(id=target_log_id).first()

                if log:
                    log.system_prompt = system_prompt
                    log.user_prompt = user_prompt
                    log.generated_response = text_to_save
                    if log_kwargs.get("user_id"):
                        log.user_id = log_kwargs.get("user_id")
                    if log_kwargs.get("conversation_id"):
                        log.conversation_id = log_kwargs.get("conversation_id")
                    log.rag_selections = log_kwargs.get("rag_selections", "")
                    log.state_tree_snapshot = state_tree_snapshot
                    if log_kwargs.get("parent_log_id"):
                        log.parent_log_id = log_kwargs.get("parent_log_id")
                    log.input_tokens = input_tokens
                    log.output_tokens = output_tokens
                    log.generation_duration_ms = duration_ms
                    log.tokens_per_second = tps
                    log.model_name = model_name
                    log.reasoning_step_id = log_kwargs.get("reasoning_step_id")
                    if log_kwargs.get("blueprint_id"):
                        log.blueprint_id = log_kwargs.get("blueprint_id")
                    log.log_kind = log_kind
                    log.save()
                    log_kwargs["initial_log_id"] = None
                else:
                    log = PromptResponseLog.objects.create(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        generated_response=text_to_save,
                        user_id=log_kwargs.get("user_id"),
                        conversation_id=log_kwargs.get("conversation_id"),
                        rag_selections=log_kwargs.get("rag_selections", ""),
                        state_tree_snapshot=state_tree_snapshot,
                        parent_log_id=log_kwargs.get("parent_log_id"),
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        generation_duration_ms=duration_ms,
                        tokens_per_second=tps,
                        model_name=model_name,
                        reasoning_step_id=log_kwargs.get("reasoning_step_id"),
                        blueprint_id=log_kwargs.get("blueprint_id"),
                        log_kind=log_kind
                    )
                if "log_ids" in log_kwargs:
                    log_kwargs["log_ids"].append(log.id)


                # If running inside a background task, record telemetry to the active context
                try:
                    from verbal_tasks.telemetry import record_task_generation
                    record_task_generation(
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        duration_ms=duration_ms,
                        tokens_per_second=tps,
                    )
                except Exception:
                    pass
        except Exception as e:
            logger.info(f'Warning: Failed to log prompt response: {e}')

    def _execute_openai_standard_request(
        self,
        messages,
        max_new_tokens,
        temperature,
        num_return_sequences,
        response_schema=None,
        user=None,
        tools=None,
        lora_adapter=None,
        on_chunk=None,
        should_cancel=None,
        **kwargs,
    ):
        """Unifies HTTP calls to either external (OpenAI) or internal proxy endpoints."""
        api_url = f"{self.inference_url.rstrip('/')}/v1/chat/completions"
        api_key = None
        target_model = "local-model"
        is_ollama_target = False
        
        # 0. System Config Defaults (if no user override)
        try:
            from .models import SystemConfiguration
            from django.conf import settings
            config = SystemConfiguration.get_solo()
            if config:
                if config.hosting_backend == 'vllm':
                    vllm_url = getattr(settings, 'VLLM_BASE_URL', 'http://vllm:8000')
                    api_url = f"{vllm_url.rstrip('/')}/v1/chat/completions"
                    if getattr(lora_adapter, 'name', None):
                        # Use the mounted volume path as the target model for vLLM
                        target_model = f"/lora_adapters/{lora_adapter.name}"
                        logger.info(f"Using dynamic LoRA adapter for vLLM: {target_model}")
                    else:
                        target_model = config.active_vllm_model.hf_model_id if config.active_vllm_model else target_model
                elif config.hosting_backend == 'ollama':
                    ollama_url = getattr(settings, 'OLLAMA_BASE_URL', 'http://ollama:11434')
                    api_url = f"{ollama_url.rstrip('/')}/v1/chat/completions"
                    is_ollama_target = True
                    if lora_adapter:
                        logger.warning("Dynamic LoRA swapping is not supported on the Ollama backend. Falling back to base model.")
                    target_model = config.active_ollama_model.hf_model_id if config.active_ollama_model else target_model
                elif config.hosting_backend == 'llamacpp':
                    llamacpp_url = getattr(settings, 'LLAMACPP_BASE_URL', 'http://127.0.0.1:8080')
                    api_url = f"{llamacpp_url.rstrip('/')}/v1/chat/completions"
                    if lora_adapter:
                        logger.warning("Dynamic LoRA swapping is not supported on the llama.cpp backend. Falling back to base model.")
                    if getattr(config, 'active_mini_model', None):
                        target_model = config.active_mini_model.name or config.active_mini_model.gguf_filename
                    elif config.active_llamacpp_model:
                        target_model = config.active_llamacpp_model.gguf_file_path or config.active_llamacpp_model.hf_model_id or config.active_llamacpp_model.name
        except Exception:
            pass
        
        # 1. Inspect User Settings
        if user and not getattr(user, 'is_anonymous', False):
            try:
                from .models import UserActiveModel, UserAPIKey
                prefs = UserActiveModel.objects.get(user=user)
                if prefs.use_external and prefs.active_external:
                    api_url = prefs.active_external.api_url
                    target_model = prefs.active_external.api_model_name
                    is_ollama_target = False
                    key_obj = UserAPIKey.objects.filter(user=user, provider=prefs.active_external.provider).first()
                    if key_obj:
                        api_key = key_obj.api_key
            except Exception:
                pass

        # 2. Build standard payload
        payload = {
            "model": target_model,
            "messages": messages if isinstance(messages, list) else [{"role": "user", "content": messages}],
            "temperature": temperature,
            "max_tokens": max_new_tokens,
            "n": num_return_sequences
        }

        if is_ollama_target and (response_schema or max_new_tokens < 512):
            # Prevent Ollama thinking models (e.g. Gemma 4) from exhausting short/JSON budgets in hidden reasoning traces.
            payload["reasoning_effort"] = "none"

        if tools:
            payload["tools"] = tools

        if response_schema:
            schema_json = self._extract_json_schema_dict(response_schema)
            if schema_json:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": getattr(response_schema, "__name__", "json_schema"),
                        "schema": schema_json,
                        "strict": True
                    }
                }

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        use_streaming = bool(
            on_chunk is not None
            and response_schema is None
            and num_return_sequences == 1
            and not tools
        )
        if use_streaming:
            payload["stream"] = True

        try:
            logger.info(f"🚀 Routing inference request to: {api_url} (Model: {target_model}, stream={use_streaming})")
            timeout = kwargs.get("timeout") or getattr(settings, "LLM_REQUEST_TIMEOUT", 120)

            if use_streaming:
                return self._consume_openai_stream_request(
                    api_url=api_url,
                    headers=headers,
                    payload=payload,
                    timeout=timeout,
                    target_model=target_model,
                    on_chunk=on_chunk,
                    should_cancel=should_cancel,
                    return_usage=kwargs.get("return_usage", False),
                )

            response = requests.post(api_url, headers=headers, json=payload, timeout=timeout)
            response.raise_for_status()
            data = response.json()
            
            # Parse OpenAI standard response
            results = []
            for choice in data.get("choices", []):
                msg = choice.get("message", {})
                content = msg.get("content") or ""
                if not content and response_schema is None and msg.get("reasoning"):
                    logger.warning("OpenAI-compatible response returned empty 'content' with non-empty 'reasoning'; using reasoning fallback.")
                    content = str(msg.get("reasoning") or "")
                if msg.get("tool_calls"):
                    import json
                    try:
                        tool_calls = []
                        for i, tc in enumerate(msg["tool_calls"]):
                            fn = tc.get("function", {})
                            args_str = fn.get("arguments", "{}")
                            tool_calls.append({
                                "name": fn.get("name"),
                                "args": json.loads(args_str),
                                "id": tc.get("id", f"call_{i}")
                            })
                        content = tool_calls
                    except Exception as e:
                        logger.error(f"Failed to parse tool_calls from OpenAI API: {e}")
                results.append(content)
            
            # If we are the background worker, pause for a moment so Web UI requests can jump the queue!
            if self.role == "worker":
                import time
                time.sleep(0.5)
                
            out_res = results if num_return_sequences > 1 else results[0]
            if kwargs.get("return_usage", False):
                return out_res, data.get("usage", {}), data.get("model", "Unknown")
            return out_res

        except GenerationCancelledError:
            raise
        except requests.exceptions.RequestException as e:
            raise ConnectionError(f"Failed to communicate with API at {api_url}: {e}")

    def _consume_openai_stream_request(
        self,
        api_url: str,
        headers: dict,
        payload: dict,
        timeout: float,
        target_model: str,
        on_chunk,
        should_cancel=None,
        return_usage: bool = False,
    ):
        """
        Consumes an OpenAI-compatible SSE chat completion stream, invoking `on_chunk(delta)`
        for each text delta and checking `should_cancel()` to abort mid-generation.
        Falls back cleanly if the server ignores `stream=True` and returns standard JSON.
        """
        response = requests.post(api_url, headers=headers, json=payload, timeout=timeout, stream=True)
        try:
            response.raise_for_status()
            content_type = (response.headers.get("Content-Type") or "").lower()

            # Fallback: server ignored stream=True and returned plain JSON
            if "application/json" in content_type and "text/event-stream" not in content_type:
                data = response.json()
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message", {})
                content = msg.get("content") or str(msg.get("reasoning") or "")
                if content:
                    on_chunk(content)
                if return_usage:
                    return content, data.get("usage", {}), data.get("model", target_model)
                return content

            content_parts: list[str] = []
            reasoning_parts: list[str] = []
            usage: dict = {}
            resolved_model = target_model

            for raw_line in response.iter_lines(decode_unicode=True):
                if should_cancel and should_cancel():
                    partial = "".join(content_parts) or "".join(reasoning_parts)
                    raise GenerationCancelledError(partial_text=partial)

                if not raw_line:
                    continue
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break

                try:
                    chunk_obj = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                if chunk_obj.get("model"):
                    resolved_model = chunk_obj["model"]
                if chunk_obj.get("usage"):
                    usage = chunk_obj["usage"]

                choices = chunk_obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                delta_text = delta.get("content") or ""
                if delta_text:
                    content_parts.append(delta_text)
                    on_chunk(delta_text)
                elif delta.get("reasoning"):
                    reasoning_parts.append(str(delta["reasoning"]))

            if should_cancel and should_cancel():
                partial = "".join(content_parts) or "".join(reasoning_parts)
                raise GenerationCancelledError(partial_text=partial)

            final_text = "".join(content_parts)
            if not final_text and reasoning_parts:
                final_text = "".join(reasoning_parts)
                on_chunk(final_text)

            if self.role == "worker":
                time.sleep(0.5)

            if return_usage:
                return final_text, usage, resolved_model
            return final_text
        finally:
            response.close()

    def stream_local_response(
        self,
        messages,
        max_new_tokens: int = 1500,
        temperature: float = 0.7,
        lora_adapter=None,
        cancel_event: threading.Event | None = None,
    ):
        """
        Streams decoded text chunks from the local PyTorch/Transformers model using
        `TextIteratorStreamer` in a background thread. Setting `cancel_event` (or closing
        the returned generator) halts `model.generate()` via `_EventStoppingCriteria`.
        """
        stop_event = cancel_event or threading.Event()
        gen_thread: threading.Thread | None = None
        gen_error: list[Exception] = []

        with self._lock:
            if self.model is None:
                try:
                    self.load_models()
                except Exception as e:
                    logger.exception(f"Error loading models in stream_local_response: {e}")
            if self.model is None:
                err_detail = getattr(self, "load_error", None) or (
                    "No Local AI Model is active in System Configuration, "
                    "and no External API is configured for this user."
                )
                raise RuntimeError(f"Local AI Model '{self.model_id}' failed to load: {err_detail}")

            if lora_adapter:
                self.set_active_adapter(adapter_path=lora_adapter.file_path, adapter_name=lora_adapter.name)
            else:
                self.set_active_adapter(None)

            msgs_summary = _sanitize_messages(self.summarize_conversation(messages))
            prompt = self.format_chat_prompt(msgs_summary, add_generation_prompt=True)
            inputs = self.tokenizer(prompt, return_tensors="pt").to(self.model.device)
            do_sample = temperature > 0.0

            streamer = TextIteratorStreamer(
                self.tokenizer,
                skip_prompt=True,
                skip_special_tokens=True,
            )
            stopping_criteria = StoppingCriteriaList([_EventStoppingCriteria(stop_event)])

            def _run_generate():
                try:
                    self.model.generate(
                        **inputs,
                        max_new_tokens=max_new_tokens,
                        temperature=temperature if do_sample else None,
                        top_p=0.95 if do_sample else None,
                        top_k=50 if do_sample else None,
                        do_sample=do_sample,
                        eos_token_id=self.terminators,
                        pad_token_id=self.tokenizer.pad_token_id,
                        num_return_sequences=1,
                        repetition_penalty=1.05,
                        streamer=streamer,
                        stopping_criteria=stopping_criteria,
                    )
                except Exception as exc:
                    gen_error.append(exc)
                    # Ensure streamer unblocks if generate() fails before emitting EOS
                    try:
                        streamer.end()
                    except Exception:
                        pass

            gen_thread = threading.Thread(target=_run_generate, daemon=True)
            gen_thread.start()
            try:
                for text_chunk in streamer:
                    if stop_event.is_set():
                        break
                    if text_chunk:
                        yield text_chunk
            finally:
                stop_event.set()
                if gen_thread is not None and gen_thread.is_alive():
                    gen_thread.join(timeout=5.0)

            if gen_error and not stop_event.is_set():
                raise gen_error[0]

    @staticmethod
    def _extract_json_schema_dict(response_schema):
        """Extracts a JSON-Schema dict from Pydantic models, raw dicts, or outlines JsonSchema wrappers."""
        if response_schema is None:
            return None
        if hasattr(response_schema, "model_json_schema"):
            return response_schema.model_json_schema()
        if isinstance(response_schema, dict):
            return response_schema
        raw_schema = getattr(response_schema, "schema", None)
        if isinstance(raw_schema, dict):
            return raw_schema
        if isinstance(raw_schema, str):
            try:
                return json.loads(raw_schema)
            except json.JSONDecodeError:
                return None
        return None

    def _get_schema_cache_key(self, response_schema):
        """Helper to create a deterministic cache key for outline schemas."""
        if response_schema is None:
            return "default_outline_response"
        schema_dict = self._extract_json_schema_dict(response_schema)
        if schema_dict is not None:
            return json.dumps(schema_dict, sort_keys=True)
        return str(response_schema)

    def _perform_active_rag_search(self, term, searched_terms, working_messages):
        """
        Searches the Grips Knowledge Graph and standard RAG for a term, 
        injecting the results back into the working_messages.
        Returns True if a new search was performed, False if already searched.
        """
        if term in searched_terms:
            logger.info(f"⚠️ Active RAG: Already searched for '{term}'. Ignoring to prevent infinite loop.")
            return False
            
        logger.info(f"🔍 Active RAG Triggered: Halting validation to search Knowledge Graph and RAG for '{term}'...")
        searched_terms.add(term)
        
        from llm_api.apps import service_registry
        
        context_parts = []
        
        # 1. Search Grips Knowledge Graph
        grips_service = service_registry.grips_service
        if grips_service:
            try:
                grips_docs = grips_service.get_grips_context(term, k=3)
                if grips_docs:
                    context_parts.append("\n\n".join([f"Concept [{d.metadata.get('title', 'Unknown')}]:\n{d.page_content}" for d in grips_docs]))
            except Exception as e:
                logger.info(f'Grips search failed: {e}')
                
        # 2. Search Standard RAG
        rag_service = service_registry.rag_service
        if rag_service:
            try:
                rag_docs = rag_service.get_context(term, k=3)
                if rag_docs:
                    context_parts.append("\n\n".join([f"Source: {d.metadata.get('filename', 'Unknown')}\nContent: {d.page_content}" for d in rag_docs]))
            except Exception as e:
                logger.info(f'RAG search failed: {e}')
                
        context_str = "\n\n---\n\n".join(context_parts) if context_parts else "No specific concepts found."
        
        # Inject the result and prime the model to continue walking the graph
        injection = f"\n\n[System Search Result for '{term}':\n{context_str}\nNote: You may use <SEARCH: new_term> to explore further.]\n"
        
        # Append safely to the last user message to preserve chat template structure
        for i in range(len(working_messages)-1, -1, -1):
            if working_messages[i]["role"] == "user":
                working_messages[i] = working_messages[i].copy()
                working_messages[i]["content"] += injection
                break
                
        return True

    def _get_valid_structured_result(self, raw_results, response_schema):
        """
        Attempts to validate a list of results (generated via num_return_sequences > 1) against a schema.
        
        Returns the first valid result it finds, silently discarding the invalid ones in the batch.
        This "shotgun" approach is often faster than running sequential single-generation retries.
        """
        if not raw_results:
            raise ValueError("No results were generated to validate.")
            
        last_error = None
        for res in raw_results:
            try:
                # Verify validity and return the constructed object!
                if response_schema and hasattr(response_schema, "model_validate"):
                    if isinstance(res, str):
                        return response_schema.model_validate_json(res)
                    else:
                        if isinstance(res, response_schema):
                            return res
                        elif isinstance(res, dict):
                            return response_schema.model_validate(res)
                        elif hasattr(res, "model_dump"):
                            return response_schema.model_validate(res.model_dump())
                        else:
                            return response_schema.model_validate(res)
                elif self._extract_json_schema_dict(response_schema) is not None or response_schema is None:
                    if isinstance(res, str) and response_schema is not None:
                        return json.loads(res)
                        
                # Fallback Success (unstructured strings)
                return res
            except Exception as ve:
                last_error = ve
                logger.info(f'⚠️ Validation Error against schema:\n{ve}\nRaw Output was:\n{res}')
                continue
                
        raise ValueError(f"All generated sequences failed validation. Last error: {last_error}")

    def _execute_generation_with_retries(self, generated_callable, messages, response_schema, max_new_tokens, temperature, num_return_sequences, log_kwargs, is_structured):
        """
        Universal executor handling Validation, Retries, Multiples, and Active RAG (Self-Guidance).
        Works identically for local/proxy and structured/unstructured generations.
        
        Architecture of the Execution Loops:
        1. Outer Loop (Search Hops): Allows the LLM to halt generation, issue a <SEARCH: term> command,
           and restart the generation with new context injected from the Knowledge Graph/RAG.
        2. Inner Loop (Validation Attempts): If the generated output fails to match the required 
           JSON/Pydantic schema, it retries. 
        3. Candidate Batching (num_return_sequences): On retries, it automatically increases the 
           batch size (`current_n`) to cast a wider net, increasing the probability of getting at 
           least one valid response without needing further sequential loops.
        """
        working_messages = list(messages) if isinstance(messages, list) else [{"role": "user", "content": messages}]
        max_search_hops = 4
        max_validation_attempts = 2
        searched_terms = set()
        
        last_error = None
        
        # OUTER LOOP: Active RAG Hops
        # If the LLM generates a <SEARCH:...> tag, we break the inner loop, fetch new context, 
        # append it to the messages, and start a new hop.
        for search_hop in range(max_search_hops):
            did_search = False
            
            # INNER LOOP: Validation & Generation Retries
            for attempt in range(max_validation_attempts):
                # If we fail the first attempt, increase the number of sequences generated simultaneously.
                # Generating 2+ sequences in parallel takes barely more VRAM/Time than generating 1, 
                # but drastically increases the odds that at least one passes Pydantic validation.
                current_n = num_return_sequences if attempt == 0 else max(2, num_return_sequences + 1)
                
                try:
                    # Capture proxy model name returned by the callable if available
                    ret = generated_callable(working_messages, max_new_tokens, temperature, current_n)
                    if isinstance(ret, tuple):
                        if len(ret) == 3:
                            raw_results, usage, model_name = ret
                        elif len(ret) == 2:
                            raw_results, model_name = ret
                        else:
                            raw_results = ret[0]
                            model_name = None
                    else:
                        raw_results = ret
                        model_name = None

                    logger.info(f'Raw results (Hop {search_hop + 1}, Attempt {attempt + 1}): {raw_results}')
                    
                    for res in raw_results:
                        # 1. Active RAG Check: Look for <SEARCH: concept> anywhere in output
                        res_str = res if isinstance(res, str) else (res.model_dump_json() if hasattr(res, 'model_dump_json') else str(res))
                        search_match = re.search(r'<SEARCH:\s*([^>]+)>', res_str)
                        if search_match:
                            term = search_match.group(1).strip()
                            did_search = self._perform_active_rag_search(term, searched_terms, working_messages)
                            if did_search:
                                break  # Break out of result inspection to restart generation with new context!
                    
                    if did_search:
                        break  # Break attempt loop, proceed to next search_hop
                        
                    # 2. Return unstructured immediately if no search was triggered
                    if not is_structured:
                        self._log_generation(working_messages, raw_results, log_kwargs, model_name=model_name)
                        return raw_results
                        
                    # 3. Validation Check for structured outputs
                    try:
                        valid_res = self._get_valid_structured_result(raw_results, response_schema)
                        # Success! We log working_messages so the DB reflects the Active RAG injections
                        self._log_generation(working_messages, [valid_res], log_kwargs, model_name=model_name)
                        return valid_res
                    except ValueError as ve:
                        last_error = ve
                        logger.info(f'⚠️ Validation error (Attempt {attempt + 1}/{max_validation_attempts}): {ve}')
                        continue  # Schema failed. Let the inner loop try another generation attempt.
                    
                except GenerationCancelledError:
                    raise
                except Exception as e:
                    last_error = e
                    logger.info(f'⚠️ Generation error (Attempt {attempt + 1}/{max_validation_attempts}): {e}')
                    continue
            
            if did_search:
                continue
            
            break  # Exhausted validation attempts without searching
                            
        # Exhausted all attempts or hops
        error_msg = f"Generation failed after {max_validation_attempts} attempts. Last error: {str(last_error)}"
        logger.info(f'❌ {error_msg}')
        if is_structured:
            err_result = {"error": "GenerationFailed", "details": error_msg}
            self._log_generation(working_messages, [err_result], log_kwargs, model_name="Unknown")
            return err_result
        else:
            err_result = f"GenerationFailed: {error_msg}"
            self._log_generation(working_messages, [err_result], log_kwargs, model_name="Unknown")
            return [err_result]

    def supports_native_tools(self, user=None) -> bool:
        """Returns True if the current configuration supports native tool calling (e.g. OpenAI/Ollama proxy)."""
        needs_proxy = self.role in ("web", "worker", "scheduler")
        try:
            from .models import SystemConfiguration
            config = SystemConfiguration.get_solo()
            # Local open-weight models (vLLM, Ollama, llama.cpp) typically lack tool-calling chat templates,
            # causing the server to reject requests with tools= parameter.
            # We rely on XML-injected tool calling for these backends instead.
            if config and config.hosting_backend in ['vllm', 'ollama', 'pytorch', 'llamacpp']:
                needs_proxy = False
        except Exception:
            pass

        if user and not getattr(user, 'is_anonymous', False):
            from .models import UserActiveModel
            if UserActiveModel.objects.filter(user=user, use_external=True).exists():
                needs_proxy = True
        return needs_proxy

    def generate_response2(self, messages,
                           max_new_tokens=1500,
                           temperature=0.7,
                           log_kwargs=None,
                           user=None,
                           num_return_sequences=1,
                           tools=None,
                           lora_adapter=None,
                           on_chunk=None,
                           should_cancel=None):
        """
        Generates an unstructured text response.
        
        Delegates to `_execute_generation_with_retries` to handle proxy routing, local model 
        VRAM loading, and Active RAG loops. `num_return_sequences` can be used to generate 
        multiple alternative responses to the same prompt.
        """
        if log_kwargs is None:
            log_kwargs = {}

        needs_proxy = self.role in ("web", "worker", "scheduler")
        try:
            from .models import SystemConfiguration
            config = SystemConfiguration.get_solo()
            if config and config.hosting_backend in ['vllm', 'ollama', 'llamacpp']:
                needs_proxy = True
                
            if config and config.hosting_backend in ['ollama', 'llamacpp'] and lora_adapter:
                active_mod = (getattr(config, 'active_mini_model', None) or config.active_llamacpp_model) if config.hosting_backend == 'llamacpp' else config.active_ollama_model
                base_model = getattr(active_mod, 'name', 'unknown')
                backend_name = "llama.cpp" if config.hosting_backend == 'llamacpp' else "Ollama"
                sys_prompt, _ = self._extract_prompts(messages)
                log_kwargs["system_prompt"] = log_kwargs.get("system_prompt", sys_prompt) + f"\n\n[SYSTEM NOTE: The specialised LoRA adapter '{lora_adapter.name}' for this step was not available on the {backend_name} backend, so this request fell back to the base model '{base_model}']"
        except Exception:
            pass

        if user and not getattr(user, 'is_anonymous', False):
            from .models import UserActiveModel
            if UserActiveModel.objects.filter(user=user, use_external=True).exists():
                needs_proxy = True

        if needs_proxy:
            def proxy_callable(msgs, max_tok, temp, n):
                start = time.perf_counter()
                res, usage, model_name = self._execute_openai_standard_request(
                    msgs,
                    max_tok,
                    temp,
                    n,
                    None,
                    user=user,
                    tools=tools,
                    lora_adapter=lora_adapter,
                    on_chunk=on_chunk,
                    should_cancel=should_cancel,
                    return_usage=True,
                )
                duration_ms = (time.perf_counter() - start) * 1000
                output_tokens = usage.get("completion_tokens", 0)
                if output_tokens == 0 and res:
                    # Fallback approximation if proxy does not return usage statistics
                    as_list = res if isinstance(res, list) else [res]
                    # Simple split by space approximation for raw text to avoid tokenizer overhead
                    output_tokens = sum(len(str(r).split()) for r in as_list) * 1.3
                    
                metrics = GenerationMetrics(
                    output_tokens=output_tokens,
                    total_duration_ms=duration_ms,
                    tokens_per_second=(output_tokens / (duration_ms / 1000)) if duration_ms > 0 else 0.0
                )
                _last_generation_metrics.metrics = metrics
                if n > 1:
                    return res, model_name
                return [res], model_name
            generate_callable = proxy_callable
        else:
            def local_callable(msgs, max_tok, temp, n):
                if on_chunk is not None and n == 1:
                    start = time.perf_counter()
                    cancel_event = threading.Event()
                    parts: list[str] = []
                    for chunk in self.stream_local_response(
                        msgs,
                        max_new_tokens=max_tok,
                        temperature=temp,
                        lora_adapter=lora_adapter,
                        cancel_event=cancel_event,
                    ):
                        if should_cancel and should_cancel():
                            cancel_event.set()
                            raise GenerationCancelledError(partial_text="".join(parts))
                        parts.append(chunk)
                        on_chunk(chunk)
                    if should_cancel and should_cancel():
                        cancel_event.set()
                        raise GenerationCancelledError(partial_text="".join(parts))
                    full_text = "".join(parts)
                    duration_ms = (time.perf_counter() - start) * 1000
                    output_tokens = int(len(full_text.split()) * 1.3) if full_text else 0
                    _last_generation_metrics.metrics = GenerationMetrics(
                        output_tokens=output_tokens,
                        total_duration_ms=duration_ms,
                        tokens_per_second=(output_tokens / (duration_ms / 1000)) if duration_ms > 0 else 0.0,
                    )
                    return [full_text]

                with self._lock:
                    if self.model is None:
                        try:
                            self.load_models()
                        except Exception as e:
                            logger.exception(f"Error loading models in generate_response2: {e}")
                    if self.model is None:
                        err_detail = getattr(self, "load_error", None) or "No Local AI Model is active in System Configuration, and no External API is configured for this user."
                        raise RuntimeError(f"Local AI Model '{self.model_id}' failed to load: {err_detail}")
                        
                    # Load appropriate LoRA adapter if specified
                    if lora_adapter:
                        self.set_active_adapter(adapter_path=lora_adapter.file_path, adapter_name=lora_adapter.name)
                    else:
                        self.set_active_adapter(None)
                        
                    msgs_summary = self.summarize_conversation(msgs)
                    msgs_summary = _sanitize_messages(msgs_summary)

                    prompt = self.format_chat_prompt(
                        msgs_summary, add_generation_prompt=True
                    )

                    inputs = self.tokenizer(prompt, return_tensors="pt").to(self.model.device)
                    do_sample = temp > 0.0

                    start = time.perf_counter()
                    outputs = self.model.generate(
                        **inputs,
                        max_new_tokens=max_tok,
                        temperature=temp if do_sample else None,
                        top_p=0.95 if do_sample else None,
                        top_k=50 if do_sample else None,
                        do_sample=do_sample,
                        eos_token_id=self.terminators,
                        pad_token_id=self.tokenizer.pad_token_id,
                        num_return_sequences=n,
                        repetition_penalty=1.05
                    )
                    duration_ms = (time.perf_counter() - start) * 1000

                    prompt_length = inputs["input_ids"].shape[1]
                    generated_tokens = outputs[:, prompt_length:]
                    output_tokens = sum(len(t) for t in generated_tokens)
                    
                    metrics = GenerationMetrics(
                        output_tokens=output_tokens,
                        total_duration_ms=duration_ms,
                        tokens_per_second=(output_tokens / (duration_ms / 1000)) if duration_ms > 0 else 0.0
                    )
                    _last_generation_metrics.metrics = metrics

                    results = self.tokenizer.batch_decode(generated_tokens, skip_special_tokens=True)
                    return results
            generate_callable = local_callable

        return self._execute_generation_with_retries(
            generate_callable, messages, None, max_new_tokens, temperature, 
            num_return_sequences, log_kwargs, is_structured=False
        )

    def generate_outline(self, messages,
                         response_schema=None,
                         max_new_tokens=1500,
                         temperature=0.7,
                         log_kwargs=None,
                         user=None,
                         num_return_sequences=1,
                         lora_adapter=None):
        """
        Facade for structured generation (JSON/Pydantic) using the `outlines` library.
        
        Args:
            messages: The conversation history or prompt.
            response_schema: A Pydantic model or JSON dict defining the required output structure.
                             The `outlines` library will mathematically constrain the LLM to this schema.
            max_new_tokens: Limit on new token generation
            temperature: scatter in generation
            log_kwargs: keyword variables of any kind to pass through to logging functions
            user: the session user resposnsible for the request
            num_return_sequences: How many parallel candidates to generate in one inference pass.
                                  Generating >1 increases the chance of passing strict Pydantic logic
                                  validation (e.g., custom @model_validators) on the very first try.
        """
        logger.info(" ".join([str(x) for x in ['Generate Outline Called', type(messages), response_schema]]))

        if log_kwargs is None:
            log_kwargs = {}

        needs_proxy = self.role in ("web", "worker", "scheduler")
        try:
            from .models import SystemConfiguration
            config = SystemConfiguration.get_solo()
            if config and config.hosting_backend in ['vllm', 'ollama', 'llamacpp']:
                needs_proxy = True
                
            if config and config.hosting_backend in ['ollama', 'llamacpp'] and lora_adapter:
                active_mod = (getattr(config, 'active_mini_model', None) or config.active_llamacpp_model) if config.hosting_backend == 'llamacpp' else config.active_ollama_model
                base_model = getattr(active_mod, 'name', 'unknown')
                backend_name = "llama.cpp" if config.hosting_backend == 'llamacpp' else "Ollama"
                sys_prompt, _ = self._extract_prompts(messages)
                log_kwargs["system_prompt"] = log_kwargs.get("system_prompt", sys_prompt) + f"\n\n[SYSTEM NOTE: The specialised LoRA adapter '{lora_adapter.name}' for this step was not available on the {backend_name} backend, so this request fell back to the base model '{base_model}']"
        except Exception:
            pass

        if user and not getattr(user, 'is_anonymous', False):
            from .models import UserActiveModel
            if UserActiveModel.objects.filter(user=user, use_external=True).exists():
                needs_proxy = True

        if needs_proxy:
            def proxy_callable(msgs, max_tok, temp, n):
                start = time.perf_counter()
                res, usage, model_name = self._execute_openai_standard_request(
                    msgs, max_tok, temp, n, response_schema, user=user, lora_adapter=lora_adapter, return_usage=True
                )
                duration_ms = (time.perf_counter() - start) * 1000
                output_tokens = usage.get("completion_tokens", 0)
                
                metrics = GenerationMetrics(
                    output_tokens=output_tokens,
                    total_duration_ms=duration_ms,
                    tokens_per_second=(output_tokens / (duration_ms / 1000)) if duration_ms > 0 else 0.0
                )
                _last_generation_metrics.metrics = metrics
                
                res_list = res if isinstance(res, list) else [res]
                return res_list, model_name
            generate_callable = proxy_callable
        else:
            def local_callable(msgs, max_tok, temp, n):
                with self._lock:
                    if self.outline_pipeline is None:
                        try:
                            self.load_models()
                        except Exception as e:
                            logger.exception(f"Error loading models in generate_outline: {e}")
                        
                    if self.outline_pipeline is None:
                        err_detail = getattr(self, "load_error", None) or "No Local AI Model is active in System Configuration."
                        raise RuntimeError(f"Local AI Model '{self.model_id}' failed to load outline pipeline: {err_detail}")
                        
                    # Load appropriate LoRA adapter if specified
                    if lora_adapter:
                        self.set_active_adapter(adapter_path=lora_adapter.file_path, adapter_name=lora_adapter.name)
                    else:
                        self.set_active_adapter(None)

                    cache_key = self._get_schema_cache_key(response_schema)
                    if cache_key not in self._generator_cache:
                        actual_schema = response_schema or self.default_outline_response
                        if isinstance(actual_schema, dict):
                            schema_str = json.dumps(actual_schema)
                            try:
                                from outlines.types import JsonSchema
                                actual_schema = JsonSchema(schema_str)
                            except Exception:
                                actual_schema = schema_str
                        self._generator_cache[cache_key] = outlines.Generator(self.outline_pipeline, actual_schema)
                    
                    generator = self._generator_cache[cache_key]
                    msgs = _sanitize_messages(msgs)
                    prompt = self.format_chat_prompt(msgs, add_generation_prompt=True) if isinstance(msgs, list) else msgs
                    
                    # outlines does not take huggingface generate kwargs natively. 
                    start = time.perf_counter()
                    outputs = []
                    for _ in range(n):
                        outputs.append(generator(prompt, max_new_tokens=max_tok, temperature=temp))
                    duration_ms = (time.perf_counter() - start) * 1000
                    
                    # Approximate output tokens since outlines just returns strings
                    output_tokens = sum(len(self.tokenizer(o)["input_ids"]) for o in outputs)
                    
                    metrics = GenerationMetrics(
                        output_tokens=output_tokens,
                        total_duration_ms=duration_ms,
                        tokens_per_second=(output_tokens / (duration_ms / 1000)) if duration_ms > 0 else 0.0
                    )
                    _last_generation_metrics.metrics = metrics

                    return outputs
            generate_callable = local_callable

        return self._execute_generation_with_retries(
            generate_callable, messages, response_schema, max_new_tokens,
            temperature, num_return_sequences, log_kwargs, is_structured=True
        )

    def label_single(self, text, labels):
        # lazy load (cache-first)
        if self.classifier is None:
            from .diagnostics import load_hf_with_cache_first
            try:
                self.classifier = load_hf_with_cache_first(
                    pipeline,
                    "zero-shot-classification",
                    model="facebook/bart-large-mnli",
                    device=0,
                )
            except Exception:
                logger.info('GPU not found, falling back to CPU. This will be slow.')
                self.classifier = load_hf_with_cache_first(
                    pipeline,
                    "zero-shot-classification",
                    model="facebook/bart-large-mnli",
                    device=-1,  # Use -1 for CPU
                )


    def clean_response(self, response_content):
        assistant_response = str(response_content).strip()
        # Globally remove known special tokens that may leak into generations
        assistant_response = re.sub(r'<\|eot_id\|>|<eos>|<turn\|>|<\/s>', '', assistant_response, flags=re.IGNORECASE).strip()
        
        logger.info(" ".join([str(x) for x in ['Assistant response', assistant_response]]))
        doc = nlp(assistant_response)
        sentences = list(doc.sents)  # Convert the generator to a list

        if not sentences:
            return ""

        # Get the last detected sentence
        last_sentence = sentences[-1]

        # Check the very last token of the last sentence
        # If it's not punctuation, assume the sentence is a fragment.
            # (Removed: Stripping the last sentence blindly destroys generated python
            # code or JSON blocks that naturally don't end in punctuation).
        return assistant_response

    def count_conversation_tokens(self, messages: list) -> int:
        # 1. Extract plain text representation for llama.cpp / fallback estimation
        parts = []
        for msg in (messages if isinstance(messages, list) else [{"role": "user", "content": str(messages)}]):
            content = msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", str(msg))
            if isinstance(content, list):
                content = " ".join(
                    item.get("text", "") if isinstance(item, dict) else str(item)
                    for item in content
                )
            parts.append(str(content or ""))
        combined_text = "\n".join(parts)

        # 2. If CPU Mini-Model utilities are enabled (or hosting_backend is llamacpp)
        #    and no explicit Hugging Face system_tokenizer is loaded, try llama-server /tokenize first.
        try:
            from .models import SystemConfiguration
            from .llamacpp_client import tokenize_with_llamacpp
            config = SystemConfiguration.get_solo()
            prefer_minimodel_tokenizer = bool(
                config
                and getattr(config, "use_mini_model_for_utilities", True)
                and (
                    getattr(config, "active_mini_model_id", None)
                    or config.hosting_backend == "llamacpp"
                )
                and not getattr(config, "system_tokenizer_id", None)
            )
            if prefer_minimodel_tokenizer or self.tokenizer is None:
                llama_tokens = tokenize_with_llamacpp(combined_text)
                if llama_tokens is not None:
                    return llama_tokens
        except Exception:
            pass

        if not self.tokenizer:
            try:
                self.load_models()
            except Exception:
                pass

        if not self.tokenizer:
            # Fail-safe non-blocking heuristic (~4 chars per token) when both
            # HF tokenizer and llama-server are offline/unavailable.
            if not combined_text.strip():
                return 0
            return max(1, len(combined_text) // 4)

        if getattr(self.tokenizer, 'chat_template', None) is None:
            self.tokenizer.chat_template = DEFAULT_CHAT_TEMPLATE

        # Single non-user snippets (e.g. counting assistant output tokens) cannot satisfy
        # strict alternating chat templates; encode their text content directly.
        if (
            isinstance(messages, list)
            and len(messages) == 1
            and isinstance(messages[0], dict)
            and messages[0].get("role") not in (None, "user")
        ):
            return len(self.tokenizer.encode(str(messages[0].get("content", ""))))

        try:
            # apply_chat_template is the only way to be 100% accurate
            # as it includes all special role tokens.
            token_list = self.tokenizer.apply_chat_template(
                messages,
                add_generation_prompt=True
            )
            if hasattr(token_list, 'input_ids'):
                return len(token_list.input_ids)
            elif isinstance(token_list, dict) and 'input_ids' in token_list:
                return len(token_list['input_ids'])
            return len(token_list)
        except Exception:
            try:
                sanitized_msgs = _sanitize_messages(messages)
                token_list = self.tokenizer.apply_chat_template(
                    sanitized_msgs,
                    add_generation_prompt=True
                )
                if hasattr(token_list, 'input_ids'):
                    return len(token_list.input_ids)
                elif isinstance(token_list, dict) and 'input_ids' in token_list:
                    return len(token_list['input_ids'])
                return len(token_list)
            except Exception as e:
                # A fallback for older models without a chat template.
                # This is a *rough estimate* and will be inaccurate.
                logger.info(f'Warning: apply_chat_template failed in count_conversation_tokens ({e}); falling back to naive token count.')
                total_tokens = 0
                for msg in messages:
                    content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', str(msg))
                    total_tokens += len(self.tokenizer.encode(content))
                return total_tokens

    def summarize_conversation(self, messages: list) -> list:
        """
        Condenses conversation history to fit within the active model's context window.

        Keeps the system prompt and recent messages intact. If the total token
        count exceeds 70% of the context window, older middle messages are
        summarized by the LLM and injected as a condensed system note.

        Returns the (possibly condensed) message list — always a list.
        """
        total_tokens = self.count_conversation_tokens(messages)

        # Read context limit from the active model configuration
        try:
            from llm_api.models import SystemConfiguration
            config = SystemConfiguration.get_solo()
            if config and config.hosting_backend == 'llamacpp' and getattr(config, 'active_mini_model', None):
                context_limit = int(config.active_mini_model.context_window * 0.7)
            elif config and config.active_local_model:
                context_limit = int(config.active_local_model.context_window * 0.7)
            else:
                context_limit = 3000  # Conservative fallback
        except Exception:
            context_limit = 3000

        if total_tokens < context_limit or len(messages) <= 3:
            return messages

        # Partition: system prompt | middle (to summarize) | recent (to keep)
        system_prompt = messages[0] if messages[0].get("role") == "system" else None
        keep_recent = 4  # Keep the last 4 messages verbatim
        start_idx = 1 if system_prompt else 0

        if len(messages) - start_idx <= keep_recent:
            return messages  # Not enough to condense

        summarize_these = messages[start_idx:-keep_recent]
        recent = messages[-keep_recent:]

        summarization_instruction = [{
            "role": "system",
            "content": (
                "Condense the following conversation into a brief summary that preserves: "
                "(1) the user's core goals and requirements, "
                "(2) key decisions and conclusions reached, "
                "(3) any unresolved questions or pending tasks. "
                "Be concise — this summary replaces the original messages to save context space."
            )
        }]

        try:
            [summary_response] = self.generate_response2(
                summarization_instruction + summarize_these,
                max_new_tokens=400
            )
            summary_text = self.clean_response(summary_response)
        except Exception as e:
            logger.warning(f"Summarization failed, truncating instead: {e}")
            summary_text = f"[{len(summarize_these)} earlier messages were omitted to fit the context window.]"

        summary_msg = {
            "role": "system",
            "content": f"Summary of earlier conversation:\n{summary_text}"
        }

        condensed = []
        if system_prompt:
            condensed.append(system_prompt)
        condensed.append(summary_msg)
        condensed.extend(recent)

        return condensed
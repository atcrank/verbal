import logging
logger = logging.getLogger(__name__)

import asyncio
import typing
import json
import re
import outlines
from dataclasses import dataclass, asdict
from pydantic import BaseModel, Field, field_validator, model_validator, ValidationError
from ninja import Router, Schema
from django.http import HttpRequest, HttpResponse, JsonResponse, FileResponse
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from ninja.security import SessionAuth

from .models import Conversation, PromptResponseLog, LocalAIModel, ExternalAIModel, UserActiveModel, UserAPIKey
from .tasks import task_generate_response

from llm_api.apps import service_registry
from background_resources.models import Document
router = Router(auth=SessionAuth())


class GenerateIn(Schema):
    conversation_id: str = ""
    system_prompt: str = ""
    user_prompt: str = ""
    max_new_tokens: int = 1000
    skip_rag: bool = False
    skip_grips: bool = True
    parent_log_id: typing.Optional[str] = None
    uncertainty_mode: int = 1  # 1: ask, 2: search, 3: guess
    async_mode: bool = False


DEFAULT_EXPERIMENT_SYSTEM_PROMPT = (
    "You are an expert experiment architect. Your task is to design a clear and efficient "
    "experiment design based on a user's description of what they want to find out. "
    "Output suggested factors in a list format."
)


@router.post("/generate_response/")
@ensure_csrf_cookie
def generate_response(request, payload: GenerateIn):
    conversation_id = payload.conversation_id
    is_new_conversation = False
    if conversation_id:
        conversation = Conversation.objects.get(id=conversation_id)
        if conversation.user_id != request.auth.id:
            # I think I'd like to copy the conversation and allow the new user to take it over
            return JsonResponse({"error": "You are not authorized to access this conversation."})
        effective_system_prompt = payload.system_prompt.strip() or None
    else:
        from .llamacpp_client import fallback_conversation_title
        is_new_conversation = True
        conversation = Conversation(user_id=request.auth.id)
        conversation.title = fallback_conversation_title(payload.user_prompt)
        conversation.save()
        conversation_id = conversation.id
        effective_system_prompt = payload.system_prompt.strip() or DEFAULT_EXPERIMENT_SYSTEM_PROMPT

    # Determine the parent log for the tree
    parent_log = None
    if payload.parent_log_id:
        parent_log = PromptResponseLog.objects.filter(id=payload.parent_log_id).first()
    elif conversation_id:
        parent_log = PromptResponseLog.objects.filter(conversation_id=conversation_id).order_by('-created_at').first()

    rag_text = ""
    rag_selections = []
    
    requires_research = True
    if not payload.skip_rag:
        try:
            from background_resources.nlp_service import NLPService
            requires_research = NLPService().requires_research(payload.user_prompt)
        except Exception as e:
            logger.error(f"Error checking requires_research: {e}")
            
    if not payload.skip_rag and requires_research:
        from metacognition.models import CognitiveBlueprint
        from metacognition.tasks import run_blueprint

        try:
            blueprint = CognitiveBlueprint.objects.get(name="Deep_Reader")
            
            result = run_blueprint(
                blueprint_id=blueprint.id,
                user_prompt=f"Gather and distill context for the following user prompt: {payload.user_prompt}",
                user_id=request.auth.id,
            )
            
            if "error" not in result and "final_response" in result:
                distilled = result["final_response"].strip()
                if distilled and distilled != "<SILENT_ABORT>":
                    rag_text = "\n\nRelevant Context (Synthesized):\n" + distilled
                    rag_selections = [distilled]
        except CognitiveBlueprint.DoesNotExist:
            logger.warning("Deep_Reader blueprint not found. Proceeding without RAG context.")
    
    # Reconstruct active DAG branch with exactly ONE system message at index 0
    messages = conversation.as_messages(
        leaf_log_id=payload.parent_log_id,
        system_override=effective_system_prompt,
    )
    if not messages or messages[0].get("role") != "system":
        messages.insert(0, {"role": "system", "content": effective_system_prompt or DEFAULT_EXPERIMENT_SYSTEM_PROMPT})
    messages.append({"role": "user", "content": payload.user_prompt + rag_text})
    max_new_tokens = payload.max_new_tokens

    # Inject uncertainty handling into the single system prompt at index 0 (without duplicating if already present)
    uncertainty_directives = {
        1: "If you lack information to answer confidently based on the provided context, state what you know and explicitly ask the user if they would like you to search the knowledge base for specific concepts.",
        2: "If you lack information, output <SEARCH: term> to halt and query the database.",
        3: "Do not ask for more information. Use your best judgment and infer the answer.",
    }
    directive = uncertainty_directives.get(payload.uncertainty_mode)
    if directive and directive not in messages[0]["content"]:
        messages[0]["content"] += f"\n{directive}"
    
    input_tokens = service_registry.ai_service.count_conversation_tokens(messages)
    logger.info(" ".join([str(x) for x in ['Token Count:', input_tokens]]))

    if payload.async_mode:
        from uuid import uuid4

        run_id = str(uuid4())
        system_prompt = messages[0]["content"] if messages else ""
        p = PromptResponseLog.objects.create(
            system_prompt=system_prompt,
            user_prompt=payload.user_prompt,
            rag_selections=rag_selections,
            conversation_id=conversation_id,
            generated_response="",
            user_id=request.auth.id,
            parent_log=parent_log,
            input_tokens=input_tokens,
            output_tokens=0,
        )
        task_res = task_generate_response.enqueue(
            messages=messages,
            max_new_tokens=max_new_tokens,
            user_id=request.auth.id,
            run_id=run_id,
            log_id=str(p.id),
            parent_log_id=str(parent_log.id) if parent_log else None,
            conversation_id=str(conversation_id),
            rag_selections=rag_selections,
        )
        return JsonResponse({
            "status": "enqueued",
            "task_id": str(task_res.id),
            "run_id": run_id,
            "conversation_id": str(conversation_id),
            "log_id": str(p.id),
            "stream_url": f"/demo/stream_generation/?run_id={run_id}&log_id={p.id}"
        })

    [response] = service_registry.ai_service.generate_response2(messages=messages, max_new_tokens=max_new_tokens, log_kwargs={"skip_log": True}, user=request.auth)
    cleaned_response = service_registry.ai_service.clean_response(response)

    
    output_tokens = service_registry.ai_service.count_conversation_tokens([{"role": "assistant", "content": cleaned_response}])
    
    system_prompt = messages[0]["content"]
    p = PromptResponseLog(system_prompt=system_prompt, user_prompt=payload.user_prompt,
                          rag_selections=rag_selections, conversation_id=conversation_id,
                          generated_response=cleaned_response, user_id=request.auth.id,
                          parent_log=parent_log, input_tokens=input_tokens, output_tokens=output_tokens)
    p.save()

    if is_new_conversation:
        from .llamacpp_client import maybe_refine_conversation_title
        maybe_refine_conversation_title(str(conversation_id), payload.user_prompt)

    return JsonResponse({"conversation_id": conversation_id, "cleaned_response": cleaned_response})


@router.get("/get_rag_context/")
@ensure_csrf_cookie
def get_rag_context(request, query: str = "", k: int = 4):
    if not service_registry.rag_service:
        return JsonResponse({"error": "RAG Service offline."})
    doc_segments = service_registry.rag_service.get_context(query, k=k)
    # Convert Langchain Documents to JSON-serializable dicts
    results = [{"page_content": d.page_content, "metadata": d.metadata} for d in doc_segments]
    return JsonResponse({"rag_context": results})

@router.get("/get_grips_context/")
@ensure_csrf_cookie
def get_grips_context(request, query: str = "", k: int = 4):
    if not getattr(service_registry, 'grips_service', None):
        return JsonResponse({"error": "Grips Service offline."})
    doc_segments = service_registry.grips_service.get_grips_context(query, k=k)
    results = [{"page_content": d.page_content, "metadata": d.metadata} for d in doc_segments]
    return JsonResponse({"grips_context": results})

@router.get("/conversation/{conversation_id}/workspace/")
@ensure_csrf_cookie
def get_workspace_info(request, conversation_id: str):
    """Returns the file listing and git history for a conversation's workspace."""
    try:
        conversation = Conversation.objects.get(id=conversation_id)
        if conversation.user_id != request.auth.id:
            return JsonResponse({"error": "Not authorized to access this workspace."}, status=403)
        
        return JsonResponse({
            "files": conversation.get_workspace_files(),
            "git_history": conversation.get_git_history()
        })
    except Conversation.DoesNotExist:
        return JsonResponse({"error": "Conversation not found."}, status=404)

@router.get("/conversation/{conversation_id}/workspace/file/")
@ensure_csrf_cookie
def get_workspace_file(request, conversation_id: str, filename: str, commit_hash: str = "HEAD"):
    """Extracts the content of a file from the workspace at a specific git commit."""
    try:
        conversation = Conversation.objects.get(id=conversation_id)
        if conversation.user_id != request.auth.id:
            return JsonResponse({"error": "Not authorized to access this workspace."}, status=403)
        
        content = conversation.get_file_at_commit(filename, commit_hash)
        if content is None:
            return JsonResponse({"error": "File or commit not found in workspace."}, status=404)
            
        return JsonResponse({
            "filename": filename,
            "commit_hash": commit_hash,
            "content": content
        })
    except Conversation.DoesNotExist:
        return JsonResponse({"error": "Conversation not found."}, status=404)

class OutlineQuery(Schema):
    user_query: str
    max_topics: int = 5

class StateValue(BaseModel):
    name: str = ""
    definition: str = ""

class StateSet(BaseModel):
    state_values: typing.List[StateValue] = []

class Factor(BaseModel):
    name: str
    state_options: StateSet


# Pydantic example
class Hydrant(BaseModel):
    location_name: str = Field(description="name of the hydrant")
    water_static_pressure: int = Field(ge=100, le=650, description="kPa - hydrant static pressure")
    water_residual_pressure: int = Field(ge=100, le=550, description="kPa - hydrant residual pressure")
    peak_flow: int = Field(ge=0, le=1000, description="L / minute - max flow of water from the hydrant")

    @field_validator('location_name')
    @classmethod
    def validate_residual_pressure(cls, v):
        if v == 0:
            raise ValueError("Infants must be defined as months, not 0 years.")
        return v

    @model_validator(mode='after')
    def check_physics(self):
        # The LLM might try to generate a residual higher than static
        if self.residual_pressure >= self.static_pressure:
            raise ValueError(
                f"Physics violation: Residual pressure ({self.residual_pressure}) "
                f"cannot be higher than Static pressure ({self.static_pressure})"
            )
        return self

class OutlineIn(Schema):
    query: str
    schema_key: typing.Union[str, dict]


@router.post("/get_outline/")
@ensure_csrf_cookie
def get_outline(request, payload: OutlineIn):
    if type(payload.schema_key) == str:
        output_type = OUTPUT_TYPES.get(payload.schema_key)
        if output_type is None:
            return JsonResponse({"error": "Schema key not known."})
    elif type(payload.schema_key) == dict:
        output_type = payload.schema_key
    logger.info(" ".join([str(x) for x in ['Get Outline called: types -', type(payload.query), output_type]]))
    outline = service_registry.ai_service.generate_outline(payload.query, output_type, user=request.auth)
    logger.info(" ".join([str(x) for x in ['Outline', outline, type(outline)]]))
    
    outline_data = outline.model_dump() if hasattr(outline, 'model_dump') else outline
    return JsonResponse({"outline": outline_data})


# --- Standard OpenAI API Proxy Endpoints (No Auth) ---

class OpenAIChatMessage(Schema):
    role: str
    content: typing.Union[str, typing.List[typing.Dict[str, typing.Any]]]

class OpenAIJsonSchema(Schema):
    name: str
    schema_dict: dict = Field(..., alias="schema")
    strict: typing.Optional[bool] = False

class OpenAIResponseFormat(Schema):
    type: str
    json_schema_format: typing.Optional[OpenAIJsonSchema] = Field(None, alias="json_schema")

class OpenAIChatCompletionIn(Schema):
    model: typing.Optional[str] = "local-model"
    messages: typing.List[OpenAIChatMessage]
    temperature: typing.Optional[float] = 0.7
    max_tokens: typing.Optional[int] = 1024
    n: typing.Optional[int] = 1
    stream: typing.Optional[bool] = False
    response_format: typing.Optional[OpenAIResponseFormat] = None

class RegexCandidate(BaseModel):
    reasoning: str = Field(description="Brief analysis of the text structure and strategy")
    pattern: str = Field(..., min_length=1, description="The Python regex pattern")

OUTPUT_TYPES = {
    "Factor": Factor,
    "RegexCandidate": RegexCandidate,
}

@router.get("/internal/ping/", auth=None)
@csrf_exempt
def internal_ping(request):
    from django.conf import settings
    from .apps import LazyServiceRegistry

    role = getattr(settings, "VERBAL_ROLE", "unknown")
    is_real_registry = isinstance(service_registry, LazyServiceRegistry)
    ai = service_registry.peek_ai_service() if is_real_registry else getattr(service_registry, "ai_service", None)

    # Fast-path while loading: zero locks AND zero PostgreSQL queries/connections!
    if ai is not None and getattr(ai, "load_state", None) == "loading":
        return JsonResponse({
            "status": "loading",
            "role": role,
            "loading": True,
            "model_loaded": False,
            "model_name": getattr(ai, "loading_model_id", None) or getattr(ai, "model_id", None) or "Loading model...",
        }, status=200)

    try:
        from .models import SystemConfiguration
        config = SystemConfiguration.get_solo()
        if config and config.hosting_backend == SystemConfiguration.HostingBackend.PYTORCH and config.active_local_model:
            raw_state = getattr(ai, "load_state", "idle") if ai is not None else "idle"
            load_state = raw_state if isinstance(raw_state, str) else "idle"
            model_loaded = (ai is not None and getattr(ai, "model", None) is not None)
            raw_err = getattr(ai, "load_error", None) if ai is not None else None
            load_error = raw_err if isinstance(raw_err, str) and raw_err else None
            raw_ai_role = getattr(ai, "role", None) if ai is not None else None
            effective_role = raw_ai_role if isinstance(raw_ai_role, str) and raw_ai_role else role

            if load_state == "loading":
                return JsonResponse({
                    "status": "loading",
                    "role": effective_role,
                    "loading": True,
                    "model_loaded": False,
                    "model_name": config.active_local_model.name,
                }, status=200)

            if not model_loaded:
                if not load_error and effective_role in ("web", "worker", "scheduler"):
                    load_error = (
                        f"Inference endpoint is running in proxy role VERBAL_ROLE='{effective_role}' "
                        "(expected 'inference'); check systemd unit and .env."
                    )
                return JsonResponse({
                    "status": "error",
                    "role": effective_role,
                    "loading": False,
                    "model_loaded": False,
                    "model_name": config.active_local_model.name,
                    "error": load_error or "Model not loaded in PyTorch VRAM"
                }, status=503)

            return JsonResponse({
                "status": "ok",
                "role": role,
                "loading": False,
                "model_loaded": True,
                "model_name": config.active_local_model.name
            }, status=200)
    except Exception as e:
        logger.error(f"Error checking backend status in internal_ping: {e}", exc_info=True)
        return JsonResponse({
            "status": "error",
            "role": role,
            "model_loaded": False,
            "error": f"{type(e).__name__}: {e}",
        }, status=503)

    return JsonResponse({"status": "ok", "role": role})

@router.post("/internal/unload-vram/", auth=None)
@csrf_exempt
def internal_unload_vram(request):
    """Frees in-process PyTorch VRAM and clears CUDA memory cache."""
    try:
        from .apps import LazyServiceRegistry
        if isinstance(service_registry, LazyServiceRegistry):
            ai = service_registry.peek_ai_service() or service_registry.ai_service
        else:
            ai = service_registry.ai_service
        if ai is not None:
            ai.unload_models()
        return JsonResponse({"status": "ok", "message": "VRAM cleared"})
    except Exception as e:
        logger.error(f"Error unloading VRAM: {e}")
        return JsonResponse({"status": "error", "message": str(e)}, status=500)

@router.post("/internal/reload-model/", auth=None)
@csrf_exempt
def internal_reload_model(request):
    """Unloads any active model and reloads according to current SystemConfiguration in a background thread."""
    try:
        import threading
        from django.conf import settings
        from .apps import LazyServiceRegistry
        if isinstance(service_registry, LazyServiceRegistry):
            ai = service_registry.peek_ai_service()
            if ai is None:
                from .ai_service import AIService
                ai = AIService()
                service_registry._ai_service = ai
        else:
            ai = service_registry.ai_service

        raw_ai_role = getattr(ai, "role", None)
        effective_role = (
            raw_ai_role
            if isinstance(raw_ai_role, str) and raw_ai_role
            else getattr(settings, "VERBAL_ROLE", "unknown")
        )
        if effective_role in ("web", "worker", "scheduler"):
            err_msg = (
                f"Inference endpoint misconfigured with VERBAL_ROLE='{effective_role}' "
                "(expected 'inference'); heavy PyTorch VRAM loading is disabled in proxy roles."
            )
            ai.load_state = "error"
            ai.load_error = err_msg
            logger.error("❌ %s", err_msg)
            return JsonResponse({"status": "error", "role": effective_role, "message": err_msg}, status=503)

        # Mark 'loading' synchronously BEFORE returning so immediate follow-up pings
        # from SystemConfigurationAdmin.save_model() see 'loading' rather than a 503 race.
        ai.load_state = "loading"
        ai.load_error = None

        def _reload_worker():
            ai.unload_models()
            if hasattr(ai, "run_model_load_safely"):
                ai.run_model_load_safely()
            else:
                ai.load_models()

        t = threading.Thread(target=_reload_worker, daemon=True)
        t.start()
        return JsonResponse({"status": "ok", "message": "Model reload initiated"})
    except Exception as e:
        logger.exception(f"Error reloading model: {e}")
        return JsonResponse({"status": "error", "message": str(e)}, status=500)


@router.post("/internal/load-model/", auth=None)
@csrf_exempt
def internal_load_model(request):
    """
    WS54 Phase 2: Node-local model reconciliation endpoint.
    Loads a specific LocalAIModel by ID (or unloads VRAM when model_id is None)
    without mutating the global singleton SystemConfiguration.
    """
    try:
        import json
        import threading
        from django.conf import settings
        from .apps import LazyServiceRegistry
        from .models import LocalAIModel

        payload = json.loads(request.body.decode("utf-8") or "{}") if request.body else {}
        model_id = payload.get("model_id")
        sync_mode = bool(payload.get("sync", False))

        if isinstance(service_registry, LazyServiceRegistry):
            ai = service_registry.peek_ai_service()
            if ai is None:
                from .ai_service import AIService
                ai = AIService()
                service_registry._ai_service = ai
        else:
            ai = service_registry.ai_service

        raw_ai_role = getattr(ai, "role", None)
        effective_role = (
            raw_ai_role
            if isinstance(raw_ai_role, str) and raw_ai_role
            else getattr(settings, "VERBAL_ROLE", "unknown")
        )
        if effective_role in ("web", "worker", "scheduler"):
            err_msg = (
                f"Inference endpoint misconfigured with VERBAL_ROLE='{effective_role}' "
                "(expected 'inference'); heavy PyTorch VRAM loading is disabled in proxy roles."
            )
            ai.load_state = "error"
            ai.load_error = err_msg
            logger.error("❌ %s", err_msg)
            return JsonResponse({"status": "error", "role": effective_role, "message": err_msg}, status=503)

        if model_id is None:
            ai.unload_models()
            ai.active_local_model_id = None
            return JsonResponse({"status": "unloaded", "model_id": None})

        target_model = LocalAIModel.objects.filter(pk=model_id).first()
        if target_model is None:
            return JsonResponse({"status": "error", "message": f"LocalAIModel(id={model_id}) not found"}, status=404)

        if (
            getattr(ai, "active_local_model_id", None) == target_model.pk
            and getattr(ai, "load_state", None) == "ready"
        ):
            return JsonResponse({"status": "already_loaded", "model_id": target_model.pk})

        ai.load_state = "loading"
        ai.load_error = None

        def _do_load():
            ai.unload_models()
            ai.load_models(target_local_model=target_model)

        if sync_mode:
            _do_load()
            if getattr(ai, "load_state", None) == "error":
                return JsonResponse(
                    {"status": "error", "model_id": target_model.pk, "message": ai.load_error or "Load failed"},
                    status=500,
                )
            return JsonResponse({"status": "loaded", "model_id": target_model.pk})

        threading.Thread(target=_do_load, daemon=True).start()
        return JsonResponse({"status": "ok", "model_id": target_model.pk, "message": "Model load initiated"})
    except Exception as e:
        logger.exception(f"Error in internal_load_model: {e}")
        return JsonResponse({"status": "error", "message": str(e)}, status=500)

@router.get("/hardware/", auth=None)
@csrf_exempt
def get_hardware_diagnostics(request):
    """Returns host hardware profile, GPU/CPU metrics, and backend recommendations."""
    from .hardware import get_hardware_profile, get_backend_recommendations
    profile = get_hardware_profile()
    rec = get_backend_recommendations(profile)
    return JsonResponse({
        "summary": profile.summary,
        "cuda_available": profile.cuda_available,
        "devices": [
            {
                "index": d.index,
                "name": d.name,
                "total_vram_mb": d.total_vram_mb,
                "free_vram_mb": d.free_vram_mb,
                "used_vram_mb": d.used_vram_mb,
                "compute_capability": d.compute_capability_str,
                "supports_bf16": d.supports_bf16,
                "supports_fp16": d.supports_fp16,
                "supports_flash_attention": d.supports_flash_attention,
            }
            for d in profile.devices
        ],
        "host_cpu": {
            "physical_cores": profile.host_cpu.physical_cores,
            "total_threads": profile.host_cpu.total_threads,
            "total_ram_gb": profile.host_cpu.total_ram_gb,
            "available_ram_gb": profile.host_cpu.available_ram_gb,
        },
        "recommendations": rec.to_dict(),
    })

def _resolve_active_model_identifier(fallback_model: str = "local-model") -> str:
    """Resolve the active serving model name for OpenAI chat completion payloads."""
    try:
        from .models import SystemConfiguration

        config = SystemConfiguration.get_solo()
        if config:
            backend_attr_map = {
                SystemConfiguration.HostingBackend.OLLAMA: ("active_ollama_model",),
                SystemConfiguration.HostingBackend.VLLM: ("active_vllm_model",),
                SystemConfiguration.HostingBackend.LLAMACPP: ("active_mini_model", "active_llamacpp_model"),
                SystemConfiguration.HostingBackend.PYTORCH: ("active_local_model",),
            }
            for attr in backend_attr_map.get(config.hosting_backend, ()):
                model_obj = getattr(config, attr, None)
                if model_obj:
                    return (
                        getattr(model_obj, "name", None)
                        or getattr(model_obj, "hf_model_id", None)
                        or getattr(model_obj, "gguf_filename", None)
                    )
    except Exception as e:
        logger.debug(f"Could not resolve active model identifier from SystemConfiguration: {e}")

    ai_serv = service_registry._ai_service
    if ai_serv and getattr(ai_serv, "model_id", None):
        return ai_serv.model_id
    return fallback_model or "local-model"


@router.post("/v1/chat/completions", auth=None)
@csrf_exempt
def openai_chat_completions(request, payload: OpenAIChatCompletionIn):
    try:
        messages = [{"role": m.role, "content": m.content} for m in payload.messages]
        max_tokens = payload.max_tokens or 1500
        resolved_model = _resolve_active_model_identifier(payload.model)
        
        # Route structured output vs standard generation
        if payload.response_format and payload.response_format.type == "json_schema":
            schema_obj = payload.response_format.json_schema_format
            schema_dict = schema_obj.schema_dict if schema_obj else {}
            schema_name = schema_obj.name if schema_obj else ""

            
            response_schema = schema_dict
            
            # Attempt to resolve the Pydantic class by name to enable native validation & FSM setup
            if schema_name in OUTPUT_TYPES:
                response_schema = OUTPUT_TYPES[schema_name]
            else:
                try:
                    from background_resources.rag_service import OUTPUT_TYPES as RAG_OUTPUT_TYPES
                    if schema_name in RAG_OUTPUT_TYPES:
                        response_schema = RAG_OUTPUT_TYPES[schema_name]
                except ImportError:
                    pass
                
                if response_schema == schema_dict:
                    try:
                        import benchmarking.generators as bg
                        if hasattr(bg, schema_name):
                            response_schema = getattr(bg, schema_name)
                    except ImportError:
                        pass
                
                if response_schema == schema_dict:
                    try:
                        import metacognition.actions as ma
                        if hasattr(ma, schema_name):
                            response_schema = getattr(ma, schema_name)
                    except ImportError:
                        pass

                if response_schema == schema_dict:
                    try:
                        import grips.tasks as gt
                        if hasattr(gt, schema_name):
                            response_schema = getattr(gt, schema_name)
                    except ImportError:
                        pass

                if response_schema == schema_dict:
                    try:
                        import metacognition.compiler as mc
                        if hasattr(mc, schema_name):
                            response_schema = getattr(mc, schema_name)
                    except ImportError:
                        pass
            
            result = service_registry.ai_service.generate_outline(
                messages=messages,
                response_schema=response_schema,
                max_new_tokens=max_tokens,
                temperature=payload.temperature,
                num_return_sequences=payload.n,
                log_kwargs={"skip_log": True}
            )
            
            results_list = result if isinstance(result, list) else [result]
            choices = []
            for r in results_list:
                if hasattr(r, 'model_dump'):
                    content = json.dumps(r.model_dump())
                elif isinstance(r, dict):
                    content = json.dumps(r)
                else:
                    # JsonSchema generations return strings directly
                    content = str(r)
                choices.append({"message": {"role": "assistant", "content": content}})
                
            return JsonResponse({"model": resolved_model, "choices": choices})
        elif payload.stream:
            from django.http import StreamingHttpResponse
            import threading

            cancel_event = threading.Event()

            def _sse_stream():
                try:
                    for chunk in service_registry.ai_service.stream_local_response(
                        messages=messages,
                        max_new_tokens=max_tokens,
                        temperature=payload.temperature if payload.temperature is not None else 0.7,
                        cancel_event=cancel_event,
                    ):
                        frame = {
                            "model": resolved_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": chunk},
                                    "finish_reason": None,
                                }
                            ],
                        }
                        yield f"data: {json.dumps(frame)}\n\n"
                    done_frame = {
                        "model": resolved_model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }
                    yield f"data: {json.dumps(done_frame)}\n\n"
                    yield "data: [DONE]\n\n"
                finally:
                    cancel_event.set()

            resp = StreamingHttpResponse(_sse_stream(), content_type="text/event-stream")
            resp["Cache-Control"] = "no-cache"
            resp["X-Accel-Buffering"] = "no"
            return resp
        else:
            results = service_registry.ai_service.generate_response2(
                messages=messages,
                max_new_tokens=max_tokens,
                temperature=payload.temperature,
                num_return_sequences=payload.n,
                log_kwargs={"skip_log": True}
            )
            choices = [{"message": {"role": "assistant", "content": str(r)}} for r in results]
            return JsonResponse({"model": resolved_model, "choices": choices})
    except Exception as e:
        logger.exception(f"❌ Error handling /v1/chat/completions: {e}")
        return JsonResponse({
            "error": {
                "message": str(e),
                "type": type(e).__name__,
                "code": 500
            }
        }, status=500)

# --- PDF Viewer Endpoint ---

@router.get("/view_document/{doc_id}/", auth=None)
def view_document_pdf(request, doc_id: int):
    """
    Serves a document's PDF file with the X-Frame-Options header set to SAMEORIGIN,
    allowing it to be embedded in an iframe within the Django admin.
    """
    try:
        doc = Document.objects.get(id=doc_id)
        if doc.file and doc.file.name.lower().endswith('.pdf'):
            response = FileResponse(doc.file.open('rb'), content_type='application/pdf')
            response['X-Frame-Options'] = 'SAMEORIGIN'
            return response
        else:
            return HttpResponse("Document has no associated PDF file.", status=404)
    except Document.DoesNotExist:
        return HttpResponse("Document not found.", status=404)

# --- Admin Helper Endpoints ---

class RegexSuggestIn(Schema):
    description: str
    term_description: str = ""
    definition_description: str = ""
    examples: str = ""
    document_id: typing.Optional[int] = None

class RegexCandidate(BaseModel):
    reasoning: str = Field(description="Brief analysis of the text structure and strategy")
    pattern: str = Field(..., min_length=1, description="The Python regex pattern")

@router.post("/admin/suggest_regex/")
@ensure_csrf_cookie
def suggest_regex(request, payload: RegexSuggestIn):
    """
    Asks the AI to generate a regex based on description and examples.
    """
    # 1. Fetch Sample Text for "Genetic" Evaluation
    sample_text = ""
    if payload.document_id:
        try:
            doc = Document.objects.get(id=payload.document_id)
            chunks, chunk_ids = service_registry.rag_service.convert_chunk_store_document(doc)
            if not chunks and chunk_ids:
                chunks = service_registry.rag_service.store.mget(chunk_ids)
                chunks = [c for c in chunks if c]
            
            # Use first 5 chunks as test ground
            if chunks:
                sample_text = "\n".join([c.page_content for c in chunks[:5]])
        except Document.DoesNotExist:
            pass

    prompt = f"""
    You are a regular expression expert. 
    Task: Create simple, logical Python regex pattern (compatible with re.findall) to extract structured data from a text document.
    
    CRITICAL REQUIREMENT: Each regex MUST capture exactly two groups.
    Group 1: {payload.term_description if payload.term_description else "The term or key being defined"}
    Group 2: {payload.definition_description if payload.definition_description else "The definition or value"}
    
    Context/Description: {payload.description}

    Positive Examples (lines that should match):
    {payload.examples if payload.examples else "No examples provided. Rely strictly on the description."}
    
    GUIDELINES:
    1. GENERALIZE: Do not overfit to the specific words in the examples. Match the structure (e.g. "Word: Definition"). 
    2. LOOK TO PUNCTUATION: Significant structure is usually expressed in punctuation and whitespace characters.
    3. COMPATIBILITY: Python's re module DOES NOT support variable-width look-behind assertions. Do not use them.
    4. TWO GROUPS PER MATCH: Use non-capturing groups (?:...) for any grouping that is not the Term (Group 1) or Definition (Group 2). Each match must be a 2-tuple because they are to be stored as a Key and Value.  
    5. NO NESTING: Do not nest groups.
    
    OUTPUT FORMAT:
    Your response MUST consist of ONLY THE REGEX. Don't include any labels, introductions or preambles.
    
    """
    
    messages = [{"role": "user", "content": prompt}]
    logger.info(" ".join([str(x) for x in ['MESSAGES FOR REGEX:', messages]]))
    try:
        # Use the standard LLM pipeline which has do_sample=True for diversity
        responses = service_registry.ai_service.generate_outline(messages=messages, response_schema=RegexCandidate, max_new_tokens=2048, num_return_sequences=10)
        
        candidates = []
        logger.info(responses)
        for raw_response in responses:
            try:
                if isinstance(raw_response, dict) and "error" in raw_response:
                    continue
                if isinstance(raw_response, RegexCandidate):
                    candidates.append(raw_response.pattern)
                elif isinstance(raw_response, dict):
                    candidates.append(RegexCandidate.model_validate(raw_response).pattern)
                elif isinstance(raw_response, str):
                    # Clean up markdown code blocks if present
                    clean_json = raw_response.replace("```json", "").replace("```", "").strip()
                    candidates.append(RegexCandidate.model_validate_json(clean_json).pattern)
            except Exception:
                continue
        
        # Deduplicate candidates preserving order
        seen = set()
        unique_candidates = []
        for c in candidates:
            c_clean = c.strip()
            if c_clean and c_clean not in seen:
                unique_candidates.append(c_clean)
                seen.add(c_clean)
        candidates = unique_candidates
    except Exception as e:
        return JsonResponse({"error": f"AI generation failed: {str(e)}"})

    if not candidates:
        return JsonResponse({"error": "AI returned no candidates."})

    # --- Genetic Selection / Ranking ---
    best_regex = None
    best_score = -1
    
    scored_candidates = []
    logger.info(candidates)
    for pattern in candidates:
        try:
            # Compile with MULTILINE automatically to be forgiving
            c_regex = re.compile(pattern, re.MULTILINE)
            if c_regex.groups != 2:
                continue
            
            matches = c_regex.findall(sample_text)
            match_count = len(matches)
            
            # Heuristics for Quality
            # 1. Term Length Sanity: Terms shouldn't be massive (e.g. > 100 chars)
            #    If they are, the regex is likely too greedy (e.g. matching whole lines as terms)
            avg_term_len = sum(len(m[0]) for m in matches) / match_count if match_count > 0 else 0
            
            score = match_count
            
            # Penalize greedy terms
            if avg_term_len > 100:
                score = 0
            
            scored_candidates.append({"regex": pattern, "score": score, "matches": match_count})
            
            if score > best_score:
                best_score = score
                best_regex = pattern
                
        except re.error:
            continue
    logger.info(" ".join([str(x) for x in ['scored candidates', scored_candidates]]))
    if best_regex:
        return JsonResponse({"regex": best_regex, "candidates_evaluated": len(candidates), "best_match_count": best_score})
    
    return JsonResponse({"error": f"Generated {len(candidates)} candidates but none were valid or found matches."})

class RegexPreviewIn(Schema):
    document_id: typing.Optional[int] = None
    chunk_id: typing.Optional[str] = None
    regex: str

@router.post("/admin/preview_regex/")
@ensure_csrf_cookie
def preview_regex(request, payload: RegexPreviewIn):
    """
    Tests a regex against a specific chunk or the first 5 chunks of a document.
    """
    try:
        target_chunks = []
        
        # 1. Try to get specific chunk if selected
        if payload.chunk_id:
            chunks = service_registry.rag_service.store.mget([payload.chunk_id])
            if chunks and chunks[0]:
                target_chunks = [chunks[0]]

        # 2. Fallback to document chunks
        if not target_chunks and payload.document_id:
            doc = Document.objects.get(id=payload.document_id)
            # We grab chunks. If not indexed, we generate them in memory.
            chunks, chunk_ids = service_registry.rag_service.convert_chunk_store_document(doc)
            
            # If chunks are reused (already indexed), fetch them from store so we can process them
            if not chunks and chunk_ids:
                chunks = service_registry.rag_service.store.mget(chunk_ids)
                chunks = [c for c in chunks if c] # Filter Nones
            
            if chunks:
                # Test against the first 5 chunks to ensure we catch patterns that might start later
                target_chunks = chunks[:5]
        
        if not target_chunks:
            return JsonResponse({"matches": [], "sample_text": "No text found."})

        sample_text = "\n\n--- CHUNK BREAK ---\n\n".join([c.page_content for c in target_chunks])
        
        # Use the RAG service's extraction logic to ensure consistency
        # We reuse get_glossary_terms logic but generic
        try:
            pattern = re.compile(payload.regex)
            matches = pattern.findall(sample_text)
            # Limit matches to top 10 to avoid huge payloads
            return JsonResponse({
                "matches": [str(m) for m in matches[:10]], 
                "count": len(matches),
                "sample_text": sample_text  # Return full text of the 5 chunks for inspection
            })
        except re.error as e:
            return JsonResponse({"error": f"Invalid Regex: {e}"})
            
    except Document.DoesNotExist:
        return JsonResponse({"error": "Document not found."})

class AbbreviationPreviewIn(Schema):
    document_id: typing.Optional[int] = None
    chunk_id: typing.Optional[str] = None

@router.post("/admin/preview_abbreviations/")
@ensure_csrf_cookie
def preview_abbreviations(request, payload: AbbreviationPreviewIn):
    """
    Tests abbreviation extraction against a specific chunk or the first 5 chunks.
    """
    try:
        target_chunks = []
        
        if payload.chunk_id:
            chunks = service_registry.rag_service.store.mget([payload.chunk_id])
            if chunks and chunks[0]:
                target_chunks = [chunks[0]]

        if not target_chunks and payload.document_id:
            doc = Document.objects.get(id=payload.document_id)
            chunks, chunk_ids = service_registry.rag_service.convert_chunk_store_document(doc)
            if not chunks and chunk_ids:
                chunks = service_registry.rag_service.store.mget(chunk_ids)
                chunks = [c for c in chunks if c]
            if chunks:
                target_chunks = chunks[:5]

        if not target_chunks:
            return JsonResponse({"abbreviations": [], "sample_text": "No text found."})

        sample_text = "\n\n".join([c.page_content for c in target_chunks])
        
        nlp_service = service_registry.nlp_service
        model = nlp_service.get_abbreviation_model()
        doc = model(sample_text)
        
        abbreviations = []
        if doc._.abbreviations:
            for abrv in doc._.abbreviations:
                abbreviations.append(f"{abrv.text}: {abrv._.long_form.text}")
        
        return JsonResponse({"abbreviations": abbreviations, "count": len(abbreviations), "sample_text": sample_text[:1000] + "..."})

    except Exception as e:
        return JsonResponse({"error": str(e)})

class PromptPreviewIn(Schema):
    document_id: typing.Optional[int] = None
    chunk_id: typing.Optional[str] = None
    prompt: str

@router.post("/admin/preview_prompt/")
@ensure_csrf_cookie
def preview_prompt(request, payload: PromptPreviewIn):
    """
    Tests a prompt against a specific chunk or the first chunk of a document.
    """
    try:
        target_chunk = None
        
        # 1. Try to get specific chunk if selected
        if payload.chunk_id:
            chunks = service_registry.rag_service.store.mget([payload.chunk_id])
            if chunks and chunks[0]:
                target_chunk = chunks[0]
        
        # 2. Fallback to first chunk of document
        if not target_chunk and payload.document_id:
            doc = Document.objects.get(id=payload.document_id)
            # We grab chunks. If not indexed, we generate them in memory.
            chunks, chunk_ids = service_registry.rag_service.convert_chunk_store_document(doc)
            
            # If chunks are reused (already indexed), fetch them from store
            if not chunks and chunk_ids:
                chunks = service_registry.rag_service.store.mget(chunk_ids)
                chunks = [c for c in chunks if c] # Filter Nones
            
            if chunks:
                target_chunk = chunks[0]

        if not target_chunk:
            return JsonResponse({"error": "No text found. Select a document or a specific chunk."})
        
        result = service_registry.rag_service.get_chunk_summary(target_chunk.page_content, custom_prompt=payload.prompt)
        
        return JsonResponse({
            "long_form": result.long_form,
            "short_form": result.short_form,
            "keywords": result.keywords,
            "sample_text": target_chunk.page_content[:1000] + "..."
        })
            
    except Document.DoesNotExist:
        return JsonResponse({"error": "Document not found."})
    except Exception as e:
        return JsonResponse({"error": f"Error generating summary: {str(e)}"})

# --- Admin Cache Downloader Endpoints ---

class DownloadModelIn(Schema):
    model_id: int

@router.post("/admin/download_model_cache/")
@csrf_exempt
def start_download_model_cache(request, payload: DownloadModelIn):
    from llm_api.models import LocalAIModel
    from llm_api.tasks import download_model_cache
    try:
        model = LocalAIModel.objects.get(id=payload.model_id)
        task = download_model_cache.enqueue(model.hf_model_id)
        return JsonResponse({"task_id": task.id})
    except LocalAIModel.DoesNotExist:
        return JsonResponse({"error": "Model not found."}, status=404)

@router.get("/admin/download_model_status/{task_id}/")
@csrf_exempt
def check_download_model_status(request, task_id: str):
    from django.core.cache import cache
    progress = cache.get(f"model_download_progress_{task_id}")
    if progress:
        return JsonResponse(progress)
    return JsonResponse({"status": "Unknown or Finished", "percentage": 100})


# --- WS54 Phase 3: Federated Workspace Artifact Endpoints ---

@router.get("/node/artifacts/{artifact_id}/", auth=None)
@csrf_exempt
def node_serve_artifact(request, artifact_id: str):
    """HMAC-authenticated inter-node read endpoint serving a local conversation artifact."""
    import os
    from django.http import HttpResponse
    from llm_api.artifacts import resolve_safe_artifact_path, verify_cluster_request
    from llm_api.models import WorkspaceArtifact

    if not verify_cluster_request("GET", request.path, request.META):
        return JsonResponse({"status": "error", "detail": "Invalid or missing cluster HMAC signature."}, status=403)

    artifact = WorkspaceArtifact.objects.select_related("conversation").filter(id=artifact_id).first()
    if artifact is None:
        return JsonResponse({"status": "error", "detail": "Artifact not found."}, status=404)

    try:
        abs_path = resolve_safe_artifact_path(artifact.conversation, artifact.relative_path)
    except ValueError as exc:
        return JsonResponse({"status": "error", "detail": str(exc)}, status=400)

    if not os.path.isfile(abs_path):
        return JsonResponse({"status": "error", "detail": "Artifact file not present on this node."}, status=404)

    with open(abs_path, "rb") as f:
        data = f.read()
    resp = HttpResponse(data, content_type=artifact.media_type or "application/octet-stream")
    resp["X-Artifact-Sha256"] = artifact.sha256
    return resp


@router.put("/node/artifacts/{artifact_id}/mirror/", auth=None)
@csrf_exempt
def node_mirror_artifact(request, artifact_id: str):
    """HMAC-authenticated binary mirror receiver on the Principal node."""
    import hashlib
    import os
    from llm_api.artifacts import resolve_safe_artifact_path, verify_cluster_request
    from llm_api.models import WorkspaceArtifact

    if not verify_cluster_request("PUT", request.path, request.META):
        return JsonResponse({"status": "error", "detail": "Invalid or missing cluster HMAC signature."}, status=403)

    artifact = WorkspaceArtifact.objects.select_related("conversation").filter(id=artifact_id).first()
    if artifact is None:
        return JsonResponse({"status": "error", "detail": "Artifact not found."}, status=404)

    payload = request.body or b""
    expected_sha = request.META.get("HTTP_X_ARTIFACT_SHA256") or artifact.sha256
    actual_sha = hashlib.sha256(payload).hexdigest()
    if expected_sha and actual_sha != expected_sha:
        return JsonResponse(
            {"status": "error", "detail": f"SHA256 mismatch: expected {expected_sha}, got {actual_sha}."},
            status=400,
        )

    try:
        abs_path = resolve_safe_artifact_path(artifact.conversation, artifact.relative_path)
    except ValueError as exc:
        return JsonResponse({"status": "error", "detail": str(exc)}, status=400)

    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "wb") as f:
        f.write(payload)

    artifact.mirrored_on_principal = True
    artifact.size_bytes = len(payload)
    artifact.sha256 = actual_sha
    artifact.save(update_fields=["mirrored_on_principal", "size_bytes", "sha256"])
    return JsonResponse({"status": "mirrored", "artifact_id": str(artifact.id), "size_bytes": len(payload)})


@router.get("/artifacts/{artifact_id}/content/", auth=None)
def serve_federated_artifact_content(request, artifact_id: str):
    """
    Unified multi-web artifact content endpoint (local -> Postgres text mirror ->
    Principal mirror -> origin node proxy -> clean 503 offline status).
    """
    import os
    from django.http import HttpResponse
    from llm_api.artifacts import resolve_artifact_bytes
    from llm_api.models import WorkspaceArtifact

    artifact = (
        WorkspaceArtifact.objects.select_related("conversation", "origin_node")
        .filter(id=artifact_id)
        .first()
    )
    if artifact is None:
        return JsonResponse({"status": "error", "detail": "Artifact not found."}, status=404)

    data, source, detail = resolve_artifact_bytes(artifact)
    if data is None:
        return JsonResponse(
            {
                "status": "offline",
                "artifact_id": str(artifact.id),
                "origin_node": artifact.origin_node_id,
                "detail": detail,
            },
            status=503,
        )

    resp = HttpResponse(data, content_type=artifact.media_type or "application/octet-stream")
    filename = os.path.basename(artifact.relative_path)
    resp["Content-Disposition"] = f'inline; filename="{filename}"'
    resp["X-Artifact-Source"] = source
    return resp


@router.get("/conversations/{conversation_id}/artifacts/", auth=None)
def list_conversation_artifacts(request, conversation_id: str):
    """Lists all federated WorkspaceArtifacts produced for a conversation across all nodes."""
    from llm_api.artifacts import get_artifact_availability
    from llm_api.models import WorkspaceArtifact

    artifacts = (
        WorkspaceArtifact.objects.select_related("origin_node")
        .filter(conversation_id=conversation_id)
        .order_by("-created_at")
    )
    items = []
    for art in artifacts:
        state, label = get_artifact_availability(art)
        items.append({
            "id": str(art.id),
            "relative_path": art.relative_path,
            "artifact_kind": art.artifact_kind,
            "media_type": art.media_type,
            "size_bytes": art.size_bytes,
            "origin_node": art.origin_node_id,
            "pack_slug": art.pack_slug,
            "mirrored_on_principal": art.mirrored_on_principal,
            "has_text_mirror": bool(art.text_content),
            "availability_state": state,
            "availability_label": label,
            "content_url": f"/api/llm/artifacts/{art.id}/content/",
            "created_at": art.created_at.isoformat(),
        })
    return JsonResponse({"conversation_id": str(conversation_id), "artifacts": items})


import csv
import itertools
import json
import logging
import time
from typing import Generator

from django.contrib.admin.views.decorators import staff_member_required
from django.db import close_old_connections, connection, transaction
from django.http import HttpResponse, StreamingHttpResponse, JsonResponse, HttpResponseForbidden, HttpResponseNotFound
from django.shortcuts import render, get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from background_resources.models import Document
from llm_api.apps import service_registry
from llm_api.models import LocalAIModel, LoRAAdapter, MiniModel
from metacognition.datastar import DatastarSSE
from .curation import curate_and_export_dataset, HarvestConfig
from .runner import (
    _calculate_semantic_similarity,
    _evaluate_llm_metrics,
    resolve_experiment_model,
    switch_experiment_runtime,
)
from .hardware import (
    detect_hardware_profile,
    recommend_training_config,
    TrainingConfig,
    estimate_scenario_latency,
)
from .hub import (
    get_operational_status,
    get_smart_opportunities,
    get_nuanced_leaderboard,
    get_grouped_history,
)
from .training import train_lora_adapter
from .closed_loop import run_closed_loop_ab_evaluation
from .retrieval_adapter import retrieve_benchmark_context
from .models import (
    Investigation,
    Experiment,
    BenchmarkRun,
    BenchmarkResult,
    BenchmarkScenario,
    ScenarioGroup,
    BenchmarkCorpus,
    FineTuningDataset,
)

logger = logging.getLogger(__name__)


def studio_view(request):
    """
    Main Benchmarking Studio view.
    Renders the consolidated dark-slate reactive interface with the Matrix Composer,
    Live Telemetry Streamer, Scenario Browser, A-Standard Inspector, and QLoRA Training Drawer.
    """
    investigations = Investigation.objects.all().order_by("-id")
    scenario_groups = list(ScenarioGroup.objects.all().prefetch_related("scenarios").order_by("-id"))
    try:
        datasets = list(FineTuningDataset.objects.all().order_by("-id"))
    except Exception as e:
        logger.warning(f"Could not load datasets (possibly unmigrated dev db): {e}")
        datasets = []

    try:
        adapters = list(LoRAAdapter.objects.select_related("base_model", "dataset").order_by("-id"))
    except Exception as e:
        logger.warning(f"Could not load adapters: {e}")
        adapters = []
    
    first_group = scenario_groups[0] if scenario_groups else None
    if first_group:
        active_scenarios = first_group.scenarios.all()
    else:
        active_scenarios = BenchmarkScenario.objects.all()[:20]

    recent_runs = list(
        BenchmarkRun.objects.select_related("experiment", "experiment__investigation")
        .prefetch_related("results")
        .order_by("-timestamp")[:10]
    )
    latest_run = recent_runs[0] if recent_runs else None

    # Active model & backend discovery (fast query via SystemConfiguration singleton; avoids lazy-loading AI service)
    active_model_id = "Default"
    active_backend = "PyTorch / Local"
    try:
        from llm_api.models import SystemConfiguration
        sys_config = SystemConfiguration.get_solo()
        active_backend = sys_config.get_hosting_backend_display()
        if sys_config.hosting_backend == "ollama" and sys_config.active_ollama_model:
            active_model_id = sys_config.active_ollama_model.name or sys_config.active_ollama_model.hf_model_id
        elif sys_config.hosting_backend == "vllm" and sys_config.active_vllm_model:
            active_model_id = sys_config.active_vllm_model.name or sys_config.active_vllm_model.hf_model_id
        elif sys_config.active_local_model:
            active_model_id = sys_config.active_local_model.name or sys_config.active_local_model.hf_model_id
        elif getattr(service_registry, "_ai_service", None) is not None:
            active_model_id = getattr(service_registry._ai_service, "model_id", "Default")
    except Exception as e:
        logger.debug(f"Could not load active system model configuration: {e}")

    # Hardware detection and adaptive config
    hardware = detect_hardware_profile()
    rec_config = recommend_training_config(hardware)
    estimated_latency_per_query = estimate_scenario_latency(hardware)

    # Operational Hub, Nuanced Leaderboard, and Grouped History
    operational_status = get_operational_status()
    smart_opportunities = get_smart_opportunities(limit=3)
    leaderboard_data = get_nuanced_leaderboard()
    grouped_history = get_grouped_history(group_by="investigation")
    total_runs_count = BenchmarkRun.objects.count()

    try:
        local_models = list(LocalAIModel.objects.all().order_by("name", "id"))
    except Exception as e:
        logger.warning(f"Could not load LocalAIModels: {e}")
        local_models = []

    try:
        mini_models = list(MiniModel.objects.filter(is_active=True).order_by("name", "id"))
    except Exception as e:
        logger.warning(f"Could not load MiniModels: {e}")
        mini_models = []

    trainable_models = [
        m for m in local_models
        if m.hf_model_id and not m.gguf_file_path and not str(m.quantization_mode).startswith("gguf")
    ] or [m for m in local_models if m.hf_model_id]

    try:
        from metacognition.models import CognitiveBlueprint
        blueprints = list(
            CognitiveBlueprint.objects.prefetch_related("steps", "steps__sub_blueprint").all().order_by("name")
        )
    except Exception as e:
        logger.warning(f"Could not load CognitiveBlueprints: {e}")
        blueprints = []

    context = {
        "investigations": investigations,
        "scenario_groups": scenario_groups,
        "active_group": first_group,
        "active_scenarios": active_scenarios,
        "recent_runs": recent_runs,
        "latest_run": latest_run,
        "active_run_view": bool(latest_run and latest_run.results.all()),
        "active_model_id": active_model_id,
        "active_backend": active_backend,
        "local_models": local_models,
        "mini_models": mini_models,
        "trainable_models": trainable_models,
        "datasets": datasets,
        "adapters": adapters,
        "blueprints": blueprints,
        "hardware": hardware,
        "rec_config": rec_config,
        "estimated_latency_per_query": estimated_latency_per_query,
        "operational_status": operational_status,
        "smart_opportunities": smart_opportunities,
        "leaderboard": leaderboard_data.scored_entries,
        "defect_entries": leaderboard_data.defect_entries,
        "grouped_history": grouped_history,
        "group_by": "investigation",
        "group_by_label": "Investigation Project",
        "selected_sg_id": None,
        "total_runs_count": total_runs_count,
        "current_time": timezone.now(),
    }
    return render(request, "benchmarking/studio.html", context)


@require_GET
def leaderboard_api(request):
    """
    Reactive Datastar SSE endpoint for filtering the Nuanced Leaderboard by ScenarioGroup.
    Separates assessed performance rankings from environmental/system defects.
    """
    scenario_group_id = request.GET.get("scenario_group_id")
    scenario_groups = ScenarioGroup.objects.all().prefetch_related("scenarios").order_by("-id")
    leaderboard_data = get_nuanced_leaderboard(scenario_group_id=int(scenario_group_id) if scenario_group_id else None)
    context = {
        "leaderboard": leaderboard_data.scored_entries,
        "defect_entries": leaderboard_data.defect_entries,
        "scenario_groups": scenario_groups,
        "selected_sg_id": scenario_group_id,
    }
    html = render(request, "benchmarking/partials/hub_leaderboard.html", context).content.decode("utf-8")
    sse = DatastarSSE.patch_elements(html) + "\n" + DatastarSSE.patch_signals({"leaderboardScenarioGroup": scenario_group_id or ""})
    response = HttpResponse(sse, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@require_POST
def resolve_run_api(request, run_id):
    """
    Staff-only Datastar SSE endpoint to mark a historical failed benchmark run as resolved.
    Records the signing-off staff user and timestamp, then re-renders the leaderboard defect drawer
    so the resolved defect is immediately removed from the active view.
    """
    if not request.user.is_authenticated or not request.user.is_staff:
        return HttpResponseForbidden("Staff authentication required to sign off on benchmark run resolutions.")

    try:
        run = BenchmarkRun.objects.get(pk=run_id)
    except BenchmarkRun.DoesNotExist:
        return HttpResponseNotFound("BenchmarkRun not found.")

    notes = request.POST.get("notes", "Resolved from Benchmark Studio Hub")
    run.mark_resolved(user=request.user, notes=notes)

    scenario_group_id = request.POST.get("scenario_group_id") or request.GET.get("scenario_group_id")
    scenario_groups = ScenarioGroup.objects.all().prefetch_related("scenarios").order_by("-id")
    leaderboard_data = get_nuanced_leaderboard(
        scenario_group_id=int(scenario_group_id) if scenario_group_id else None,
        include_resolved=False
    )
    context = {
        "leaderboard": leaderboard_data.scored_entries,
        "defect_entries": leaderboard_data.defect_entries,
        "scenario_groups": scenario_groups,
        "selected_sg_id": scenario_group_id,
        "user": request.user,
    }
    html = render(request, "benchmarking/partials/hub_leaderboard.html", context).content.decode("utf-8")
    sse = DatastarSSE.patch_elements(html)
    response = HttpResponse(sse, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@require_GET
def grouped_history_api(request):
    """
    Reactive Datastar SSE endpoint for reorganizing benchmark history along 4 grouping axes.
    """
    group_by = request.GET.get("group_by", "investigation")
    grouped_history = get_grouped_history(group_by=group_by)
    group_by_labels = {
        "scenario_group": "Scenario Group (Corpus)",
        "hosting_backend": "Hosting Backend (Runtime)",
        "investigation": "Investigation Project",
        "model": "Target AI Model",
    }
    context = {
        "grouped_history": grouped_history,
        "group_by": group_by,
        "group_by_label": group_by_labels.get(group_by, group_by.title()),
    }
    html = render(request, "benchmarking/partials/hub_grouped_history.html", context).content.decode("utf-8")
    sse = DatastarSSE.patch_elements(html) + "\n" + DatastarSSE.patch_signals({"activeHistoryGroup": group_by})
    response = HttpResponse(sse, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@require_POST
def run_benchmark_api(request):
    """
    Handles submission from the Combinatorial Matrix Experiment Composer.
    Requires user authentication to dispatch high-demand GPU benchmarking jobs.
    Creates the Investigation (or appends to existing), generates the full Cartesian product of Experiments across
    (models × hosting backends × RAG strategies), registers the Runs, and yields a Datastar SSE
    fragment that initiates real-time telemetry streaming in #run-monitor.
    """
    if not request.user.is_authenticated:
        frag = """
        <div id="run-monitor" class="panel-body">
            <div style="padding: 2.5rem 1.5rem; text-align: center; color: var(--text-secondary);">
                <div class="badge badge-warning" style="margin-bottom: 0.6rem;">🔒 Authentication Required</div>
                <div style="font-weight: 700; color: var(--text-primary); font-size: 1.05rem;">Sign In Required to Dispatch Benchmarks</div>
                <p style="font-size: 0.85rem; color: var(--text-muted); margin-top: 0.35rem; max-width: 440px; margin-left: auto; margin-right: auto;">
                    Anonymous visitors have read-only access to leaderboard rankings, history, and scenario catalogs. Please log in to launch GPU inference benchmark runs.
                </p>
                <a href="/admin/login/?next=/benchmarking/studio/" class="btn btn-primary btn-sm" style="margin-top: 1rem; display: inline-block;">
                    Sign In &rarr;
                </a>
            </div>
        </div>
        """
        sse_response = DatastarSSE.patch_elements(frag, selector="#run-monitor", mode="morph")
        return HttpResponse(sse_response, content_type="text/event-stream")

    investigation_id = request.POST.get("investigation_id")
    investigation_mode = request.POST.get("investigation_mode", "new")
    experiment_name = request.POST.get("experiment_name", "Matrix Trial")

    # Read multi-select variable lists with single-select fallbacks
    model_ids = request.POST.getlist("model_ids")
    if not model_ids and request.POST.get("model_id"):
        model_ids = [request.POST.get("model_id")]
    if not model_ids:
        model_ids = ["current"]

    hosting_backends = request.POST.getlist("hosting_backends")
    if not hosting_backends and request.POST.get("hosting_backend"):
        hosting_backends = [request.POST.get("hosting_backend")]
    if not hosting_backends:
        hosting_backends = ["pytorch"]

    rag_strategies = request.POST.getlist("rag_strategies")
    if not rag_strategies and request.POST.get("rag_strategy"):
        rag_strategies = [request.POST.get("rag_strategy")]
    if not rag_strategies:
        rag_strategies = ["none"]

    scenario_group_id = request.POST.get("scenario_group_id")
    iterations = int(request.POST.get("iterations", 1))
    chunk_size = int(request.POST.get("chunk_size", 512))

    # Resolve or create Investigation
    if investigation_mode == "append" and investigation_id and investigation_id != "new":
        investigation = get_object_or_404(Investigation, pk=investigation_id)
    else:
        new_name = request.POST.get("new_investigation_name", "").strip()
        if new_name:
            inv_title = new_name
        elif experiment_name:
            inv_title = experiment_name
        else:
            inv_title = f"Investigation {timezone.now().strftime('%Y-%m-%d %H:%M')}"
        investigation = Investigation.objects.create(
            name=inv_title,
            description=f"Combinatorial Matrix: {len(model_ids)} models × {len(hosting_backends)} backends × {len(rag_strategies)} RAG strategies.",
        )

    # Resolve ScenarioGroup
    scenario_group = None
    if scenario_group_id:
        scenario_group = get_object_or_404(ScenarioGroup, pk=scenario_group_id)

    # Resolve or create a fallback BenchmarkCorpus if none attached
    corpus = BenchmarkCorpus.objects.first()
    if not corpus:
        corpus = BenchmarkCorpus.objects.create(name="Default Benchmark Corpus", description="Auto-created corpus")

    # Architecture Target: Direct LLM vs Cognitive Blueprint
    generation_target = request.POST.get("generation_target", "direct").lower()
    blueprint_id = request.POST.get("blueprint_id")
    max_steps = int(request.POST.get("max_steps", 10))
    multi_turn_mode = request.POST.get("multi_turn_mode", "isolated").lower()

    created_runs = []

    if generation_target == "blueprint":
        bp_obj = None
        if blueprint_id:
            from metacognition.models import CognitiveBlueprint
            bp_obj = CognitiveBlueprint.objects.filter(pk=blueprint_id).first()
        bp_name = bp_obj.name if bp_obj else f"Blueprint #{blueprint_id}"

        rag_strats = rag_strategies if rag_strategies else ["none"]
        total_combinations = len(model_ids) * len(hosting_backends) * len(rag_strats)
        for model_id in model_ids:
            local_mod, mini_mod, canonical_model_id = resolve_experiment_model(model_id)
            for backend in hosting_backends:
                eff_backend = "llamacpp" if (mini_mod is not None and backend == "pytorch" and len(hosting_backends) == 1) else backend
                for rag_strat in rag_strats:
                    m_short = canonical_model_id.split("/")[-1] if "/" in canonical_model_id else canonical_model_id
                    if total_combinations == 1:
                        exp_name = f"{experiment_name} ({bp_name})"
                    elif rag_strat == "none":
                        exp_name = f"{experiment_name} ({bp_name} | {m_short} | {eff_backend.upper()} | Zero RAG)"
                    else:
                        exp_name = f"{experiment_name} ({bp_name} | {m_short} | {eff_backend.upper()} | {rag_strat})"

                    config_snapshot = {
                        "generation_target": "blueprint",
                        "blueprint_id": int(blueprint_id) if blueprint_id else None,
                        "blueprint_name": bp_name,
                        "max_steps": max_steps,
                        "multi_turn_mode": multi_turn_mode,
                        "ai_model_id": canonical_model_id,
                        "hosting_backend": eff_backend,
                        "rag_strategy": rag_strat,
                        "chunk_size": chunk_size,
                        "iterations": iterations,
                    }
                    if mini_mod is not None:
                        config_snapshot["mini_model_id"] = mini_mod.id
                    exp = Experiment.objects.create(
                        investigation=investigation,
                        corpus=corpus,
                        scenario_group=scenario_group,
                        selected_model=local_mod,
                        name=exp_name,
                        iterations=iterations,
                        configuration=config_snapshot,
                    )
                    run = BenchmarkRun.objects.create(
                        experiment=exp,
                        corpus=corpus,
                        configuration_snapshot=config_snapshot,
                    )
                    created_runs.append(run)

        if len(created_runs) == 1:
            stream_url = f"/benchmarking/stream/{created_runs[0].id}/"
            subtitle = f"Target: Blueprint ({bp_name}) | Backend: {created_runs[0].configuration_snapshot.get('hosting_backend', hosting_backends[0]).upper()} | Model: {created_runs[0].configuration_snapshot.get('ai_model_id', model_ids[0])}"
            header = f"Launching Run #{created_runs[0].id}: {created_runs[0].experiment.name}"
        else:
            stream_url = f"/benchmarking/stream/investigation/{investigation.id}/"
            subtitle = f"Blueprint: {bp_name} × {len(model_ids)} Models × {len(hosting_backends)} Backends = {len(created_runs)} Experiments"
            header = f"Launching Investigation #{investigation.id}: {investigation.name}"

    else:
        # Standard Direct LLM Cartesian product
        total_combinations = len(model_ids) * len(hosting_backends) * len(rag_strategies)
        for model_id in model_ids:
            local_mod, mini_mod, canonical_model_id = resolve_experiment_model(model_id)
            for backend in hosting_backends:
                eff_backend = "llamacpp" if (mini_mod is not None and backend == "pytorch" and len(hosting_backends) == 1) else backend
                for rag in rag_strategies:
                    m_short = canonical_model_id.split("/")[-1] if "/" in canonical_model_id else canonical_model_id
                    if total_combinations == 1:
                        exp_name = experiment_name
                    else:
                        exp_name = f"{experiment_name} ({m_short} | {eff_backend.upper()} | {rag})"

                    config_snapshot = {
                        "generation_target": "direct",
                        "ai_model_id": canonical_model_id,
                        "hosting_backend": eff_backend,
                        "rag_strategy": rag,
                        "chunk_size": chunk_size,
                        "iterations": iterations,
                    }
                    if mini_mod is not None:
                        config_snapshot["mini_model_id"] = mini_mod.id
                    exp = Experiment.objects.create(
                        investigation=investigation,
                        corpus=corpus,
                        scenario_group=scenario_group,
                        selected_model=local_mod,
                        name=exp_name,
                        iterations=iterations,
                        configuration=config_snapshot,
                    )
                    run = BenchmarkRun.objects.create(
                        experiment=exp,
                        corpus=corpus,
                        configuration_snapshot=config_snapshot,
                    )
                    created_runs.append(run)

        # If single run, stream that run directly; if matrix, stream investigation matrix
        if len(created_runs) == 1:
            stream_url = f"/benchmarking/stream/{created_runs[0].id}/"
            subtitle = f"Target: {created_runs[0].configuration_snapshot.get('hosting_backend', hosting_backends[0]).upper()} | Model: {created_runs[0].configuration_snapshot.get('ai_model_id', model_ids[0])} | Strategy: {rag_strategies[0]}"
            header = f"Launching Run #{created_runs[0].id}: {created_runs[0].experiment.name}"
        else:
            stream_url = f"/benchmarking/stream/investigation/{investigation.id}/"
            subtitle = f"Matrix: {len(model_ids)} Models × {len(hosting_backends)} Backends × {len(rag_strategies)} Strategies = {len(created_runs)} Experiments"
            header = f"Launching Investigation #{investigation.id}: {investigation.name}"

    initial_frag = f"""
    <div id="run-monitor" data-on-load="@get('{stream_url}')">
        <div style="padding: 2.5rem 1.5rem; text-align: center; color: var(--text-secondary);">
            <div class="badge badge-warning" style="margin-bottom: 0.6rem;">Connecting Matrix Telemetry Stream...</div>
            <div style="font-weight: 700; color: var(--text-primary); font-size: 1.05rem;">{header}</div>
            <div style="font-size: 0.82rem; color: var(--text-muted); margin-top: 0.35rem;">
                {subtitle}
            </div>
        </div>
    </div>
    """
    sse_response = DatastarSSE.patch_elements(initial_frag, selector="#run-monitor", mode="morph")
    return HttpResponse(sse_response, content_type="text/event-stream")


def _execute_single_scenario(run, scenario, ai_service, conversation_ref=None):
    """
    Executes a single scenario for a given BenchmarkRun.
    Dispatches generation based on run.configuration_snapshot:
      - 'blueprint': Executes run_blueprint() with step budgets and conversation continuity.
      - 'direct': Queries model with RAG context via generate_response2.
    """
    config = run.configuration_snapshot or run.experiment.configuration or {}
    generation_target = config.get("generation_target", "direct").lower()
    start_t = time.perf_counter()

    raw_retrieved_text = ""
    ret_meta = []
    traj_metrics = {}
    candidate_response = ""

    if generation_target == "blueprint":
        blueprint_id = config.get("blueprint_id")
        max_steps = int(config.get("max_steps", 10))
        multi_turn_mode = config.get("multi_turn_mode", "isolated").lower()
        conv_id = str(conversation_ref.id) if (multi_turn_mode == "chained" and conversation_ref) else None

        if not blueprint_id:
            candidate_response = "Error: 'blueprint_id' missing in experiment configuration."
            traj_metrics["error"] = "blueprint_id_missing"
        else:
            if not connection.in_atomic_block:
                close_old_connections()
            from metacognition.tasks import run_blueprint
            try:
                result = run_blueprint(
                    blueprint_id=int(blueprint_id),
                    user_prompt=scenario.question,
                    conversation_id=conv_id,
                    max_steps=max_steps,
                )
                if "error" in result:
                    candidate_response = f"Blueprint Error: {result['error']}"
                    traj_metrics["error"] = result["error"]
                else:
                    candidate_response = result.get("final_response", "")

                monologue = result.get("internal_monologue", [])
                traj_metrics["internal_monologue"] = monologue
                traj_metrics["step_count"] = len(monologue)
                traj_metrics["route_to"] = result.get("route_to")
                traj_metrics["pending_approval"] = bool(result.get("pending_approval"))
                traj_metrics["state_tree_present"] = bool(result.get("state_tree"))
                if result.get("route_to") == "USER_INPUT_REQUIRED":
                    traj_metrics["status_flag"] = "halted_waiting_for_user"

            except Exception as e:
                logger.error(f"Error running blueprint {blueprint_id} for scenario {scenario.id}: {e}")
                candidate_response = f"Blueprint Execution Exception: {e}"
                traj_metrics["error"] = str(e)
            finally:
                if not connection.in_atomic_block:
                    close_old_connections()

    else:
        strat = config.get("rag_strategy", "none")
        raw_retrieved_text, ret_meta = retrieve_benchmark_context(
            query=scenario.question,
            strategy=strat,
            rag_service=getattr(service_registry, "rag_service", None),
            grips_service=getattr(service_registry, "grips_service", None),
        )

        candidate_prompt = scenario.question
        if raw_retrieved_text:
            candidate_prompt = (
                f"Ground your answer in the following reference context:\n\n{raw_retrieved_text}\n\n"
                f"Question: {scenario.question}"
            )

        generation_error = None
        candidate_response = ""
        if not connection.in_atomic_block:
            close_old_connections()
        try:
            if ai_service and hasattr(ai_service, "generate_response2"):
                try:
                    raw_resps = ai_service.generate_response2(
                        messages=[{"role": "user", "content": candidate_prompt}],
                        max_new_tokens=300,
                        num_return_sequences=1,
                    )
                    if raw_resps:
                        resp_str = raw_resps[0] if isinstance(raw_resps, list) else raw_resps
                        candidate_response = ai_service.clean_response(resp_str) if hasattr(ai_service, "clean_response") else resp_str
                except Exception as err:
                    logger.warning(f"Error querying AI service in run {run.id}: {err}")
                    generation_error = str(err)
            elif ai_service and hasattr(ai_service, "generate"):
                try:
                    resp = ai_service.generate([{"role": "user", "content": candidate_prompt}])
                    if resp:
                        candidate_response = resp
                except Exception as err:
                    logger.warning(f"Error querying AI service in run {run.id}: {err}")
                    generation_error = str(err)
            else:
                generation_error = "No active AI service configured in SystemConfiguration"
        finally:
            if not connection.in_atomic_block:
                close_old_connections()

        if not candidate_response:
            candidate_response = f"[Defect: Generation failed - {generation_error or 'Empty response'}]"
            traj_metrics["defect"] = "generation_failed"
            traj_metrics["defect_reason"] = generation_error or "empty_response"

    elapsed = time.perf_counter() - start_t
    hits: list[str] = []
    is_error_response = bool(
        "defect" in traj_metrics
        or "error" in traj_metrics
        or not candidate_response
        or candidate_response.startswith(("GenerationFailed:", "Blueprint Error:", "Blueprint Execution Exception:", "[Defect:"))
    )

    if is_error_response:
        rag_score = 0.0
        sem_score = -1.0 if "GenerationFailed:" in candidate_response else 0.0
        faith_score = None
        rel_score = None
    else:
        # 1. Grounding Keyword Recall
        check_text = raw_retrieved_text if raw_retrieved_text else candidate_response
        hits = [k for k in (scenario.expected_keywords or []) if k.lower() in check_text.lower()]
        rag_score = len(hits) / len(scenario.expected_keywords) if scenario.expected_keywords else 1.0

        # 2. Authentic Embedding Cosine Similarity against Ideal Answer
        sem_score = 0.0
        rag_svc = getattr(service_registry, "rag_service", None)
        embeddings = getattr(rag_svc, "embeddings", None) if rag_svc is not None else None
        if scenario.ideal_response and embeddings is not None:
            try:
                raw_sim = _calculate_semantic_similarity(embeddings, candidate_response, scenario.ideal_response)
                sem_score = max(0.0, min(1.0, float(raw_sim)))
            except Exception as emb_err:
                logger.warning("Semantic similarity calculation failed in run %s: %s", run.id, emb_err)
                sem_score = 0.0

        # 3. Authentic LLM-as-a-Judge Faithfulness & Relevance
        faith_score = None
        rel_score = None
        if ai_service is not None and hasattr(ai_service, "generate_outline"):
            eff_strat = config.get("rag_strategy", "none") if raw_retrieved_text else "none"
            try:
                f_val, f_succ, r_val, r_succ = _evaluate_llm_metrics(
                    ai_service=ai_service,
                    rag_strategy=eff_strat,
                    rag_text_block=raw_retrieved_text,
                    question=scenario.question,
                    cleaned_response=candidate_response,
                    num_sequences=2,
                )
                if f_val >= 0.0:
                    faith_score = float(f_val)
                if r_val >= 0.0:
                    rel_score = float(r_val)
                eval_rates = [r_succ] + ([f_succ] if eff_strat != "none" else [])
                traj_metrics["eval_success_rate"] = sum(eval_rates) / len(eval_rates)
            except Exception as judge_err:
                logger.warning("LLM-as-a-judge evaluation skipped in run %s: %s", run.id, judge_err)

    extra_metrics = {
        "latency": elapsed,
        "keyword_hits": hits,
        "retrieval_meta": ret_meta,
        **traj_metrics,
    }

    res = BenchmarkResult.objects.create(
        run=run,
        scenario=scenario,
        prompt_text=scenario.question,
        raw_retrieved_text=raw_retrieved_text,
        generated_response=candidate_response,
        duration_seconds=elapsed,
        rag_recall_score=rag_score,
        semantic_score=sem_score,
        faithfulness_score=faith_score,
        relevance_score=rel_score,
        extra_metrics=extra_metrics,
    )
    return res


def _compute_run_aggregates(results: list[BenchmarkResult]) -> tuple[float, float, float | None, float | None, float | None]:
    """Computes (avg_rag, avg_sem, avg_faith, avg_rel, avg_eval_success) across a run's results."""
    if not results:
        return 0.0, 0.0, None, None, None

    rag_vals = [r.rag_recall_score for r in results if r.rag_recall_score is not None]
    sem_vals = [r.semantic_score for r in results if r.semantic_score is not None and r.semantic_score >= 0.0]
    faith_vals = [r.faithfulness_score for r in results if r.faithfulness_score is not None and r.faithfulness_score >= 0.0]
    rel_vals = [r.relevance_score for r in results if r.relevance_score is not None and r.relevance_score >= 0.0]
    eval_rates = [
        float(r.extra_metrics["eval_success_rate"])
        for r in results
        if isinstance(r.extra_metrics, dict) and r.extra_metrics.get("eval_success_rate") is not None
    ]

    avg_rag = sum(rag_vals) / len(rag_vals) if rag_vals else 0.0
    avg_sem = (
        sum(sem_vals) / len(sem_vals)
        if sem_vals
        else (min(r.semantic_score for r in results if r.semantic_score is not None) if results else 0.0)
    )
    avg_faith = sum(faith_vals) / len(faith_vals) if faith_vals else None
    avg_rel = sum(rel_vals) / len(rel_vals) if rel_vals else None
    avg_eval_succ = sum(eval_rates) / len(eval_rates) if eval_rates else None
    return avg_rag, avg_sem, avg_faith, avg_rel, avg_eval_succ


def _persist_run_aggregates(run: BenchmarkRun, results: list[BenchmarkResult]):
    avg_rag, avg_sem, avg_faith, avg_rel, avg_eval_succ = _compute_run_aggregates(results)
    run.average_rag_score = avg_rag
    run.average_semantic_score = avg_sem
    run.average_faithfulness = avg_faith
    run.average_relevance = avg_rel
    if avg_eval_succ is not None:
        run.eval_success_rate = avg_eval_succ
    run.save()
    return avg_rag, avg_sem, avg_faith, avg_rel


def stream_benchmark_run(request, run_id: int):
    """
    Server-Sent Events (SSE) generator view for Datastar.
    Yields live turn-by-turn execution updates, TTFT/latency metrics, and running averages
    directly into the #run-monitor DOM container.
    """
    run = get_object_or_404(BenchmarkRun, pk=run_id)
    experiment = run.experiment

    def event_stream() -> Generator[str, None, None]:
        try:
            scenarios = []
            if experiment.scenario_group:
                scenarios = list(experiment.scenario_group.scenarios.all())
            elif run.corpus and hasattr(run.corpus, "benchmarkscenario_set"):
                scenarios = list(run.corpus.benchmarkscenario_set.all())

            # If already completed or has results, stream the current state and exit
            existing_results = list(BenchmarkResult.objects.filter(run=run).select_related("scenario"))
            if existing_results and len(existing_results) >= len(scenarios):
                context = {
                    "run": run,
                    "status": "COMPLETED",
                    "current_step": len(existing_results),
                    "total_steps": len(existing_results),
                    "percent": 100,
                    "results": existing_results,
                    "avg_rag": run.average_rag_score,
                    "avg_sem": run.average_semantic_score,
                    "avg_faith": run.average_faithfulness,
                    "avg_rel": run.average_relevance,
                }
                html = render(request, "benchmarking/partials/run_progress.html", context).content.decode("utf-8")
                yield DatastarSSE.merge_fragments(html, selector="#run-monitor", merge_mode="morph")
                return

            total_scenarios = len(scenarios)
            if total_scenarios == 0:
                frag = f"""
                <div id="run-monitor" class="panel-body">
                    <span class="badge badge-error">Aborted</span>
                    <p style="margin-top: 0.5rem; color: var(--text-muted); font-size: 0.85rem;">
                        No scenarios found in experiment scenario group '{experiment.scenario_group}'.
                    </p>
                </div>
                """
                yield DatastarSSE.merge_fragments(frag, selector="#run-monitor", merge_mode="morph")
                return

            config = run.configuration_snapshot or experiment.configuration or {}
            switch_experiment_runtime(experiment, config_override=config)
            ai_service = getattr(service_registry, "ai_service", None)
            created_results = list(existing_results)

            multi_turn_mode = config.get("multi_turn_mode", "isolated").lower()
            conversation_ref = None
            if config.get("generation_target") == "blueprint" and multi_turn_mode == "chained":
                from llm_api.models import Conversation
                from django.contrib.auth import get_user_model
                User = get_user_model()
                bench_user = User.objects.filter(username="NightManager").first() or User.objects.first()
                if bench_user:
                    conversation_ref = Conversation.objects.create(
                        user=bench_user,
                        title=f"Benchmark Run #{run.id}: {experiment.name[:45]}"
                    )

            # Execute scenario loop
            for index, scenario in enumerate(scenarios, start=1):
                # Check if this scenario was already processed
                already_done = any(r.scenario_id == scenario.id for r in created_results)
                if not already_done:
                    res = _execute_single_scenario(run, scenario, ai_service, conversation_ref=conversation_ref)
                    created_results.append(res)

                avg_rag, avg_sem, avg_faith, avg_rel, _ = _compute_run_aggregates(created_results)
                percent = int((index / total_scenarios) * 100)

                is_final = index == total_scenarios
                if is_final:
                    _persist_run_aggregates(run, created_results)
                context = {
                    "run": run,
                    "status": "COMPLETED" if is_final else "RUNNING",
                    "current_step": index,
                    "total_steps": total_scenarios,
                    "percent": percent,
                    "results": list(reversed(created_results)),
                    "avg_rag": avg_rag,
                    "avg_sem": avg_sem,
                    "avg_faith": avg_faith,
                    "avg_rel": avg_rel,
                }
                html = render(request, "benchmarking/partials/run_progress.html", context).content.decode("utf-8")
                yield DatastarSSE.merge_fragments(html, selector="#run-monitor", merge_mode="morph")
        except GeneratorExit:
            logger.info(f"Client disconnected from benchmark stream for Run {run_id}; halting.")
            return

    return DatastarSSE.streaming_response(request, event_stream)


@require_GET
def stream_investigation_matrix(request, investigation_id: int):
    """
    Streams progress across all experiments in a combinatorial matrix investigation.
    Iterates sequentially through each Experiment and its scenarios, rendering
    a live comparative scorecard into #run-monitor via Datastar SSE.
    """
    investigation = get_object_or_404(Investigation, pk=investigation_id)

    def event_stream() -> Generator[str, None, None]:
        try:
            experiments = list(investigation.experiments.all().order_by("id"))
            runs = []
            for exp in experiments:
                run = BenchmarkRun.objects.filter(experiment=exp).order_by("-timestamp").first()
                if not run and exp.corpus:
                    run = BenchmarkRun.objects.create(
                        experiment=exp,
                        corpus=exp.corpus,
                        configuration_snapshot=exp.configuration,
                    )
                if run:
                    runs.append((exp, run))

            total_experiments = len(runs)
            if total_experiments == 0:
                frag = f"""
                <div id="run-monitor" class="panel-body">
                    <span class="badge badge-error">Aborted</span>
                    <p style="margin-top: 0.5rem; color: var(--text-muted); font-size: 0.85rem;">
                        No experiments found in Investigation #{investigation.id} '{investigation.name}'.
                    </p>
                </div>
                """
                yield DatastarSSE.merge_fragments(frag, selector="#run-monitor", merge_mode="morph")
                return

            scorecard_rows = []
            for exp, run in runs:
                m_name = exp.selected_model.name if exp.selected_model else exp.configuration.get("target_model", "Default")
                m_short = m_name.split("/")[-1] if "/" in m_name else m_name
                backend = exp.configuration.get("hosting_backend", "pytorch")
                target = exp.configuration.get("generation_target", "direct")
                if target == "blueprint":
                    bp_label = exp.configuration.get('blueprint_name', 'Blueprint')[:14]
                    rag_strat = exp.configuration.get('rag_strategy', 'none')
                    rag = f"BP: {bp_label} [{rag_strat}]"
                else:
                    rag = exp.configuration.get("rag_strategy", "none").upper()
                scorecard_rows.append({
                    "run_id": run.id,
                    "model_short": m_short,
                    "backend": backend,
                    "rag": rag,
                    "avg_sem": run.average_semantic_score,
                    "avg_faith": run.average_faithfulness,
                    "avg_rel": run.average_relevance,
                    "avg_rag": run.average_rag_score,
                    "status": "COMPLETED" if run.average_rag_score is not None else "QUEUED",
                    "is_active": False,
                })

            event_logs = [
                {
                    "time": timezone.now().strftime("%H:%M:%S"),
                    "message": f"Initialized investigation matrix: {total_experiments} experiments.",
                }
            ]

            ai_service = getattr(service_registry, "ai_service", None)

            for exp_idx, (exp, run) in enumerate(runs, start=1):
                scorecard_rows[exp_idx - 1]["is_active"] = True
                scorecard_rows[exp_idx - 1]["status"] = "RUNNING"
                event_logs.insert(0, {
                    "time": timezone.now().strftime("%H:%M:%S"),
                    "message": f"Starting Experiment {exp_idx}/{total_experiments}: {exp.name}",
                })

                scenarios = []
                if exp.scenario_group:
                    scenarios = list(exp.scenario_group.scenarios.all())
                elif run.corpus and hasattr(run.corpus, "benchmarkscenario_set"):
                    scenarios = list(run.corpus.benchmarkscenario_set.all())

                total_scenarios = len(scenarios)
                created_results = list(BenchmarkResult.objects.filter(run=run).select_related("scenario"))

                if total_scenarios == 0:
                    scorecard_rows[exp_idx - 1]["status"] = "COMPLETED"
                    scorecard_rows[exp_idx - 1]["is_active"] = False
                    event_logs.insert(0, {
                        "time": timezone.now().strftime("%H:%M:%S"),
                        "message": f"Experiment {exp_idx}: No scenarios found, skipping.",
                    })
                    continue

                config = run.configuration_snapshot or exp.configuration or {}
                switch_experiment_runtime(
                    exp,
                    log_callback=lambda m: event_logs.insert(0, {"time": timezone.now().strftime("%H:%M:%S"), "message": m}),
                    config_override=config,
                )
                ai_service = getattr(service_registry, "ai_service", None)
                multi_turn_mode = config.get("multi_turn_mode", "isolated").lower()
                conversation_ref = None
                if config.get("generation_target") == "blueprint" and multi_turn_mode == "chained":
                    from llm_api.models import Conversation
                    from django.contrib.auth import get_user_model
                    User = get_user_model()
                    bench_user = User.objects.filter(username="NightManager").first() or User.objects.first()
                    if bench_user:
                        conversation_ref = Conversation.objects.create(
                            user=bench_user,
                            title=f"Benchmark Run #{run.id}: {exp.name[:45]}"
                        )

                avg_rag = avg_sem = 0.0
                avg_faith = avg_rel = None

                for s_idx, scenario in enumerate(scenarios, start=1):
                    already_done = any(r.scenario_id == scenario.id for r in created_results)
                    if not already_done:
                        res = _execute_single_scenario(run, scenario, ai_service, conversation_ref=conversation_ref)
                        created_results.append(res)

                    if created_results:
                        avg_rag, avg_sem, avg_faith, avg_rel, _ = _compute_run_aggregates(created_results)

                    scorecard_rows[exp_idx - 1]["avg_rag"] = avg_rag
                    scorecard_rows[exp_idx - 1]["avg_sem"] = avg_sem
                    scorecard_rows[exp_idx - 1]["avg_faith"] = avg_faith
                    scorecard_rows[exp_idx - 1]["avg_rel"] = avg_rel

                    scenario_pct = int((s_idx / total_scenarios) * 100) if total_scenarios else 100
                    matrix_pct = int((((exp_idx - 1) + (s_idx / total_scenarios)) / total_experiments) * 100)

                    context = {
                        "investigation": investigation,
                        "is_complete": False,
                        "current_exp_idx": exp_idx,
                        "total_experiments": total_experiments,
                        "matrix_percent": matrix_pct,
                        "current_experiment": exp,
                        "scenario_step": s_idx,
                        "total_scenarios": total_scenarios,
                        "scenario_percent": scenario_pct,
                        "scorecard_rows": scorecard_rows,
                        "event_logs": event_logs[:6],
                    }
                    html = render(request, "benchmarking/partials/matrix_progress.html", context).content.decode("utf-8")
                    yield DatastarSSE.merge_fragments(html, selector="#run-monitor", merge_mode="morph")

                avg_rag, avg_sem, avg_faith, avg_rel = _persist_run_aggregates(run, created_results)

                scorecard_rows[exp_idx - 1]["status"] = "COMPLETED"
                scorecard_rows[exp_idx - 1]["is_active"] = False
                event_logs.insert(0, {
                    "time": timezone.now().strftime("%H:%M:%S"),
                    "message": f"Completed Exp {exp_idx}: Sem={avg_sem:.2f}, RAG={avg_rag:.2f}",
                })

            final_context = {
                "investigation": investigation,
                "is_complete": True,
                "current_exp_idx": total_experiments,
                "total_experiments": total_experiments,
                "matrix_percent": 100,
                "current_experiment": None,
                "scenario_step": 0,
                "total_scenarios": 0,
                "scenario_percent": 100,
                "scorecard_rows": scorecard_rows,
                "event_logs": event_logs[:6],
            }
            final_html = render(request, "benchmarking/partials/matrix_progress.html", final_context).content.decode("utf-8")
            yield DatastarSSE.merge_fragments(final_html, selector="#run-monitor", merge_mode="morph")
        except GeneratorExit:
            logger.info(f"Client disconnected from matrix stream for Investigation {investigation_id}; halting.")
            return

    return DatastarSSE.streaming_response(request, event_stream)


@require_GET
def scenario_detail_api(request, scenario_id: int):
    """Returns scenario details fragment for the inspector drawer."""
    scenario = get_object_or_404(BenchmarkScenario, pk=scenario_id)
    html = render(request, "benchmarking/partials/scenario_detail.html", {"scenario": scenario}).content.decode("utf-8")
    sse = DatastarSSE.patch_elements(html, selector="#inspector-content", mode="morph")
    response = HttpResponse(sse, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@require_GET
def close_inspector_api(request):
    """Resets the inspector drawer to its empty/collapsed placeholder state."""
    html = render(request, "benchmarking/partials/inspector_placeholder.html").content.decode("utf-8")
    sse = DatastarSSE.patch_elements(html, selector="#inspector-content", mode="morph")
    response = HttpResponse(sse, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@require_GET
def inspect_result_diff(request, result_id: int):
    """
    Renders the side-by-side Candidate vs. A-Standard Diff viewer with keyword coverage
    and one-click A-standard promotion into #inspector-content.
    """
    result = get_object_or_404(
        BenchmarkResult.objects.select_related("scenario", "run", "run__experiment"),
        pk=result_id,
    )
    expected_kws = result.scenario.expected_keywords or []
    candidate_text = result.response.lower() if result.response else ""

    keyword_hits = [(kw, kw.lower() in candidate_text) for kw in expected_kws]

    is_gold = False
    if result.scenario.ideal_response and result.response:
        is_gold = result.scenario.ideal_response.strip() == result.response.strip()

    context = {
        "result": result,
        "keyword_hits": keyword_hits,
        "is_gold": is_gold,
    }
    html = render(request, "benchmarking/partials/candidate_diff.html", context).content.decode("utf-8")
    sse = DatastarSSE.patch_elements(html, selector="#inspector-content", mode="morph")
    response = HttpResponse(sse, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@require_POST
def promote_to_gold_api(request, result_id: int):
    """
    One-Click A-Standard Promotion: Promotes a model candidate completion
    to become the scenario's official ideal_response.
    """
    result = get_object_or_404(BenchmarkResult.objects.select_related("scenario"), pk=result_id)
    scenario = result.scenario
    scenario.ideal_answer = result.response
    scenario.save(update_fields=["ideal_answer"])

    # Return Datastar fragment updating the status badge & active A-standard indicator
    badge_html = f"""
    <div id="promote-status-{result.id}">
        <span class="badge badge-success">&#10003; Set as Standard Answer!</span>
    </div>
    """
    sse_parts = [
        DatastarSSE.patch_elements(badge_html, selector=f"#promote-status-{result.id}", mode="morph"),
    ]

    status_badge_html = f"""
    <div id="scenario-status-{scenario.id}" style="display: flex; align-items: center; gap: 0.5rem;">
        <span class="badge badge-success">&#10003; Standard Answer Active</span>
        <button type="submit" class="btn btn-secondary btn-sm" style="font-size: 0.75rem; padding: 2px 8px;">💾 Save Edits</button>
    </div>
    """
    sse_parts.append(DatastarSSE.patch_elements(status_badge_html, selector=f"#scenario-status-{scenario.id}", mode="morph"))

    response = HttpResponse("".join(sse_parts), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@require_GET
def switch_scenario_group_api(request, group_id: int):
    """
    Switches active ScenarioGroup in the Studio Inspection column,
    morphing #scenario-catalog-container with the new suite's scenarios.
    """
    group = get_object_or_404(ScenarioGroup.objects.prefetch_related("scenarios"), pk=group_id)
    scenario_groups = ScenarioGroup.objects.prefetch_related("scenarios").all()
    scenarios = group.scenarios.all()

    context = {
        "scenario_groups": scenario_groups,
        "active_group": group,
        "scenarios": scenarios,
    }
    html = render(request, "benchmarking/partials/hub_scenario_catalog.html", context).content.decode("utf-8")
    sse_parts = [
        DatastarSSE.patch_elements(html, selector="#scenario-catalog-container", mode="morph"),
        DatastarSSE.patch_elements(
            f'<span class="badge badge-info" id="scenario-count-badge">{scenarios.count()} Scenarios</span>',
            selector="#scenario-count-badge",
            mode="morph",
        ),
    ]
    response = HttpResponse("".join(sse_parts), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


def _render_suite_review_modal(request, group_id: int):
    group = get_object_or_404(ScenarioGroup.objects.prefetch_related("scenarios"), pk=group_id)
    scenarios = list(group.scenarios.all())

    scenarios_with_candidates = []
    for sc in scenarios:
        all_candidates = list(
            BenchmarkResult.objects.filter(scenario=sc)
            .select_related("run", "run__experiment", "run__experiment__selected_model")
            .order_by("-run__timestamp", "-semantic_score")
        )
        ideal_norm = (sc.ideal_answer or "").strip()
        seen_responses = set()
        deduped_candidates = []

        for cand in all_candidates:
            resp_clean = (cand.generated_response or "").strip()
            # Ignore empty or failed generation defects
            if not resp_clean or resp_clean.startswith("[Defect:"):
                continue
            # Deduplicate identical answers or verbatim matches of the current yardstick
            if resp_clean == ideal_norm or resp_clean in seen_responses:
                continue
            seen_responses.add(resp_clean)

            cfg = cand.run.configuration_snapshot or (cand.run.experiment.configuration if cand.run.experiment else {})
            m_display = cfg.get("ai_model_id") or (cand.run.experiment.selected_model.hf_model_id if (cand.run.experiment and cand.run.experiment.selected_model) else "Standard LLM")
            if "/" in m_display:
                m_display = m_display.split("/")[-1]
            cand.model_display = m_display
            cand.backend_display = cfg.get("hosting_backend", "pytorch").upper()
            cand.rag_display = cfg.get("rag_strategy", "none").upper()

            deduped_candidates.append(cand)
            if len(deduped_candidates) >= 3:
                break

        keywords_str = ", ".join(sc.expected_keywords) if isinstance(sc.expected_keywords, list) else str(sc.expected_keywords or "")
        scenarios_with_candidates.append({
            "scenario": sc,
            "candidates": deduped_candidates,
            "keywords_str": keywords_str,
        })

    context = {
        "group": group,
        "scenarios_with_candidates": scenarios_with_candidates,
    }
    html = render(request, "benchmarking/partials/suite_editor_modal.html", context).content.decode("utf-8")
    sse = DatastarSSE.patch_elements(html, selector="#suite-editor-container", mode="morph")
    response = HttpResponse(sse, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@require_GET
def suite_review_modal_api(request, group_id: int):
    """
    Opens the Suite Review & A-Standard Editor modal for a ScenarioGroup.
    Gathers each scenario and queries its top-performing model candidate completions.
    """
    return _render_suite_review_modal(request, group_id)


@require_POST
def update_scenario_api(request, scenario_id: int):
    """
    In-place update of a BenchmarkScenario's Question, Ideal A-Standard Answer,
    and Expected Grounding Keywords.
    """
    scenario = get_object_or_404(BenchmarkScenario, pk=scenario_id)

    new_q = request.POST.get("question", "").strip()
    if new_q:
        scenario.question = new_q

    new_gold = request.POST.get("ideal_answer", "").strip()
    scenario.ideal_answer = new_gold

    raw_kws = request.POST.get("expected_keywords", "")
    if raw_kws:
        scenario.expected_keywords = [k.strip() for k in raw_kws.split(",") if k.strip()]
    else:
        scenario.expected_keywords = []

    scenario.save(update_fields=["question", "ideal_answer", "expected_keywords"])

    badge_html = f"""
    <div id="scenario-status-{scenario.id}" style="display: flex; align-items: center; gap: 0.5rem;">
        <span class="badge badge-success">&#10003; Saved!</span>
        <button type="submit" class="btn btn-secondary btn-sm" style="font-size: 0.75rem; padding: 2px 8px;">💾 Save Edits</button>
    </div>
    """
    sse = DatastarSSE.patch_elements(badge_html, selector=f"#scenario-status-{scenario.id}", mode="morph")
    response = HttpResponse(sse, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@require_POST
def add_scenario_to_group_api(request, group_id: int):
    """
    Creates a new BenchmarkScenario and associates it with the specified ScenarioGroup.
    Refreshes the suite editor modal.
    """
    group = get_object_or_404(ScenarioGroup, pk=group_id)

    question = request.POST.get("question", "").strip()
    ideal_answer = request.POST.get("ideal_answer", "").strip()
    raw_kws = request.POST.get("expected_keywords", "")
    expected_keywords = [k.strip() for k in raw_kws.split(",") if k.strip()] if raw_kws else []

    if not question:
        return HttpResponseBadRequest("Question is required.")

    scenario = BenchmarkScenario.objects.create(
        question=question,
        ideal_answer=ideal_answer,
        expected_keywords=expected_keywords,
    )
    group.scenarios.add(scenario)
    group.save()

    return _render_suite_review_modal(request, group_id=group.id)


@require_POST
def curate_dataset_api(request):
    """
    Executes dataset curation and auto-validation split from the Studio drawer.
    Returns metrics and registered validation ScenarioGroup.
    """
    dataset_name = request.POST.get("dataset_name", f"FineTuning Dataset {timezone.now().strftime('%Y%m%d_%H%M')}")
    scenario_group_ids = request.POST.getlist("scenario_group_ids")
    split_ratio = float(request.POST.get("split_ratio", 0.85))
    min_feedback = int(request.POST.get("min_feedback", 1))
    include_chat_logs = request.POST.get("include_chat_logs") in ["true", "True", "on", "1"]

    datasets_dir = request.POST.get("datasets_dir") or None

    config = HarvestConfig(
        scenario_group_ids=[int(gid) for gid in scenario_group_ids if gid.isdigit()],
        include_chat_logs=include_chat_logs,
        min_feedback_rating=min_feedback,
        train_split_ratio=split_ratio,
        datasets_dir=datasets_dir,
    )

    dataset = curate_and_export_dataset(name=dataset_name, config=config)

    html = render(request, "benchmarking/partials/curation_results.html", {"dataset": dataset}).content.decode("utf-8")
    sse = DatastarSSE.merge_fragments(html, selector="#curation-result-container", merge_mode="morph")
    return HttpResponse(sse, content_type="text/event-stream")


@require_GET
def export_run_csv(request, run_id: int):
    """Exports all results for a BenchmarkRun as a downloadable CSV."""
    run = get_object_or_404(BenchmarkRun, pk=run_id)
    results = BenchmarkResult.objects.filter(run=run).select_related("scenario")

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="benchmark_run_{run.id}_results.csv"'

    writer = csv.writer(response)
    writer.writerow([
        "Result ID",
        "Scenario ID",
        "Question",
        "RAG Recall",
        "Semantic Similarity",
        "Faithfulness",
        "Relevance",
        "Candidate Response",
        "Ideal Response",
    ])

    for r in results:
        writer.writerow([
            r.id,
            r.scenario_id,
            r.scenario.question,
            r.rag_score,
            r.semantic_score,
            r.faithfulness,
            r.relevance,
            r.response,
            r.scenario.ideal_response or "",
        ])

    return response


@staff_member_required
def investigation_dashboard(request, pk):
    """Legacy investigation comparison dashboard, preserved for backwards compatibility."""
    investigation = get_object_or_404(Investigation, pk=pk)
    experiments = investigation.experiments.all()

    if request.GET.get("download") == "csv":
        df = investigation.to_dataframe()
        response = HttpResponse(df.to_csv(), content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="investigation_{investigation.pk}_results.csv"'
        return response

    runs = []
    for exp in experiments:
        latest_run = BenchmarkRun.objects.filter(experiment=exp).order_by("-timestamp").first()
        if latest_run:
            runs.append(latest_run)

    all_keys = set()
    for run in runs:
        if run.configuration_snapshot:
            all_keys.update(run.configuration_snapshot.keys())

    differing_keys = set()
    if len(runs) > 1:
        for key in all_keys:
            values = [str(run.configuration_snapshot.get(key)) if run.configuration_snapshot else "None" for run in runs]
            if len(set(values)) > 1:
                differing_keys.add(key)
    else:
        differing_keys = all_keys

    for run in runs:
        if run.configuration_snapshot:
            run.filtered_config = {k: v for k, v in run.configuration_snapshot.items() if k in differing_keys}
        else:
            run.filtered_config = {}

    scenarios = set()
    run_results_map = {}

    for run in runs:
        results = BenchmarkResult.objects.filter(run=run).select_related("scenario")
        run_results_map[run.id] = {}
        for res in results:
            scenarios.add(res.scenario)
            run_results_map[run.id][res.scenario.id] = res

    sorted_scenarios = sorted(list(scenarios), key=lambda s: s.question)
    table_rows = []
    for scen in sorted_scenarios:
        row = {"scenario": scen, "cells": []}
        for run in runs:
            row["cells"].append(run_results_map[run.id].get(scen.id))
        table_rows.append(row)

    df = investigation.to_dataframe()
    df_describe_html = ""
    if not df.empty:
        numeric_df = df.select_dtypes(include="number")
        if not numeric_df.empty:
            df_describe_html = numeric_df.describe().to_html(classes="table", border=0)

    context = {
        "investigation": investigation,
        "runs": runs,
        "table_rows": table_rows,
        "df_describe_html": df_describe_html,
    }
    return render(request, "benchmarking/dashboard.html", context)


@require_POST
def train_adapter_api(request):
    """
    Executes hardware-adapted QLoRA fine-tuning and automatically registers the trained adapter.
    Renders training metrics and triggers closed-loop A/B verification via Datastar SSE.
    """
    dataset_id = request.POST.get("dataset_id")
    dataset = get_object_or_404(FineTuningDataset, pk=dataset_id)
    base_model_id = request.POST.get("base_model_id", "google/gemma-4-E2B-it")
    output_name = request.POST.get("output_name") or f"adapter_{dataset.name}_{int(time.time())}"

    # Auto-detect host hardware and recommended config
    hardware = detect_hardware_profile()
    config = recommend_training_config(hardware)

    # Allow user override from form
    if request.POST.get("lora_r"):
        try:
            config.lora_r = int(request.POST.get("lora_r"))
        except (ValueError, TypeError):
            pass
    if request.POST.get("lora_alpha"):
        try:
            config.lora_alpha = int(request.POST.get("lora_alpha"))
        except (ValueError, TypeError):
            pass
    if request.POST.get("epochs"):
        try:
            config.num_train_epochs = int(request.POST.get("epochs"))
        except (ValueError, TypeError):
            pass
    if request.POST.get("learning_rate"):
        try:
            config.learning_rate = float(request.POST.get("learning_rate"))
        except (ValueError, TypeError):
            pass

    dry_run = request.POST.get("dry_run") in ["true", "True", "on", "1", True]

    training_result = train_lora_adapter(
        dataset=dataset,
        base_model_id=base_model_id,
        output_adapter_name=output_name,
        config=config,
        dry_run=dry_run,
    )

    if request.headers.get("Accept") == "application/json" and "text/event-stream" not in request.headers.get("Accept", ""):
        return JsonResponse(training_result.to_dict())

    html = render(
        request,
        "benchmarking/partials/training_results.html",
        {"result": training_result},
    ).content.decode("utf-8")
    sse = DatastarSSE.merge_fragments(html, selector="#training-status-container", merge_mode="morph")
    return HttpResponse(sse, content_type="text/event-stream")


@require_POST
def ab_evaluation_api(request, adapter_id: int):
    """
    Executes automated post-training A/B certification comparing base model vs base+adapter
    on the held-out validation ScenarioGroup.
    Yields comparative delta metrics, verdict badge, and side-by-side table via Datastar SSE.
    """
    adapter = get_object_or_404(LoRAAdapter, pk=adapter_id)
    eval_res = run_closed_loop_ab_evaluation(adapter=adapter)

    if request.headers.get("Accept") == "application/json" and "text/event-stream" not in request.headers.get("Accept", ""):
        return JsonResponse({
            "verdict": eval_res.verdict,
            "delta_semantic_pct": eval_res.delta_semantic_pct,
            "delta_relevance_pct": eval_res.delta_relevance_pct,
            "delta_faithfulness_pct": eval_res.delta_faithfulness_pct,
            "delta_rag_pct": eval_res.delta_rag_pct,
            "investigation_id": eval_res.investigation.id,
            "base_run_id": eval_res.base_run.id,
            "adapter_run_id": eval_res.adapter_run.id,
        })

    html = render(
        request,
        "benchmarking/partials/ab_eval_results.html",
        {"eval_res": eval_res},
    ).content.decode("utf-8")
    sse = DatastarSSE.merge_fragments(
        html,
        selector=f"#ab-eval-container-{adapter_id}",
        merge_mode="morph",
    )
    return HttpResponse(sse, content_type="text/event-stream")


@require_GET
def hardware_profile_api(request):
    """
    Returns detected host compute hardware specs and auto-tuned hyperparameter recommendations.
    Dynamically adapts to any consumer, workstation, or datacenter accelerator.
    """
    hw = detect_hardware_profile()
    rec = recommend_training_config(hw)
    return JsonResponse({
        "hardware": {
            "device_name": hw.device_name,
            "total_vram_gb": hw.total_vram_gb,
            "tier": hw.tier,
            "cuda_available": hw.cuda_available,
            "bf16_supported": hw.bf16_supported,
            "flash_attn_supported": hw.flash_attn_supported,
            "cpu_threads": hw.cpu_threads,
        },
        "recommended_config": {
            "batch_size": rec.batch_size,
            "gradient_accumulation_steps": rec.gradient_accumulation_steps,
            "effective_batch_size": rec.effective_batch_size,
            "quantization": rec.quantization,
            "precision": rec.precision,
            "max_seq_length": rec.max_seq_length,
            "gradient_checkpointing": rec.gradient_checkpointing,
            "use_unsloth": rec.use_unsloth,
            "optim": rec.optim,
            "lora_r": rec.lora_r,
            "lora_alpha": rec.lora_alpha,
            "learning_rate": rec.learning_rate,
            "num_train_epochs": rec.num_train_epochs,
        },
    })


def export_investigation_dataframe(request, investigation_id: int):
    """
    Exports a high-resolution, flattened Pandas DataFrame of all results in an Investigation.
    Includes full metadata, prompt details, response strings, and nested extra_metrics (such as
    step counts, hop counts, routing decisions, and internal monologue trajectories).
    Supports format='csv' (default) and format='json'.
    """
    investigation = get_object_or_404(Investigation, pk=investigation_id)
    fmt = request.GET.get("format", "csv").lower()
    
    df = investigation.to_dataframe()
    if df.empty:
        return HttpResponse("No results found for this investigation.", status=404)

    # Reset index so grouped columns are exported cleanly as standard columns
    df_flat = df.reset_index()

    if fmt == "json":
        response = HttpResponse(df_flat.to_json(orient="records", indent=2), content_type="application/json")
        response["Content-Disposition"] = f'attachment; filename="investigation_{investigation.id}_highres.json"'
    else:
        response = HttpResponse(df_flat.to_csv(index=False), content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="investigation_{investigation.id}_highres.csv"'
    return response



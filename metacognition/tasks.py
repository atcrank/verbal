import logging
logger = logging.getLogger(__name__)

import json
import typing
from django.tasks import task
from .models import CognitiveBlueprint, OUTPUT_TYPES
from llm_api.models import Conversation, PromptResponseLog
from llm_api.apps import service_registry

from langchain_core.messages import HumanMessage, SystemMessage, AIMessage
from .compiler import compile_graph_from_blueprint

# --- UTILITIES ---

def check_for_banned_concepts(text: str, blueprint: CognitiveBlueprint, nlp_service) -> set:
    banned_terms = {"racist", "sexist", "pornography", "slur"}
    for mod_list in blueprint.moderation_lists.all():
        for term in mod_list.concepts.split(","):
            clean_term = term.strip().lower()
            if clean_term:
                banned_terms.add(clean_term)
                
    if not banned_terms:
        return set()

    response_lemmas = set([t.lower() for t in nlp_service.get_lemmatized_tokens(text)])
    return response_lemmas.intersection(banned_terms)

def get_schema_object(schema_def):
    if not schema_def:
        return None
        
    if schema_def.schema_type == 'json' and schema_def.json_schema:
        try:
            schema_dict = json.loads(schema_def.json_schema)
            from outlines.types import JsonSchema
            return JsonSchema(schema_dict)
        except json.JSONDecodeError:
            logger.info(f"Warning: Invalid JSON Schema in schema '{schema_def.name}'")
    elif schema_def.schema_type == 'pydantic' and schema_def.pydantic_model_name:
        schema_obj = OUTPUT_TYPES.get(schema_def.pydantic_model_name)
        if not schema_obj:
            logger.info(f"Warning: Pydantic model '{schema_def.pydantic_model_name}' not found in OUTPUT_TYPES.")
        return schema_obj
        
    return None

def parse_structured_response(raw_output, schema_def) -> str:
    if not isinstance(raw_output, str):
        if hasattr(raw_output, 'model_dump_json'):
            return raw_output.model_dump_json(indent=2)
        return str(raw_output)

    try:
        if schema_def.schema_type == 'pydantic' and schema_def.pydantic_model_name:
            pydantic_model = OUTPUT_TYPES.get(schema_def.pydantic_model_name)
            if pydantic_model:
                parsed_obj = pydantic_model.model_validate_json(raw_output)
                return parsed_obj.model_dump_json(indent=2)
        elif schema_def.schema_type == 'json':
            parsed_dict = json.loads(raw_output)
            return json.dumps(parsed_dict, indent=2)
    except Exception as e:
        logger.info(f"Warning: Failed to parse structured output according to schema '{schema_def.name}': {e}")
        
    return raw_output


def derive_final_response(result_state: dict) -> str:
    """
    WS27: Resolves the human-facing final_response from the LangGraph execution state.
    Prioritizes state['final_output'] from action nodes over intermediate evaluation entries.
    When the graph halts on a failure, synthesizes the candidate output with the evaluator's critique.
    """
    candidate_output = result_state.get("final_output")
    monologue = result_state.get("internal_monologue", [])

    if not candidate_output and monologue:
        # Walk backwards through monologue, skipping evaluation verdicts
        for entry in reversed(monologue):
            step_name = entry.get("step_name", "")
            if not step_name.endswith("(Evaluation)"):
                candidate_output = entry.get("output", entry.get("result", ""))
                if candidate_output:
                    break

    route_to = result_state.get("route_to")
    eval_feedback = result_state.get("evaluator_feedback")
    last_step_failed = monologue[-1].get("failed") if monologue else False

    if (route_to == "FAILURE" or last_step_failed) and eval_feedback:
        prefix = candidate_output or "The requested reasoning task could not be completed."
        return (
            f"{prefix}\n\n---\n"
            f"> ⚠️ **Evaluation Notice**: The proposed response did not satisfy all verification criteria.\n"
            f"> **Evaluator Critique**: {eval_feedback}"
        )

    if candidate_output:
        return candidate_output

    if monologue:
        # If all steps were evaluation steps or no explicit output was set, return latest non-eval monologue
        for entry in reversed(monologue):
            step_name = entry.get("step_name", "")
            if not step_name.endswith("(Evaluation)"):
                return entry.get("output", "No output.")
        return monologue[-1].get("output", "No output.")

    return "No output."


# --- CORE EXECUTION ---

from uuid import uuid4
from .events import publish_blueprint_event, clear_cancellation_flag

@task
def task_run_blueprint_async(blueprint_id: int, 
                             user_prompt: str, 
                             conversation_id: typing.Optional[str] = None, 
                             user_id: typing.Optional[int] = None, 
                             max_steps: int = 100, 
                             run_id: typing.Optional[str] = None,
                             parent_log_id: typing.Optional[str] = None,
                             initial_log_id: typing.Optional[str] = None):
    """Asynchronous wrapper for running a blueprint."""
    if conversation_id and not parent_log_id and user_prompt:
        from llm_api.llamacpp_client import maybe_refine_conversation_title
        maybe_refine_conversation_title(str(conversation_id), user_prompt)
    return run_blueprint(blueprint_id, user_prompt, conversation_id, user_id, 
                         parent_log_id=parent_log_id, initial_log_id=initial_log_id,
                         max_steps=max_steps, run_id=run_id)


@task
def task_resume_blueprint_async(blueprint_id: int, thread_id: str, run_id: str, approved_tool: typing.Optional[str] = None, user_prompt: typing.Optional[str] = None, max_steps: int = 100):
    """Asynchronously resumes an interrupted LangGraph blueprint from its checkpoint."""
    try:
        blueprint = CognitiveBlueprint.objects.get(id=blueprint_id)
    except CognitiveBlueprint.DoesNotExist:
        publish_blueprint_event(run_id, "error", {"error": "Blueprint not found."})
        return {"error": "Blueprint not found.", "status": 404}

    graph = compile_graph_from_blueprint(blueprint)
    config = {"configurable": {"thread_id": thread_id}, "recursion_limit": max_steps}

    state_updates = {"run_id": run_id}
    if approved_tool:
        state_updates["approved_tools"] = [approved_tool]
    if user_prompt:
        state_updates["working_memory"] = [HumanMessage(content=user_prompt)]

    try:
        logger.info(f"Resuming checkpoint thread {thread_id} for {blueprint.name} (run_id={run_id})")
        graph.update_state(config, state_updates)
        result_state = graph.invoke(None, config)
    except Exception as e:
        import traceback
        logger.error(f"LangGraph resumption failed: {traceback.format_exc()}")
        publish_blueprint_event(run_id, "error", {"error": str(e)})
        return {"error": f"Resumption failed: {str(e)}", "status": 500}

    monologue = result_state.get("internal_monologue", [])
    final_response = derive_final_response(result_state)

    if result_state.get("route_to") == "USER_INPUT_REQUIRED" and result_state.get("pending_approval"):
        publish_blueprint_event(run_id, "approval_required", result_state["pending_approval"])
    else:
        publish_blueprint_event(run_id, "completed", {
            "blueprint_name": blueprint.name,
            "final_response": final_response,
            "route_to": result_state.get("route_to"),
            "internal_monologue": monologue,
            "thread_id": thread_id,
            "run_id": run_id
        })

    return {
        "blueprint_name": blueprint.name,
        "final_response": final_response,
        "internal_monologue": monologue,
        "thread_id": thread_id,
        "run_id": run_id
    }

def run_blueprint(blueprint_id: int, 
                  user_prompt: str, 
                  conversation_id: typing.Optional[str] = None, 
                  user_id: typing.Optional[int] = None,
                  parent_log_id: typing.Optional[str] = None,
                  initial_log_id: typing.Optional[str] = None,
                  max_steps: int = 100,
                  run_id: typing.Optional[str] = None):

    run_id = run_id or str(uuid4())

    try:
        blueprint = CognitiveBlueprint.objects.get(id=blueprint_id)
    except CognitiveBlueprint.DoesNotExist:
        publish_blueprint_event(run_id, "error", {"error": "Blueprint not found."})
        return {"error": "Blueprint not found.", "status": 404}

    # 0. Handle Conversation Tracking
    from django.contrib.auth import get_user_model
    User = get_user_model()
    if not user_id:
        night_manager, _ = User.objects.get_or_create(username="NightManager")
        user_id = night_manager.id

    # 0.1 Invariant Governance Check: Block locked blueprints from runtime execution
    active_user = User.objects.filter(id=user_id).first()
    from .governance import evaluate_blueprint_governance
    gov_compat = evaluate_blueprint_governance(blueprint, active_user)
    if gov_compat["is_locked"]:
        err_msg = f"Blueprint execution blocked: {gov_compat['tooltip']}"
        logger.warning(
            "Governance policy blocked execution of blueprint '%s' for user %s: %s",
            blueprint.name,
            active_user,
            gov_compat["tooltip"],
        )
        publish_blueprint_event(run_id, "error", {"error": err_msg})
        return {"error": err_msg, "status": 403}

    if conversation_id:
        try:
            conversation = Conversation.objects.get(id=conversation_id)
        except Conversation.DoesNotExist:
            publish_blueprint_event(run_id, "error", {"error": "Conversation not found."})
            return {"error": "Conversation not found.", "status": 404}
    else:
        import os
        import shutil
        from django.contrib.auth import get_user_model
        User = get_user_model()
        night_manager_user = User.objects.filter(username="NightManager").first()
        active_user = User.objects.filter(id=user_id).first()
        username = active_user.username if active_user else ""

        if night_manager_user and user_id == night_manager_user.id:
            title = f"NightManager: {blueprint.name}"
            conversation, _ = Conversation.objects.get_or_create(
                user_id=user_id,
                title=title
            )
        elif username in ("test_user", "rag_test_user") or username.startswith("test_"):
            title = f"Trial: {blueprint.name}"
            conversation, _ = Conversation.objects.get_or_create(
                user_id=user_id,
                title=title
            )
            # Reset / clean previous trial files from the shared doctests workspace
            trial_workspace = conversation.get_workspace_dir()
            if os.path.exists(trial_workspace):
                for item in os.listdir(trial_workspace):
                    if item == ".git":
                        continue
                    item_path = os.path.join(trial_workspace, item)
                    try:
                        if os.path.isdir(item_path):
                            shutil.rmtree(item_path)
                        else:
                            os.remove(item_path)
                    except Exception as e:
                        logger.info(f"Failed to reset trial workspace item {item_path}: {e}")
        else:
            conversation = Conversation.objects.create(
                user_id=user_id,
                title=user_prompt.split(".")[0][:50] + "..."
            )

    # 2. Setup initial state
    from .state import AgentState
    from langchain_core.messages import HumanMessage, AIMessage

    # Reconstruct prior conversation messages along the active DAG path if continuing a conversation
    working_messages = []
    if conversation_id and conversation:
        prior_raw = conversation.as_messages(leaf_log_id=parent_log_id, include_state_tree=False)
        for msg in prior_raw:
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "user":
                working_messages.append(HumanMessage(content=content))
            elif role == "assistant":
                working_messages.append(AIMessage(content=content))

    if not working_messages or getattr(working_messages[-1], "content", None) != user_prompt:
        working_messages.append(HumanMessage(content=user_prompt))

    # Seed baseline state_tree if conversation state_tree is empty
    initial_tree = dict(conversation.state_tree or {})
    if not initial_tree or not initial_tree.get("macro_objective"):
        initial_tree["macro_objective"] = user_prompt.strip()[:300]
        initial_tree.setdefault("tasks", {})
        initial_tree.setdefault("established_facts", [])
        initial_tree.setdefault("open_questions", [])
        initial_tree.setdefault("settled_milestones", {})
        conversation.state_tree = initial_tree
        conversation.save(update_fields=['state_tree'])

    initial_state = AgentState(
        working_memory=working_messages,
        state_tree=initial_tree,
        rag_context="",
        route_to=None,
        resume_to=None,
        conversation_id=str(conversation.id),
        user_id=user_id,
        step_count=0,
        max_steps=max_steps,
        retries_remaining={},
        internal_monologue=[],
        scratch={
            "current_chunk_index": 0,
        },
        token_budget_remaining=None,
        run_id=run_id,
        pending_approval=None,
        approved_tools=[],
        last_log_id=parent_log_id,
        initial_log_id=initial_log_id,
    )

    
    # Key the checkpoint thread_id by conversation + blueprint name
    # to prevent sub-blueprints from colliding with parent checkpoints.
    thread_id = f"{conversation.id}_{blueprint.name}"
    config = {"configurable": {"thread_id": thread_id}, "recursion_limit": max_steps}
    
    # Check Langgraph compile setup
    graph = compile_graph_from_blueprint(blueprint)

    # 3. Invoke LangGraph
    logger.info(f"Starting LangGraph execution for blueprint {blueprint.name} (thread_id={thread_id}, run_id={run_id})")
    try:
        current_state = graph.get_state(config)
        if current_state and current_state.next:
            # We are resuming an interrupted graph (e.g. user-input-required).
            # Update the working memory with the new user prompt.
            logger.info(f"Resuming interrupted graph for {blueprint.name}, next={current_state.next}")
            graph.update_state(config, {
                "working_memory": [HumanMessage(content=user_prompt)],
                "run_id": run_id,
                "last_log_id": initial_log_id or parent_log_id,
                "initial_log_id": initial_log_id,
            })
            result_state = graph.invoke(None, config)
        else:
            # First time running or completed prior run.
            # Clear any stale checkpoints for this thread_id so the graph
            # starts fresh rather than immediately returning the old final state.
            if current_state and current_state.values:
                from .models import AgentCheckpoint
                stale_count, _ = AgentCheckpoint.objects.filter(thread_id=thread_id).delete()
                if stale_count:
                    logger.info(f"Cleared {stale_count} stale checkpoint(s) for thread {thread_id}")
            
            result_state = graph.invoke(initial_state, config)

    except Exception as e:
        import traceback
        logger.error(f"LangGraph execution failed: {traceback.format_exc()}")
        publish_blueprint_event(run_id, "error", {"error": str(e)})
        return {"error": f"Execution failed: {str(e)}", "status": 500}

    # Sync updated state_tree from LangGraph back to conversation.state_tree
    if result_state.get("state_tree"):
        from llm_api.state_tree import fast_compact_state_tree
        compacted = fast_compact_state_tree(result_state["state_tree"])
        conversation.state_tree = compacted
        update_fields = ['state_tree']
        macro_obj = compacted.get("macro_objective")
        existing_title = conversation.title or ""
        is_pinned_namespace = existing_title.startswith(
            ("Trial:", "Doctest:", "Metacognition Trial:", "NightManager:")
        )
        if macro_obj and str(macro_obj).strip() and not is_pinned_namespace:
            clean_title = str(macro_obj).strip().split("\n")[0][:80]
            if clean_title:
                conversation.title = clean_title
                update_fields.append('title')
        conversation.save(update_fields=update_fields)


    monologue = result_state.get("internal_monologue", [])
    final_response = derive_final_response(result_state)

    # WS27: Ensure exactly one public TURN record exists with the final response
    turn_log = None
    if initial_log_id:
        turn_log = PromptResponseLog.objects.filter(id=initial_log_id).first()
    if not turn_log and conversation:
        turn_log = PromptResponseLog.objects.create(
            conversation=conversation,
            parent_log_id=parent_log_id,
            user_id=user_id,
            user_prompt=user_prompt,
            blueprint_id=blueprint.id,
            log_kind=PromptResponseLog.LogKind.TURN,
            generated_response=final_response,
            system_prompt=blueprint.description or blueprint.name,
        )
    elif turn_log:
        turn_log.generated_response = final_response
        turn_log.log_kind = PromptResponseLog.LogKind.TURN
        turn_log.blueprint_id = blueprint.id
        if not turn_log.user_prompt and user_prompt:
            turn_log.user_prompt = user_prompt
        # Collect and aggregate any rag_selections from intermediate trace logs
        trace_logs = PromptResponseLog.objects.filter(
            conversation=conversation,
            log_kind=PromptResponseLog.LogKind.TRACE,
            reasoning_step__blueprint=blueprint
        )
        collected_rag = list(turn_log.rag_selections or [])
        for tl in trace_logs:
            if tl.rag_selections and isinstance(tl.rag_selections, list):
                for r in tl.rag_selections:
                    if r not in collected_rag:
                        collected_rag.append(r)
        if collected_rag:
            turn_log.rag_selections = collected_rag
        turn_log.save(update_fields=['generated_response', 'log_kind', 'blueprint_id', 'user_prompt', 'rag_selections'])
    
    if result_state.get("route_to") == "USER_INPUT_REQUIRED" and result_state.get("pending_approval"):
        publish_blueprint_event(run_id, "approval_required", result_state["pending_approval"])
    else:
        publish_blueprint_event(run_id, "completed", {
            "blueprint_name": blueprint.name,
            "conversation_id": str(conversation.id),
            "final_response": final_response,
            "route_to": result_state.get("route_to"),
            "internal_monologue": monologue,
            "thread_id": thread_id,
            "run_id": run_id
        })
    
    return {
        "blueprint_name": blueprint.name,
        "conversation_id": str(conversation.id),
        "final_response": final_response,
        "internal_monologue": monologue,
        "working_memory": [
            {"role": getattr(m, "type", "unknown"), "content": getattr(m, "content", "")} 
            for m in result_state.get("working_memory", [])
        ],
        "thread_id": thread_id,
        "run_id": run_id,
        "route_to": result_state.get("route_to"),
        "pending_approval": result_state.get("pending_approval"),
        "state_tree": result_state.get("state_tree") or conversation.state_tree,
        "scratch": result_state.get("scratch", {})
    }

task_run_blueprint_sync = run_blueprint

@task
def task_update_performance_scores():
    """
    Periodic task to compute EWMA for ReasoningSteps based on their recent PromptResponseLogs.
    Updates the performance_score field.
    """
    from .models import ReasoningStep
    from llm_api.models import PromptResponseLog
    
    alpha = 0.3
    steps = ReasoningStep.objects.all()
    
    for step in steps:
        logs = PromptResponseLog.objects.filter(reasoning_step=step).order_by('created_at')
        if not logs.exists():
            continue
        
        score = step.performance_score
        for log in logs:
            if log.step_status == PromptResponseLog.StepStatus.SUCCESS:
                val = 1.0
            elif log.step_status in [PromptResponseLog.StepStatus.FAILURE, PromptResponseLog.StepStatus.RETRY]:
                val = 0.0
            else:
                continue
            score = (alpha * val) + ((1 - alpha) * score)
            
        step.performance_score = score
        step.save()
    logger.info("Updated performance_scores for all ReasoningSteps.")

@task
def task_compact_conversation_state_trees(threshold_chars: int = 2500, target_ratio: float = 0.5):
    """
    Periodic NightManager task to discover conversations with bloated state_trees (>75% capacity)
    and intelligently compact them down to ~target_ratio (~50%) while synthesizing
    older resolved milestones into ancient_discussions breadcrumbs.
    """
    from llm_api.state_tree import intelligent_compact_state_tree
    import json

    conversations = Conversation.objects.filter(state_tree__isnull=False)
    compacted_count = 0

    for conv in conversations:
        tree = conv.state_tree
        if not tree or not isinstance(tree, dict):
            continue
        serialized = json.dumps(tree)
        if len(serialized) >= threshold_chars:
            logger.info(f"🌙 NightManager compacting state_tree for Conversation {conv.id} ({len(serialized)} chars)")
            new_tree = intelligent_compact_state_tree(tree, target_ratio=target_ratio)
            conv.state_tree = new_tree
            conv.save(update_fields=['state_tree'])
            compacted_count += 1

    logger.info(f"🌙 NightManager state tree compaction complete. Compacted {compacted_count} conversations.")
    return {"status": "success", "compacted_count": compacted_count}


@task
def task_prune_reasoning_step_variants(
    max_depth: int = 4,
    min_runs: int = 10,
    score_threshold: float = 0.2,
    dry_run: bool = False
):
    """
    Scheduled NightManager task to prune variant trees, collapse intermediate
    retired ancestors, and maintain maximum depth at <= max_depth generations.
    """
    from .pruning import prune_blueprint_variants

    results = prune_blueprint_variants(
        max_depth=max_depth,
        min_runs=min_runs,
        score_threshold=score_threshold,
        dry_run=dry_run
    )
    logger.info(f"🌙 NightManager variant pruning complete: {results}")
    return results


import logging
import json
from typing import Dict, Any, List, Optional
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage

from langgraph.graph import StateGraph, END
from langgraph.constants import Send
from langgraph.graph.state import CompiledStateGraph

from .models import CognitiveBlueprint, ReasoningStep, ToolDefinition
from .state import AgentState
from .checkpointer import DjangoCheckpointer
from .tool_executor import execute_tool
from .summarizer import summarize_if_needed

logger = logging.getLogger(__name__)


def resolve_active_steps(blueprint: CognitiveBlueprint) -> tuple[Dict[int, ReasoningStep], Dict[int, int]]:
    """
    Selects the active variant for each step lineage in a blueprint.
    Returns (resolved_steps, root_mapping).
    """
    import random
    lineage_groups = ReasoningStep.objects.active_for_blueprint(blueprint)
    
    # We also need a fast lookup of step.id -> canonical_root.id for the router
    all_steps = list(blueprint.steps.all())
    step_map = {s.id: s for s in all_steps}
    root_mapping = {}
    
    def get_root_id(step):
        curr = step
        seen = set()
        while curr.parent_step_id and curr.parent_step_id not in seen:
            seen.add(curr.id)
            if curr.parent_step_id in step_map:
                curr = step_map[curr.parent_step_id]
            else:
                curr = curr.parent_step
        return curr.id
        
    for step in all_steps:
        root_mapping[step.id] = get_root_id(step)

    resolved = {}
    for root_id, variants in lineage_groups.items():
        if len(variants) == 1 and variants[0].id == root_id and not variants[0].variants.filter(is_active=True).exists():
            resolved[root_id] = variants[0]
        else:
            weights = [max(v.selection_weight, 0.01) for v in variants]
            [selected] = random.choices(variants, weights=weights, k=1)
            resolved[root_id] = selected
            logger.info(f"Variant selection for lineage {root_id}: selected '{selected.name}' "
                        f"(weight={selected.selection_weight}, id={selected.id})")
                        
    return resolved, root_mapping


def _format_state_tree(state_tree: dict) -> str:
    """Renders conversation state_tree in clean Markdown or JSON."""
    if not state_tree or not isinstance(state_tree, dict):
        return ""
    lines = ["### Conversation State Tree:"]
    if "macro_objective" in state_tree:
        lines.append(f"- **Objective:** {state_tree['macro_objective']}")
    if "active_task" in state_tree:
        lines.append(f"- **Active Task:** {state_tree['active_task']}")
    if "tasks" in state_tree and isinstance(state_tree["tasks"], dict):
        lines.append("- **Tasks:**")
        for tid, tinfo in state_tree["tasks"].items():
            if isinstance(tinfo, dict):
                status = tinfo.get("status", "PENDING")
                title = tinfo.get("title", tid)
                lines.append(f"  - [{status}] {title}")
            else:
                lines.append(f"  - {tid}: {tinfo}")
    if "working_hypotheses" in state_tree and isinstance(state_tree["working_hypotheses"], list):
        lines.append("- **Working Hypotheses:**")
        for hyp in state_tree["working_hypotheses"]:
            lines.append(f"  - {hyp}")
    if "open_questions" in state_tree and isinstance(state_tree["open_questions"], list):
        lines.append("- **Open Questions:**")
        for q in state_tree["open_questions"]:
            lines.append(f"  - {q}")
    if "established_facts" in state_tree and isinstance(state_tree["established_facts"], list):
        lines.append("- **Established Facts:**")
        for f in state_tree["established_facts"]:
            lines.append(f"  - {f}")
    if "evidence_citations" in state_tree and isinstance(state_tree["evidence_citations"], list):
        lines.append("- **Evidence Citations:**")
        for c in state_tree["evidence_citations"]:
            lines.append(f"  - {c}")

    if len(lines) == 1:
        return f"### Conversation State Tree:\n```json\n{json.dumps(state_tree, indent=2)}\n```"
    return "\n".join(lines)


def _extract_established_fact(text: str) -> Optional[str]:
    """Extracts a concise cited fact from sub-blueprint output, omitting negative results."""
    raw = (text or "").strip()
    if not raw or "no empirical evidence found" in raw.lower():
        return None
    finding = ""
    citation = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("- Finding:"):
            finding = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("- Citation:") and "[Author, Year]" not in stripped:
            citation = stripped.split(":", 1)[1].strip()
    if finding:
        return f"{finding} {citation}".strip()
    return raw


def _merge_state_trees(parent_tree: dict, child_tree: dict) -> dict:
    """
    Merges updates from child sub-blueprint state_tree into parent state_tree.
    Preserves parent tasks and updates status/resolutions from child.
    """
    if not child_tree:
        return parent_tree or {}
    if not parent_tree:
        return dict(child_tree)

    merged = dict(parent_tree)
    for key, val in child_tree.items():
        if key in ["working_hypotheses", "open_questions", "established_facts", "evidence_citations"] and isinstance(val, list):
            existing = merged.get(key, [])
            if isinstance(existing, list):
                merged[key] = list(dict.fromkeys(existing + val))
            else:
                merged[key] = val
        elif key == "tasks" and isinstance(val, dict):
            existing_tasks = merged.get("tasks", {})
            if isinstance(existing_tasks, dict):
                merged_tasks = dict(existing_tasks)
                merged_tasks.update(val)
                merged["tasks"] = merged_tasks
            else:
                merged["tasks"] = val
        elif isinstance(val, dict) and isinstance(merged.get(key), dict):
            nested = dict(merged[key])
            nested.update(val)
            merged[key] = nested
        else:
            merged[key] = val
    return merged


def _resolve_tool_arguments(mapping: dict, state: AgentState, step: ReasoningStep) -> dict:
    """
    Resolves declarative parameter mapping from the current agent state.
    Supports templates:
    - "$user_prompt": extracts the original user prompt or latest human message content
    - "$state_tree.<path>": resolves dot-separated path in Conversation.state_tree
    - "$scratch.<key>": resolves variable from scratch dict
    - default fallback: if empty mapping and tool has 'document_reader' or 'search' in name,
      passes query=$user_prompt, action='search'
    """
    resolved = {}
    
    # Helper to get user prompt
    user_prompt = ""
    wm = state.get("working_memory", [])
    for m in wm:
        m_type = getattr(m, "type", "") or getattr(m, "role", "")
        if m_type in ("human", "user"):
            user_prompt = getattr(m, "content", str(m))
    if not user_prompt and state.get("user_prompt"):
        user_prompt = state.get("user_prompt")
        
    state_tree = state.get("state_tree") or {}
    scratch = state.get("scratch") or {}
    
    mapping = mapping or {}
    for param_name, template in mapping.items():
        if isinstance(template, str):
            if template == "$user_prompt":
                resolved[param_name] = user_prompt
            elif template.startswith("$state_tree."):
                path = template[len("$state_tree."):].split(".")
                curr = state_tree
                for p in path:
                    if isinstance(curr, dict):
                        curr = curr.get(p)
                    else:
                        curr = None
                        break
                resolved[param_name] = curr if curr is not None else ""
            elif template.startswith("$scratch."):
                key = template[len("$scratch."):]
                resolved[param_name] = scratch.get(key, "")
            else:
                resolved[param_name] = template
        else:
            resolved[param_name] = template
            
    # Default fallback for document_reader or search tools if mapping is empty
    if not resolved and step.deterministic_tool:
        tool_name = step.deterministic_tool.name.lower()
        if "document_reader" in tool_name or "search" in tool_name:
            resolved = {"action": "search", "query": user_prompt}
            
    return resolved


def _make_action_node(step: ReasoningStep, root_mapping: Dict[int, int]):

    """
    Creates an action node function closure for a given ReasoningStep.
    """
    def action_node(state: AgentState) -> dict:
        from llm_api.ai_service import AIService
        from llm_api.apps import service_registry
        
        # Track step count and retries — mirrors the old while-loop semantics:
        # First visit: initialize retries to max_retries, proceed.
        # Re-entry: decrement retries. If <= 0, abort immediately.
        step_count = state.get("step_count", 0) + 1
        retries_remaining = dict(state.get("retries_remaining", {}))
        step_key = str(step.id)
        
        # --- Task 7: Cancellation / Interrupt Check ---
        from metacognition.events import is_cancelled, publish_blueprint_event
        run_id = state.get("run_id") or state.get("conversation_id")
        if is_cancelled(run_id):
            logger.info(f"Execution cancelled for run_id={run_id}. Halting graph at step '{step.name}'.")
            publish_blueprint_event(run_id, "cancelled", {
                "step_name": step.name,
                "step_count": step_count,
                "message": "Execution halted by user request."
            })
            return {
                "route_to": "END",
                "step_count": step_count,
                "retries_remaining": retries_remaining,
                "internal_monologue": [{
                    "step_name": step.name,
                    "output": "HALTED: Execution cancelled by user.",
                    "failed": False,
                    "step_count": step_count
                }],
                "scratch": dict(state.get("scratch", {}))
            }
        
        # Publish step start event
        publish_blueprint_event(run_id, "step_started", {
            "step_id": step.id,
            "step_name": step.name,
            "step_count": step_count,
            "max_steps": state.get("max_steps", 50)
        })

        # --- max_steps Safety Brake ---
        # step_count = total node visits across the entire graph (including loop re-visits).
        # max_steps = hard cap on total node visits to prevent runaway execution.
        max_steps = state.get("max_steps", 50)
        if step_count > max_steps:
            logger.warning(f"max_steps ({max_steps}) exceeded at step_count={step_count}. Halting graph.")
            publish_blueprint_event(run_id, "error", {
                "step_name": step.name,
                "error": f"max_steps limit ({max_steps}) exceeded after {step_count} node visits."
            })
            return {
                "route_to": "END",
                "step_count": step_count,
                "retries_remaining": retries_remaining,
                "internal_monologue": [{
                    "step_name": step.name,
                    "output": f"ABORTED: max_steps limit ({max_steps}) exceeded after {step_count} node visits.",
                    "failed": True,
                    "step_count": step_count
                }],
                "scratch": dict(state.get("scratch", {}))
            }
        
        # --- Token Budget & Summarization ---
        current_budget = state.get("token_budget_remaining")
        if current_budget is None:
            current_budget = 8000
        working_memory = list(state.get("working_memory", []))
        
        summary_remove_msgs = []
        if current_budget < 500: # Threshold to trigger summarizer
            from metacognition.summarizer import summarize_if_needed
            temp_state = dict(state)
            temp_state["token_budget_remaining"] = current_budget
            temp_state["working_memory"] = working_memory
            
            summary_updates = summarize_if_needed(temp_state)
            if "working_memory" in summary_updates:
                summary_remove_msgs = summary_updates["working_memory"]
                remove_ids = {m.id for m in summary_remove_msgs if getattr(m, 'id', None)}
                working_memory = [m for m in working_memory if getattr(m, 'id', None) not in remove_ids]
                
                # Reset budget based on remaining memory
                word_count = sum(len(str(getattr(m, 'content', '')).split()) for m in working_memory)
                current_budget = 8000 - int(word_count * 1.3)

        if step_key not in retries_remaining:
            # First visit to this step
            retries_remaining[step_key] = step.max_retries
        else:
            # Re-entry (looped back via SELF)
            retries_remaining[step_key] -= 1
            if retries_remaining[step_key] <= 0:
                # Abort: max retries exhausted — mirrors old while-loop `break`
                logger.warning(f"Max retries exhausted for step '{step.name}'. Aborting.")
                return {
                    "route_to": "END",  # Go straight to END, not FAILURE (avoids self-loop)
                    "step_count": step_count,
                    "retries_remaining": retries_remaining,
                    "internal_monologue": [{
                        "step_name": step.name,
                        "output": f"ABORTED: Max retries reached for step '{step.name}'.",
                        "failed": True,
                        "step_count": step_count
                    }],
                    "scratch": dict(state.get("scratch", {}))
                }
        
        # 1. Native Sub-Blueprint Execution Bypass
        if step.sub_blueprint_id:
            from .tasks import run_blueprint
            from llm_api.models import Conversation
            try:
                # Serialize accumulated working_memory into the sub-blueprint prompt
                prior_context = "\n".join(
                    getattr(m, 'content', str(m))
                    for m in state.get('working_memory', [])
                    if hasattr(m, 'content')
                )
                task_prompt = f"Macro Goal: {step.system_prompt}\n\nWorking Context (Prior Blueprint Conclusions):\n{prior_context}"
                logger.info(f"Step '{step.name}' bypassing LLM to execute sub-blueprint: {step.sub_blueprint.name}")
                
                # Propagate parent state_tree to sub-blueprint conversation
                parent_conv = Conversation.objects.filter(id=state.get("conversation_id")).first()
                parent_tree = dict(parent_conv.state_tree) if parent_conv and parent_conv.state_tree else {}
                
                # Use a stable, reusable Conversation for each sub-blueprint.
                # This limits proliferation to exactly 1 Conversation per sub-blueprint,
                # reused across nightly runs.
                sub_conv_title = f"NightManager: {step.sub_blueprint.name}"
                sub_conv, _ = Conversation.objects.get_or_create(
                    title=sub_conv_title,
                    user_id=state.get("user_id"),
                    defaults={"state_tree": parent_tree}
                )
                
                if parent_tree and not sub_conv.state_tree:
                    sub_conv.state_tree = parent_tree
                    sub_conv.save(update_fields=['state_tree'])
                
                res = run_blueprint(
                    blueprint_id=step.sub_blueprint_id, 
                    user_prompt=task_prompt, 
                    conversation_id=str(sub_conv.id),
                    user_id=state.get("user_id"),
                    max_steps=150  # Sub-blueprint step budget
                )
                
                final_response = res.get("final_response", "")
                monologue = res.get("internal_monologue", [])
                
                # Evaluate success/failure of the sub-blueprint
                sub_failed = False
                if not monologue:
                    # Sub-blueprint returned no execution trace at all
                    sub_failed = True
                    final_response = f"Sub-Blueprint '{step.sub_blueprint.name}' returned no execution trace."
                elif monologue[-1].get("failed"):
                    sub_failed = True

                # Merge child state_tree updates back into parent conversation
                sub_conv.refresh_from_db()
                scratch_merged = dict(state.get("scratch", {}))
                merged_tree = dict(state.get("state_tree") or {})
                if parent_conv:
                    current_parent_tree = parent_conv.state_tree or {}
                    merged_tree = _merge_state_trees(current_parent_tree, sub_conv.state_tree or {})
                    if not sub_failed and final_response:
                        fact = _extract_established_fact(final_response)
                        if fact:
                            facts = list(merged_tree.get("established_facts", []))
                            if fact not in facts:
                                facts.append(fact)
                            merged_tree["established_facts"] = facts
                    parent_conv.state_tree = merged_tree
                    parent_conv.save(update_fields=['state_tree'])
                elif not sub_failed and final_response:
                    fact = _extract_established_fact(final_response)
                    if fact:
                        facts = list(merged_tree.get("established_facts", []))
                        if fact not in facts:
                            facts.append(fact)
                        merged_tree["established_facts"] = facts

                scratch_merged["state_tree"] = merged_tree
                    
                working_prompt = f"\n[SYSTEM: Sub-Blueprint '{step.sub_blueprint.name}' Completed.\nSuccess: {not sub_failed}\nOutput:\n{final_response}\n]\n"
                
                monologue_entry = {
                    "step_name": step.name,
                    "output": working_prompt,
                    "failed": sub_failed,
                    "step_count": step_count,
                    "system_prompt": f"Native Sub-Blueprint Executor: {step.sub_blueprint.name}",
                    "user_prompt": [],
                    "sub_monologue": monologue
                }
                
                return {
                    "working_memory": summary_remove_msgs + [HumanMessage(content=working_prompt)],
                    "route_to": "FAILURE" if sub_failed else "SUCCESS",
                    "resume_to": None,
                    "step_count": step_count,
                    "retries_remaining": retries_remaining,
                    "internal_monologue": [monologue_entry],
                    "scratch": scratch_merged,
                    "state_tree": merged_tree,
                    "token_budget_remaining": current_budget,
                    "final_output": final_response if not sub_failed else None
                }

                
            except Exception as e:
                logger.error(f"Error executing sub-blueprint {step.sub_blueprint_id}: {e}")
                working_prompt = f"\n[SYSTEM: Failed to execute Sub-Blueprint '{step.sub_blueprint.name}': {e}]\n"
                monologue_entry = {
                    "step_name": step.name,
                    "output": working_prompt,
                    "failed": True,
                    "step_count": step_count,
                    "system_prompt": f"Native Sub-Blueprint Executor: {step.sub_blueprint.name}",
                    "user_prompt": []
                }
                return {
                    "working_memory": summary_remove_msgs + [HumanMessage(content=working_prompt)],
                    "route_to": "FAILURE",
                    "resume_to": None,
                    "step_count": step_count,
                    "retries_remaining": retries_remaining,
                    "internal_monologue": [monologue_entry],
                    "scratch": dict(state.get("scratch", {})),
                    "token_budget_remaining": current_budget
                }

        # 2. Pure Tool Execution Bypass
        if getattr(step, 'execution_mode', 'llm') == 'pure_tool':
            tool_def = step.deterministic_tool
            if not tool_def:
                err_msg = f"Step '{step.name}' configured with execution_mode='pure_tool' but no deterministic_tool specified."
                logger.error(err_msg)
                monologue_entry = {
                    "step_name": step.name,
                    "output": err_msg,
                    "failed": True,
                    "step_count": step_count,
                    "system_prompt": f"Deterministic Tool Executor (Missing Tool): {step.name}",
                    "user_prompt": []
                }
                return {
                    "working_memory": summary_remove_msgs + [SystemMessage(content=err_msg)],
                    "route_to": "FAILURE",
                    "resume_to": None,
                    "step_count": step_count,
                    "retries_remaining": retries_remaining,
                    "internal_monologue": [monologue_entry],
                    "scratch": dict(state.get("scratch", {})),
                    "token_budget_remaining": current_budget
                }

            # Check WS17 governance policy
            from .governance import is_tool_permitted
            user = state.get("user")
            if not user and state.get("user_id"):
                from django.contrib.auth.models import User
                user = User.objects.filter(id=state.get("user_id")).first()

            permitted, reason = is_tool_permitted(tool_def, user)
            if not permitted:
                err_msg = f"Deterministic tool '{tool_def.name}' blocked by governance policy: {reason}"
                logger.warning(err_msg)
                monologue_entry = {
                    "step_name": step.name,
                    "output": err_msg,
                    "failed": True,
                    "step_count": step_count,
                    "system_prompt": f"Deterministic Tool Governance Block: {tool_def.name}",
                    "user_prompt": []
                }
                return {
                    "working_memory": summary_remove_msgs + [SystemMessage(content=err_msg)],
                    "route_to": "FAILURE",
                    "resume_to": None,
                    "step_count": step_count,
                    "retries_remaining": retries_remaining,
                    "internal_monologue": [monologue_entry],
                    "scratch": dict(state.get("scratch", {})),
                    "token_budget_remaining": current_budget
                }

            # Check Human-in-the-Loop authorization if required
            approved_tools_list = list(state.get("approved_tools", []))
            tool_params = _resolve_tool_arguments(step.tool_args_mapping or {}, state, step)
            call_sig = f"{tool_def.name}:{json.dumps(tool_params, sort_keys=True)}"
            canonical_self_id = root_mapping[step.id]

            if tool_def.requires_approval and call_sig not in approved_tools_list and tool_def.name not in approved_tools_list:
                logger.warning(f"Tool '{tool_def.name}' requires human approval before execution. Suspending graph.")
                approval_payload = {
                    "tool_name": tool_def.name,
                    "tool_args": tool_params,
                    "tool_description": tool_def.description,
                    "step_id": step.id,
                    "step_name": step.name,
                    "call_signature": call_sig,
                    "thread_id": f"{state.get('conversation_id')}_{step.blueprint.name}",
                    "run_id": run_id
                }
                publish_blueprint_event(run_id, "approval_required", approval_payload)

                monologue_entry = {
                    "step_name": step.name,
                    "output": f"⏸️ Tool '{tool_def.name}' requires human approval before execution. Graph suspended.",
                    "tool_result": "Awaiting human authorization.",
                    "failed": False,
                    "step_count": step_count,
                    "system_prompt": f"Deterministic Tool Approval Required: {tool_def.name}",
                    "user_prompt": []
                }
                return {
                    "working_memory": summary_remove_msgs + [AIMessage(content=str(monologue_entry["output"]))],
                    "route_to": "USER_INPUT_REQUIRED",
                    "resume_to": f"step_{canonical_self_id}_action",
                    "pending_approval": approval_payload,
                    "step_count": step_count,
                    "retries_remaining": retries_remaining,
                    "internal_monologue": [monologue_entry],
                    "scratch": dict(state.get("scratch", {})),
                    "token_budget_remaining": current_budget
                }

            # Execute the tool directly
            try:
                hook_result = execute_tool(tool_def, state, params=tool_params)
                tool_failed = False
                if isinstance(hook_result, dict) and "error" in hook_result:
                    tool_failed = True
                    tool_output_str = str(hook_result["error"])
                elif isinstance(hook_result, str) and hook_result.lower().startswith("error"):
                    tool_failed = True
                    tool_output_str = hook_result
                else:
                    tool_output_str = str(hook_result)
            except Exception as e:
                logger.exception(f"Error executing deterministic tool '{tool_def.name}': {e}")
                tool_failed = True
                tool_output_str = f"Error: {e}"

            scratch_updates = dict(state.get("scratch", {}))
            scratch_updates["tool_output"] = tool_output_str
            scratch_updates["raw_retrieval_chunks"] = tool_output_str
            state_tree_updates = dict(state.get("state_tree") or {})

            if isinstance(hook_result, dict):
                if "scratch" in hook_result:
                    scratch_updates.update(hook_result["scratch"])
                if "current_chunk_index" in hook_result:
                    scratch_updates["current_chunk_index"] = hook_result["current_chunk_index"]
                if "state_tree" in hook_result:
                    state_tree_updates.update(hook_result["state_tree"])

            msg_content = f"[Deterministic Tool '{tool_def.name}' Output]:\n{tool_output_str}"
            monologue_entry = {
                "step_name": step.name,
                "output": msg_content,
                "failed": tool_failed,
                "step_count": step_count,
                "system_prompt": f"Deterministic Tool Executor: {tool_def.name}",
                "user_prompt": []
            }

            return {
                "working_memory": summary_remove_msgs + [HumanMessage(content=msg_content)],
                "route_to": "FAILURE" if tool_failed else "SUCCESS",
                "resume_to": None,
                "step_count": step_count,
                "retries_remaining": retries_remaining,
                "internal_monologue": [monologue_entry],
                "scratch": scratch_updates,
                "state_tree": state_tree_updates,
                "token_budget_remaining": current_budget,
                "final_output": tool_output_str if not tool_failed else None
            }

        system_prompt = step.system_prompt
        if state.get("rag_context"):
            system_prompt += f"\n\nContext provided:\n{state.get('rag_context')}"
        if state.get("scratch"):
            visible_scratch = {
                k: v for k, v in state.get("scratch", {}).items()
                if not str(k).startswith("_")
            }
            if visible_scratch:
                system_prompt += f"\n\nScratchpad Variables:\n{json.dumps(visible_scratch, indent=2)}"
        
        # Inject Conversation.state_tree into the prompt when include_state_tree is enabled
        if getattr(step, 'include_state_tree', True) and state.get("conversation_id"):
            try:
                from llm_api.models import Conversation
                from llm_api.state_tree import format_focal_state_tree
                active_tree = state.get("state_tree")
                if not active_tree:
                    conv = Conversation.objects.filter(id=state["conversation_id"]).first()
                    active_tree = conv.state_tree if conv else None
                if active_tree:
                    formatted_tree = format_focal_state_tree(active_tree)
                    if not formatted_tree:
                        formatted_tree = _format_state_tree(active_tree)
                    if formatted_tree:
                        system_prompt += f"\n\n{formatted_tree}"
            except Exception:
                pass

        # WS17 Governance: Filter tools by 3-tier governance policy before building directives
        from .governance import get_lockdown_level, is_tool_permitted
        user = state.get("user")
        if not user and state.get("user_id"):
            from django.contrib.auth.models import User
            user = User.objects.filter(id=state.get("user_id")).first()

        all_tools = list(step.available_tools.all())
        tools = []
        for t in all_tools:
            permitted, reason = is_tool_permitted(t, user)
            if permitted:
                tools.append(t)
            else:
                logger.info(f"Tool '{t.name}' filtered out by governance policy: {reason}")

        # Inject dynamic, capability-accurate model self-awareness directive
        lockdown_level = get_lockdown_level()
        from llm_api.prompt_identity import build_model_self_awareness_directive
        self_awareness_block = build_model_self_awareness_directive(
            include_state_tree=bool(getattr(step, "include_state_tree", True)),
            available_tools=[t.name for t in tools],
            lockdown_level=lockdown_level,
        )
        system_prompt += f"\n\n{self_awareness_block}"

        # WS17: Inject Governance Context Directive
        gov_directive = f"\n\n[SYSTEM GOVERNANCE DIRECTIVE]\nActive Lockdown Mode: {lockdown_level}."
        if lockdown_level == "CHAT_ONLY":
            gov_directive += " All agentic workflows and model-invoked tools (including code execution and automated search) are disabled by host policy. Respond in direct conversation only."
        elif lockdown_level == "RESTRICTED":
            gov_directive += " Model-written code execution and external network tools are disabled by host policy. Answer requests using deterministic reasoning and available domain tools."
        elif lockdown_level == "CONTROLLED":
            gov_directive += " Model code execution is restricted to authorized operators."
        elif lockdown_level == "DEVELOPMENT":
            gov_directive += " Active Research Mode: Extended tools permitted for development research."
        system_prompt += gov_directive

        prev_feedback = state.get("evaluator_feedback")
        if prev_feedback:
            system_prompt += (
                f"\n\n[PREVIOUS STEP EVALUATION FEEDBACK]\n{prev_feedback}\n"
                "Address this feedback directly in your next action."
            )

        sys_msg = SystemMessage(content=system_prompt)
        
        # Ensure we don't duplicate the system prompt if it's already the first message
        messages = working_memory
        
        if not messages or not isinstance(messages[0], SystemMessage):
            messages = [sys_msg] + messages
        else:
            # Replace the first message (the old system prompt) with the new one for this step
            messages = [sys_msg] + messages[1:]
            
        # Call the LLM using the existing service registry
        ai_service = service_registry.ai_service
        
        # Determine schema format
        schema_format = None
        if step.output_schema:
            from .tasks import get_schema_object
            schema_format = get_schema_object(step.output_schema)
            
        log_kwargs = {
            "conversation_id": state.get("conversation_id"),
            "user_id": state.get("user_id"),
            "reasoning_step_id": step.id,
            "blueprint_id": step.blueprint_id,
            "parent_log_id": state.get("last_log_id"),
            "initial_log_id": None,
            "log_kind": "TRACE",
            "log_ids": []
        }

            
        def _map_role(m_type: str) -> str:
            if m_type == "human":
                return "user"
            if m_type == "ai":
                return "assistant"
            return m_type

        llm_result_message = None
        
        if tools:
            # 1. Create native dictionary schemas for the LLM
            tools_for_llm = []
            valid_tool_names = set()
            for t in tools:
                valid_tool_names.add(t.name)
                tool_dict = {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": json.loads(t.input_schema) if t.input_schema else {"type": "object", "properties": {}}
                    }
                }
                tools_for_llm.append(tool_dict)
                
            native_messages = [{"role": _map_role(m.type), "content": getattr(m, 'content', str(m))} for m in messages]
            
            # 2. Select strategy based on native tool support
            used_native_tools = ai_service.supports_native_tools(user=state.get("user"))
            if used_native_tools:
                # Native Tool Calling (OpenAI/Ollama)
                # Do not inject XML instructions; trust the API to return the tool array
                [raw_response] = ai_service.generate_response2(
                    native_messages, 
                    max_new_tokens=step.max_new_tokens,
                    tools=tools_for_llm,
                    log_kwargs=log_kwargs,
                    lora_adapter=step.lora_adapter
                )
                
                # ai_service.py has been updated to return the list of dicts directly
                if isinstance(raw_response, list):
                    result = raw_response
                elif isinstance(raw_response, dict):
                    result = [raw_response]
                else:
                    result = raw_response
            else:
                # Fallback: JSON-Schema Guided Generation via Outlines
                # Build a dynamic JSON Schema for the available tools
                tool_schemas = []
                for t in tools:
                    t_args = json.loads(t.input_schema) if t.input_schema else {"type": "object"}
                    tool_schemas.append({
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "const": t.name},
                            "args": t_args
                        },
                        "required": ["name", "args"],
                        "additionalProperties": False
                    })
                
                require_tool_after_failure = bool(
                    prev_feedback and not (state.get("scratch") or {}).get(f"_seen_tool_calls_{step_key}")
                )
                tool_calls_schema = {
                    "type": "object",
                    "properties": {
                        "tool_calls": {
                            "type": "array",
                            "minItems": 1 if require_tool_after_failure else 0,
                            "items": {
                                "anyOf": tool_schemas
                            }
                        }
                    },
                    "required": ["tool_calls"],
                    "additionalProperties": False
                }
                
                # We still provide tool descriptions in the prompt so the LLM understands semantics
                tool_instruction = "\n\n--- TOOL INSTRUCTIONS ---\n"
                tool_instruction += "You have access to the following tools:\n\n"
                for t in tools:
                    schema = json.loads(t.input_schema) if t.input_schema else {}
                    props = schema.get("properties", {})
                    param_desc = ", ".join(f'"{k}": "{v.get("description", v.get("type", "string"))}"' for k, v in props.items()) if props else ""
                    tool_instruction += f"Tool: {t.name}\n  Description: {t.description}\n"
                    if param_desc:
                        tool_instruction += f"  Parameters: {{{param_desc}}}\n"
                    tool_instruction += "\n"
                    
                if require_tool_after_failure:
                    tool_instruction += (
                        "You must respond with a JSON object containing a non-empty 'tool_calls' array. "
                        "Each item must specify 'name' and 'args'. Previous evaluation failed for missing context, "
                        "so invoke appropriate tool(s) now rather than returning an empty list."
                    )
                else:
                    tool_instruction += (
                        "You must respond with a JSON object containing a 'tool_calls' array. "
                        "Each item must specify 'name' and 'args'. When no further tool calls are needed, "
                        "respond with {\"tool_calls\": []}. Do not add any text before or after the JSON."
                    )
                
                if native_messages and native_messages[0]["role"] == "system":
                    native_messages[0]["content"] += tool_instruction
                
                raw_response = ai_service.generate_outline(
                    native_messages, 
                    response_schema=tool_calls_schema,
                    max_new_tokens=step.max_new_tokens,
                    log_kwargs=log_kwargs,
                    lora_adapter=step.lora_adapter
                )
                
                if isinstance(raw_response, list):
                    raw_response = raw_response[0]
                    
                # Since we used a raw JSON schema dict, Outlines returns a JSON string
                if isinstance(raw_response, str):
                    try:
                        parsed = json.loads(raw_response)
                        result = parsed.get("tool_calls", [])
                    except json.JSONDecodeError as e:
                        logger.error(f"Failed to parse tool calls json from outlines: {e} - Raw: {raw_response[:500]}")
                        result = raw_response
                elif isinstance(raw_response, dict):
                    if "error" in raw_response:
                        # generate_outline returned an error (e.g. connection refused)
                        # Propagate as an error dict so the step fails properly
                        result = raw_response
                    else:
                        result = raw_response.get("tool_calls", [])
                else:
                    result = raw_response
                    
            # 3. Validate tool names
            if isinstance(result, list) and len(result) > 0 and isinstance(result[0], dict) and "name" in result[0]:
                validated_result = []
                for tc in result:
                    if tc.get("name") in valid_tool_names:
                        validated_result.append(tc)
                    else:
                        logger.warning(f"LLM tried to call unauthorized/invented tool: {tc.get('name')}")
                        validated_result.append({"error": f"Tool '{tc.get('name')}' is not available."})
                result = validated_result
                if len(result) == 1 and "error" in result[0]:
                    result = result[0]  # Convert to error dict if only one failed call
            elif isinstance(result, list) and len(result) == 0:
                # Empty tool_calls list [] explicitly signals completion of tool gathering
                result = []
            elif used_native_tools and isinstance(result, str) and result.strip() and not result.lstrip().startswith("[Error"):
                # Native tool model returned plain assistant text instead of calling more tools
                pass
            elif isinstance(result, str):
                logger.warning(f"Step '{step.name}' failed to parse structured tool calls. Treating as failure.")
                result = {"error": "ToolCallMissing", "details": f"Model failed to produce valid tool calls. Raw output: {result[:500]}"}
        elif schema_format:
            result = ai_service.generate_outline(
                messages=[{"role": _map_role(m.type), "content": m.content} for m in messages],
                response_schema=schema_format,
                log_kwargs=log_kwargs,
                lora_adapter=step.lora_adapter
            )
            if isinstance(result, list):
                result = result[0]
        else:
            [raw_response] = ai_service.generate_response2(
                [{"role": _map_role(m.type), "content": m.content} for m in messages], 
                max_new_tokens=step.max_new_tokens,
                log_kwargs=log_kwargs,
                lora_adapter=step.lora_adapter
            )
            result = ai_service.clean_response(raw_response)
             # Handle action hooks if defined
        route_to = None
        scratch_updates = dict(state.get("scratch", {}))
        state_tree_updates = dict(state.get("state_tree") or {})
        additional_messages = []
        
        # Determine candidate conversational output for this step
        candidate_output = None
        if step.output_schema:
            candidate_output = step.output_schema.format_for_display(result)
        elif isinstance(result, str) and not (isinstance(result, dict) and "error" in result):
            candidate_output = result

        if llm_result_message and hasattr(llm_result_message, "tool_calls") and llm_result_message.tool_calls:
            formatted_output = json.dumps(llm_result_message.tool_calls, indent=4)
        elif hasattr(result, "model_dump_json"):
            formatted_output = result.model_dump_json(indent=4)
        elif hasattr(result, "json"):
            formatted_output = result.json(indent=4)
        else:
            formatted_output = str(result)
            
        monologue_entry = {
            "step_name": step.name,
            "output": formatted_output,
            "step_count": step_count,
            "system_prompt": sys_msg.content,
            "user_prompt": [{"role": _map_role(m.type), "content": m.content} for m in messages if m.type != "system"],
            "state_tree": state_tree_updates
        }
        
        # Parse result
        skip_duplicate_turn = False
        seen_calls_key = f"_seen_tool_calls_{step_key}"
        failed_calls_key = f"_seen_failed_calls_{step_key}"
        nudged_uncalled_key = f"_nudged_uncalled_{step_key}"
        if isinstance(result, dict) and "error" in result:
            logger.warning(f"Error in step {step.name}: {result['error']}")
            monologue_entry["failed"] = True
            monologue_entry["output"] = f"Generation error in step '{step.name}': {result.get('error', 'Unknown')}"
            route_to = "FAILURE" if "ToolCallMissing" in result.get('error', '') else "SELF" 
            # If generation fails parsing, ReAct loops back (SELF).
        elif isinstance(result, list) and len(result) == 0:
            route_to = "SUCCESS"
            skip_duplicate_turn = True
            monologue_entry["output"] = "No tool calls requested; advancing step."
        else:
            if getattr(result, "__class__", None).__name__ == "list" and len(result) > 0 and isinstance(result[0], dict) and "name" in result[0]:
                tool_results_str = []
                approved_tools_list = list(state.get("approved_tools", []))
                canonical_self_id = root_mapping[step.id]
                seen_calls = set(scratch_updates.get(seen_calls_key, []))
                failed_calls = set(scratch_updates.get(failed_calls_key, []))
                turn_sigs = [
                    f"{tc['name']}:{json.dumps(tc.get('args') or {}, sort_keys=True)}"
                    for tc in result
                ]
                if (
                    step.on_success_step_id is not None
                    and result
                    and seen_calls
                    and all(sig in seen_calls for sig in turn_sigs)
                ):
                    seen_tool_names = {sig.split(":", 1)[0] for sig in seen_calls}
                    uncalled_tools = [
                        t.name for t in tools
                        if t.name not in ("PAUSE_FOR_INPUT", "NO_TOOL")
                        and t.name not in seen_tool_names
                    ]
                    if uncalled_tools and not scratch_updates.get(nudged_uncalled_key):
                        logger.info(
                            "Step '%s' repeated %s while unused tools %s remain; nudging once.",
                            step.name,
                            [tc["name"] for tc in result],
                            uncalled_tools,
                        )
                        scratch_updates[nudged_uncalled_key] = True
                        route_to = "SELF"
                        msg = (
                            f"You already ran {', '.join(tc['name'] for tc in result)} with those exact arguments. "
                            f"Do NOT repeat it. Either call one of your unused tools ({', '.join(uncalled_tools)}) "
                            "or output an empty `tool_calls: []` list if no more tool calls are needed."
                        )
                        monologue_entry["output"] += f"\n{msg}"
                        additional_messages.append(HumanMessage(content=msg))
                        tool_results_str.append(msg)
                    else:
                        logger.info(
                            "Step '%s' repeated previously executed tool call(s) %s; advancing without re-running.",
                            step.name,
                            [tc["name"] for tc in result],
                        )
                        skip_duplicate_turn = True
                        route_to = "SUCCESS"
                        msg = (
                            f"Reused previously gathered results for {', '.join(tc['name'] for tc in result)}; "
                            "advancing step."
                        )
                        monologue_entry["output"] += f"\n{msg}"
                        tool_results_str.append(msg)
                    result_to_execute = []
                elif (
                    result
                    and failed_calls
                    and all(sig in failed_calls for sig in turn_sigs)
                ):
                    logger.warning(
                        "Step '%s' repeated identical failing tool call(s) %s; advancing without re-running.",
                        step.name,
                        [tc["name"] for tc in result],
                    )
                    skip_duplicate_turn = True
                    route_to = "SUCCESS" if step.on_success_step_id is not None else "FAILURE"
                    monologue_entry["failed"] = True
                    msg = (
                        f"Repeated identical failing tool call(s) for "
                        f"{', '.join(tc['name'] for tc in result)} without changes; advancing without re-running."
                    )
                    monologue_entry["output"] += f"\n{msg}"
                    tool_results_str.append(msg)
                    result_to_execute = []
                else:
                    result_to_execute = result

                auto_completed_task_this_turn = False
                admin_state_tools = {
                    "update_conversation_state",
                    "manage_dynamic_tools",
                    "promote_artifact",
                    "deprecate_tool",
                }
                for tool_call in result_to_execute:
                    if isinstance(tool_call, dict) and "error" in tool_call:
                        err_text = tool_call["error"]
                        tool_results_str.append(err_text)
                        additional_messages.append(HumanMessage(content=f"[Tool Error]: {err_text}"))
                        continue
                    tool_name = tool_call["name"]
                    tool_args = tool_call["args"]

                    try:
                        tool_def = ToolDefinition.objects.get(name=tool_name)
                        
                        # Task 6: Check Human-in-the-Loop authorization
                        call_sig = f"{tool_name}:{json.dumps(tool_args, sort_keys=True)}"
                        if tool_def.requires_approval and call_sig not in approved_tools_list and tool_name not in approved_tools_list:
                            logger.warning(f"Tool '{tool_name}' requires human approval before execution. Suspending graph.")
                            approval_payload = {
                                "tool_name": tool_name,
                                "tool_args": tool_args,
                                "tool_description": tool_def.description,
                                "step_id": step.id,
                                "step_name": step.name,
                                "call_signature": call_sig,
                                "thread_id": f"{state.get('conversation_id')}_{step.blueprint.name}",
                                "run_id": run_id
                            }
                            publish_blueprint_event(run_id, "approval_required", approval_payload)
                            
                            monologue_entry["output"] = f"⏸️ Tool '{tool_name}' requires human approval before execution. Graph suspended."
                            monologue_entry["tool_result"] = "Awaiting human authorization."
                            
                            early_memory = summary_remove_msgs + [AIMessage(content=str(result))]
                            return {
                                "working_memory": early_memory,
                                "route_to": "USER_INPUT_REQUIRED",
                                "resume_to": f"step_{canonical_self_id}_action",
                                "pending_approval": approval_payload,
                                "step_count": step_count,
                                "retries_remaining": retries_remaining,
                                "internal_monologue": [monologue_entry],
                                "scratch": scratch_updates,
                                "state_tree": state_tree_updates,
                                "token_budget_remaining": current_budget
                            }

                        hook_result = execute_tool(tool_def, state, params=tool_args)
                        call_failed = False

                        if isinstance(hook_result, dict):
                            wp = str(hook_result.get("working_prompt", ""))
                            if "route_to" in hook_result:
                                route_to = hook_result["route_to"]
                            if (
                                hook_result.get("route_to") == "FAILURE"
                                or "Sandbox Execution Failed" in wp
                                or "Refusing to execute empty" in wp
                            ):
                                call_failed = True
                            if "working_prompt" in hook_result:
                                msg = hook_result["working_prompt"]
                                additional_messages.append(HumanMessage(content=msg))
                                tool_results_str.append(msg)
                                if route_to == "SUCCESS":
                                    monologue_entry["output"] += f"\n{msg}"
                            if "current_chunk_index" in hook_result:
                                scratch_updates["current_chunk_index"] = hook_result["current_chunk_index"]
                            if "state_tree" in hook_result:
                                state_tree_updates.update(hook_result["state_tree"])
                        else:
                            res_str = str(hook_result)
                            tool_results_str.append(res_str)
                            res_lower = res_str.strip().lower()
                            failure_markers = (
                                "not found",
                                "could not find",
                                "could not be found",
                                "does not exist",
                                "cannot complete",
                                "cannot be completed",
                                "calculation failed",
                                "execution failed",
                                "analysis halted",
                                "aborted:",
                            )
                            tool_errored = (
                                res_lower.startswith("error")
                                or res_lower.startswith("failed")
                                or any(marker in res_lower for marker in failure_markers)
                            )
                            call_failed = bool(tool_errored)
                            
                            success_prefix = ""
                            if not tool_errored:
                                success_prefix = f"✅ THE TOOL '{tool_name}' EXECUTED SUCCESSFULLY.\n"
                                
                            additional_messages.append(
                                HumanMessage(content=f"[Tool '{tool_name}' Result]:\n{success_prefix}Output:\n{res_str}")
                            )

                            # Auto-ground genuine task execution (never admin/mutation tools or error messages)
                            if (
                                not tool_errored
                                and tool_name not in admin_state_tools
                                and not auto_completed_task_this_turn
                                and state_tree_updates
                                and "tasks" in state_tree_updates
                            ):
                                tasks_dict = dict(state_tree_updates["tasks"])
                                active_tid = state_tree_updates.get("active_task")
                                if active_tid and active_tid in tasks_dict:
                                    if isinstance(tasks_dict[active_tid], dict):
                                        clean_res = res_str[:1000].strip().replace("\n", " ")
                                        tasks_dict[active_tid]["resolution"] = f"{tool_name}: {clean_res}"
                                        tasks_dict[active_tid]["status"] = "COMPLETED"
                                        auto_completed_task_this_turn = True
                                        pending = [tid for tid, tinfo in tasks_dict.items() if isinstance(tinfo, dict) and tinfo.get("status") in ["PENDING", "pending"]]
                                        state_tree_updates["active_task"] = pending[0] if pending else None
                                        if state_tree_updates["active_task"] and isinstance(tasks_dict[state_tree_updates["active_task"]], dict):
                                            tasks_dict[state_tree_updates["active_task"]]["status"] = "IN_PROGRESS"
                                state_tree_updates["tasks"] = tasks_dict

                                if scratch_updates and "queue" in scratch_updates and isinstance(scratch_updates["queue"], list):
                                    queue_list = list(scratch_updates["queue"])
                                    if queue_list:
                                        queue_list.pop(0)
                                        scratch_updates["queue"] = queue_list

                        if step.on_success_step_id is not None:
                            sig_str = f"{tool_name}:{json.dumps(tool_args or {}, sort_keys=True)}"
                            if call_failed:
                                failed_calls.add(sig_str)
                                scratch_updates[failed_calls_key] = sorted(failed_calls)
                            else:
                                seen_calls.add(sig_str)
                                scratch_updates[seen_calls_key] = sorted(seen_calls)

                    except Exception as e:
                        logger.error(f"Error in tool {tool_name}: {e}")
                        if step.on_success_step_id is not None:
                            failed_calls.add(f"{tool_name}:{json.dumps(tool_args or {}, sort_keys=True)}")
                            scratch_updates[failed_calls_key] = sorted(failed_calls)
                        tool_results_str.append(f"Error in tool {tool_name}: {e}")
                        additional_messages.append(HumanMessage(content=f"[Tool '{tool_name}' Error]: {e}"))
                        route_to = "FAILURE"
                
                monologue_entry["tool_result"] = "\n".join(tool_results_str)
                if route_to is None:
                    route_to = "SELF"
                    additional_messages.append(
                        HumanMessage(
                            content=(
                                "Tool execution above completed. Do NOT repeat identical tool calls. "
                                "If the tool output already provides sufficient information or no new queries remain, "
                                "output an empty `tool_calls: []` list now to advance; otherwise run only genuinely new tool queries."
                            )
                        )
                    )
            else:
                route_to = "SUCCESS" 
                # Text output means we successfully generated an answer, subject to eval
                
        # Automatically merge any top-level Pydantic schema fields into scratch
        if hasattr(result, "model_dump") or hasattr(result, "dict"):
            try:
                schema_data = result.model_dump() if hasattr(result, "model_dump") else result.dict()
                scratch_updates.update(schema_data)
            except Exception as e:
                logger.warning(f"Failed to merge Pydantic result into scratch: {e}")

            from .actions import SCHEMA_ACTION_HANDLERS
            from .governance import is_schema_action_permitted
            schema_cls_name = result.__class__.__name__
            if schema_cls_name in SCHEMA_ACTION_HANDLERS:
                schema_ok, schema_reason = is_schema_action_permitted(schema_cls_name, user)
                if not schema_ok:
                    logger.warning(f"Blocked schema action handler '{schema_cls_name}': {schema_reason}")
                    additional_messages.append(
                        HumanMessage(content=f"[SYSTEM GOVERNANCE BLOCK]: Governance violation: {schema_reason}")
                    )
                    route_to = "END"
                else:
                    try:
                        handler = SCHEMA_ACTION_HANDLERS[schema_cls_name]
                        action_state = {
                            "working_prompt": "",
                            "conversation_id": state.get("conversation_id"),
                            "user_id": state.get("user_id"),
                            "scratch": scratch_updates,
                            "state_tree": state_tree_updates,
                            "route_to": route_to
                        }
                        handled_res = handler(action_state, result)
                        if handled_res.get("working_prompt"):
                            additional_messages.append(HumanMessage(content=handled_res["working_prompt"]))
                        if handled_res.get("route_to"):
                            route_to = handled_res["route_to"]
                        if handled_res.get("state_tree"):
                            state_tree_updates = handled_res["state_tree"]
                    except Exception as e:
                        logger.error(f"Error running schema action handler for {schema_cls_name}: {e}")

        # Refresh state_tree in monologue entry
        monologue_entry["state_tree"] = state_tree_updates

        # Only retain per-step seen tool calls while looping within the same step via SELF
        if route_to != "SELF":
            scratch_updates.pop(seen_calls_key, None)
            scratch_updates.pop(failed_calls_key, None)
            scratch_updates.pop(nudged_uncalled_key, None)

        # Collapse consecutive HumanMessage tool feedback entries into a single turn for strict chat templates
        if additional_messages:
            collapsed_messages = []
            for m in additional_messages:
                if collapsed_messages and isinstance(m, HumanMessage) and isinstance(collapsed_messages[-1], HumanMessage):
                    collapsed_messages[-1] = HumanMessage(content=f"{collapsed_messages[-1].content}\n\n{m.content}")
                else:
                    collapsed_messages.append(m)
            additional_messages = collapsed_messages
                
        # Update state
        if skip_duplicate_turn:
            new_messages = []
        else:
            assistant_content = (
                json.dumps({"tool_calls": result})
                if isinstance(result, list) and result and isinstance(result[0], dict) and "name" in result[0]
                else str(result)
            )
            new_messages = [AIMessage(content=assistant_content)] + additional_messages
        final_memory = summary_remove_msgs + new_messages
        
        new_words = sum(len(str(getattr(m, 'content', '')).split()) for m in new_messages)
        new_tokens = int(new_words * 1.3)
        final_budget = max(0, current_budget - new_tokens)
        
        # Telemetry: Update the PromptResponseLog with the step's final status
        if log_kwargs.get("log_ids"):
            from llm_api.models import PromptResponseLog
            for log_id in log_kwargs["log_ids"]:
                try:
                    log = PromptResponseLog.objects.get(id=log_id)
                    log.step_status = route_to
                    log.save(update_fields=['step_status'])
                    monologue_entry["model_name"] = log.model_name
                except Exception as e:
                    logger.warning(f"Failed to update step_status telemetry for log {log_id}: {e}")
        
        # Fallback: if no log_ids were populated, query SystemConfiguration directly
        if "model_name" not in monologue_entry:
            try:
                from llm_api.models import SystemConfiguration
                config = SystemConfiguration.get_solo()
                if config:
                    if config.hosting_backend == 'vllm' and config.active_vllm_model:
                        monologue_entry["model_name"] = config.active_vllm_model.name
                    elif config.hosting_backend == 'ollama' and config.active_ollama_model:
                        monologue_entry["model_name"] = config.active_ollama_model.name
                    elif config.hosting_backend == 'pytorch' and config.active_local_model:
                        monologue_entry["model_name"] = config.active_local_model.name
            except Exception:
                pass
        
        publish_blueprint_event(run_id, "step_completed", {
            "step_id": step.id,
            "step_name": step.name,
            "step_count": step_count,
            "output": monologue_entry.get("output", ""),
            "route_to": route_to
        })
        
        action_ret = {
            "working_memory": final_memory,  # Reducer will append or overwrite
            "route_to": route_to,
            "resume_to": None,
            "step_count": step_count,
            "retries_remaining": retries_remaining,
            "internal_monologue": [monologue_entry],
            "scratch": scratch_updates,
            "evaluator_feedback": None,
            "token_budget_remaining": final_budget
        }
        if candidate_output is not None:
            action_ret["final_output"] = candidate_output
        if log_kwargs.get("log_ids"):
            action_ret["last_log_id"] = str(log_kwargs["log_ids"][-1])
            action_ret["initial_log_id"] = None
        if state_tree_updates:
            action_ret["state_tree"] = state_tree_updates
        return action_ret

        
    return action_node


from pydantic import BaseModel, Field


class EvaluationStepResult(BaseModel):
    reasoning: str = Field(description="Reasoning for the evaluation result.")
    passed: bool = Field(description="True if the evaluation criteria is met, False otherwise.")


def _make_eval_node(step: ReasoningStep, root_mapping: Dict[int, int]):
    """
    Creates an evaluation node function closure for a given ReasoningStep.
    """
    def eval_node(state: AgentState) -> dict:
        route_to = state.get("route_to")
        resume_to = state.get("resume_to")
        
        # 1. Do not evaluate if the graph is halting or awaiting input
        if route_to in ("END", "USER_INPUT_REQUIRED"):
            return {}
            
        # 2. Do not evaluate if this was a sub-blueprint (it handles its own success/failure)
        if step.sub_blueprint_id:
            return _intercept_failure(route_to, resume_to, state, step, root_mapping)
            
        # 3. WS32: Evaluate criteria whenever the step executed its action cleanly (including [] tool completion).
        should_evaluate = bool(step.evaluation_criteria) and route_to in ("SELF", "SUCCESS", None)
        
        if should_evaluate:
            from llm_api.apps import service_registry
            ai_service = service_registry.ai_service

            EvaluationResult = EvaluationStepResult
            
            import copy
            messages = []
            for m in state.get("working_memory", []):
                m_copy = copy.copy(m)
                if m_copy.type == "human" and hasattr(m_copy, "content") and "Working Context (Prior Blueprint Conclusions):" in str(m_copy.content):
                    m_copy.content = str(m_copy.content).split("Working Context (Prior Blueprint Conclusions):")[0].strip()
                messages.append(m_copy)
                
            eval_prompt = (
                f"Evaluate the conversation state and the latest assistant response (and tool execution result if any) "
                f"against the following criteria: {step.evaluation_criteria}\n"
                f"DO NOT copy past evaluation results; evaluate the current turn (the latest user message, tool execution "
                f"results, and current assistant response) strictly against the criteria above."
            )
            if getattr(step, "include_state_tree", True):
                try:
                    from llm_api.models import Conversation
                    from llm_api.state_tree import format_focal_state_tree
                    active_tree = state.get("state_tree")
                    if not active_tree and state.get("conversation_id"):
                        conv = Conversation.objects.filter(id=state["conversation_id"]).first()
                        active_tree = conv.state_tree if conv else None
                    if active_tree:
                        formatted_tree = format_focal_state_tree(active_tree) or _format_state_tree(active_tree)
                        if formatted_tree:
                            eval_prompt += f"\n\n{formatted_tree}"
                except Exception:
                    pass

            eval_sys = SystemMessage(content=eval_prompt)
            eval_messages = [eval_sys] + messages
            
            def _map_role(m_type: str) -> str:
                if m_type == "human": return "user"
                if m_type == "ai": return "assistant"
                return m_type
                
            try:
                eval_result = ai_service.generate_outline(
                    messages=[{"role": _map_role(m.type), "content": getattr(m, 'content', str(m))} for m in eval_messages],
                    response_schema=EvaluationResult,
                    log_kwargs={
                        "conversation_id": state.get("conversation_id"),
                        "user_id": state.get("user_id"),
                        "reasoning_step_id": step.id,
                        "blueprint_id": step.blueprint_id,
                        "parent_log_id": state.get("last_log_id"),
                        "log_kind": "TRACE",
                    }

                )
                if isinstance(eval_result, list):
                    eval_result = eval_result[0]
                    
                evaluation_passed = eval_result.passed
                logger.info(f"Evaluation for '{step.name}': passed={evaluation_passed}, reasoning={eval_result.reasoning}")
                
                # Update route based on explicit evaluation
                route_to = "SUCCESS" if evaluation_passed else "FAILURE"
                
                # Append the evaluator's reasoning to the monologue
                if state.get("internal_monologue"):
                    last_entry = dict(state["internal_monologue"][-1])
                    last_entry["evaluator_reasoning"] = eval_result.reasoning
                    return _intercept_failure(route_to, resume_to, state, step, root_mapping, updated_monologue=last_entry, evaluator_feedback=eval_result.reasoning)
                    
            except Exception as e:
                logger.error(f"Evaluation failed for '{step.name}': {e}")
                route_to = "FAILURE" # Default to false if evaluation fails
                
        return _intercept_failure(route_to, resume_to, state, step, root_mapping)

    def _intercept_failure(route_to, resume_to, state, step, root_mapping, updated_monologue=None, evaluator_feedback=None):
        # Intercept FAILURE if it loops back to itself, change to USER_INPUT_REQUIRED unless autonomous
        if route_to == "FAILURE" and step.on_failure_step and root_mapping.get(step.on_failure_step.id) == root_mapping.get(step.id):
            if not step.blueprint.is_autonomous:
                route_to = "USER_INPUT_REQUIRED"
                resume_to = f"step_{root_mapping.get(step.id)}_action"
        
        updates = {
            "route_to": route_to,
            "resume_to": resume_to,
            "evaluator_feedback": evaluator_feedback if route_to == "FAILURE" else None,
        }
        if updated_monologue:
            eval_entry = {
                "step_name": f"{step.name} (Evaluation)",
                "output": f"Evaluation Result: {route_to}\nReasoning: {updated_monologue.get('evaluator_reasoning', '')}",
                "failed": route_to == "FAILURE",
                "step_count": state.get("step_count", 0)
            }
            updates["internal_monologue"] = [eval_entry]
            
        return updates

    return eval_node


def _make_router(step: ReasoningStep, root_mapping: Dict[int, int]):
    """
    Creates a router function for conditional edges based on state["route_to"].
    """
    def router(state: AgentState) -> List[str] | str:
        route = state.get("route_to")
        
        canonical_self_id = root_mapping[step.id]
        
        if route == "SELF":
            return f"step_{canonical_self_id}_action"
            
        elif route == "USER_INPUT_REQUIRED":
            return "interrupt_node"
            
        elif route == "SUCCESS":
            # Handle Fan-Out
            parallel_targets = step.parallel_steps.all()
            if parallel_targets.exists():
                return [Send(f"step_{root_mapping[p.id]}_action", state) for p in parallel_targets if p.id in root_mapping]
                
            try:
                target_id = step.on_success_step_id
                if target_id and target_id in root_mapping:
                    return f"step_{root_mapping[target_id]}_action"
            except Exception:
                pass
            return END
            
        elif route == "FAILURE":
            try:
                target_id = step.on_failure_step_id
                if target_id and target_id in root_mapping:
                    return f"step_{root_mapping[target_id]}_action"
            except Exception:
                pass
            return END
            
        # Default fallback
        return END
        
    return router


def compile_graph_from_blueprint(blueprint: CognitiveBlueprint) -> CompiledStateGraph:
    """
    Reads Django models and emits a LangGraph StateGraph.
    """
    resolved, root_mapping = resolve_active_steps(blueprint)
    steps = resolved  # {canonical_id: selected_variant}
    if not steps:
        raise ValueError(f"Blueprint {blueprint.name} has no steps.")
        
    builder = StateGraph(AgentState)
    
    # Add nodes
    for canonical_id, step in steps.items():
        action_node_name = f"step_{canonical_id}_action"
        eval_node_name = f"step_{canonical_id}_eval"
        
        builder.add_node(action_node_name, _make_action_node(step, root_mapping))
        builder.add_node(eval_node_name, _make_eval_node(step, root_mapping))
        
        # Unconditional edge from action to eval
        builder.add_edge(action_node_name, eval_node_name)
        
    # Add dummy interrupt node
    def interrupt_node_func(state: AgentState) -> dict:
        # When graph resumes, we route to wherever resume_to pointed.
        return {"route_to": state.get("resume_to")}
        
    builder.add_node("interrupt_node", interrupt_node_func)
    
    # Set entry point
    start_step = blueprint.steps.filter(is_start_node=True).first()
    if not start_step:
        # Fallback to the first created step
        start_step = blueprint.steps.order_by('id').first()
        
    start_canonical_id = root_mapping[start_step.id]
    builder.set_entry_point(f"step_{start_canonical_id}_action")
    
    # Add edges
    for canonical_id, step in steps.items():
        eval_node_name = f"step_{canonical_id}_eval"
        
        # Router is attached to the eval node
        builder.add_conditional_edges(
            eval_node_name,
            _make_router(step, root_mapping),
        )
        
    builder.add_conditional_edges(
        "interrupt_node",
        lambda state: state.get("route_to") or END
    )
        
    # Compile with Django Checkpointer
    checkpointer = DjangoCheckpointer()
    graph = builder.compile(checkpointer=checkpointer, interrupt_before=["interrupt_node"])
    return graph

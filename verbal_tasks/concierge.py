"""
CPU MiniModel Concierge & Interactive GPU Preemption helpers (WS54 Phase 4).

When an interactive user sends a prompt requiring a LocalAIModel `M_req` and every
capable online GPU node is currently running a batch for a different model `M_busy`,
this module detects the contention in milliseconds from PostgreSQL and coordinates
three user-selected outcomes:
  1. `quick_answer`: Answer immediately on the CPU Mini-Model (`llama.cpp`), leaving GPU batch intact.
  2. `preempt`: Enqueue with `urgency=INTERACTIVE, preempt_batch=True` (swap after current item).
  3. `queue_later`: Enqueue with `urgency=BATCH` and unlock the chat so the user can keep moving.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from llm_api.models import LocalAIModel, PromptResponseLog, SystemConfiguration
from verbal_tasks.cluster import enqueue_targeted_task
from verbal_tasks.models import (
    ComputeNode,
    ComputeNodeStatus,
    TaskRecord,
    TaskRecordStatus,
    TaskUrgency,
)
from verbal_tasks.postgres_events import clear_runtime_flag, get_runtime_flag, set_runtime_flag

logger = logging.getLogger(__name__)

CONCIERGE_FLAG_TTL_SECONDS = 1800


@dataclass(frozen=True)
class GPUContentionStatus:
    is_contended: bool
    requested_model_id: int | None = None
    requested_model_name: str = ""
    busy_node_ids: list[str] = field(default_factory=list)
    busy_model_name: str = ""
    busy_batch_remaining: int = 0
    has_mini_model: bool = False


def get_concierge_flag_key(log_id: str) -> str:
    return f"ws54_concierge_pending_{log_id}"


def save_pending_concierge_request(log_id: str, payload: dict[str, Any]) -> None:
    set_runtime_flag(
        get_concierge_flag_key(str(log_id)),
        json.dumps(payload),
        ttl=CONCIERGE_FLAG_TTL_SECONDS,
    )


def load_pending_concierge_request(log_id: str) -> dict[str, Any] | None:
    raw = get_runtime_flag(get_concierge_flag_key(str(log_id)))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def clear_pending_concierge_request(log_id: str) -> None:
    clear_runtime_flag(get_concierge_flag_key(str(log_id)))


def detect_gpu_contention(requested_model: LocalAIModel | None = None) -> GPUContentionStatus:
    """
    Fast, zero-blocking PostgreSQL check determining whether every capable ONLINE
    GPU node is currently occupied by a batch for a different LocalAIModel.
    """
    target = requested_model
    cfg = None
    if target is None:
        try:
            cfg = SystemConfiguration.get_solo()
            if cfg and cfg.hosting_backend == SystemConfiguration.HostingBackend.PYTORCH:
                target = cfg.active_local_model
        except Exception:
            target = None

    if target is None:
        return GPUContentionStatus(is_contended=False)

    online_gpus = list(
        ComputeNode.objects.filter(
            status=ComputeNodeStatus.ONLINE,
            cuda_available=True,
        ).select_related("active_model")
    )
    if not online_gpus:
        return GPUContentionStatus(is_contended=False)

    capable_gpus = [n for n in online_gpus if n.can_run_model(target)]
    if not capable_gpus:
        return GPUContentionStatus(is_contended=False)

    has_mini = any(n.has_mini_model for n in online_gpus) or bool(
        cfg and getattr(cfg, "active_mini_model_id", None)
    )

    # If any capable GPU already has `target` loaded or is idle, no contention!
    busy_nodes: list[ComputeNode] = []
    busy_model_ids: set[int] = set()
    for node in capable_gpus:
        if node.active_model_id == target.pk:
            return GPUContentionStatus(
                is_contended=False,
                requested_model_id=target.pk,
                requested_model_name=target.name,
                has_mini_model=has_mini,
            )
        if node.active_model_id is None:
            has_running = TaskRecord.objects.filter(
                status=TaskRecordStatus.RUNNING,
                assigned_node=node,
            ).exists()
            if not has_running:
                return GPUContentionStatus(
                    is_contended=False,
                    requested_model_id=target.pk,
                    requested_model_name=target.name,
                    has_mini_model=has_mini,
                )
        else:
            busy_nodes.append(node)
            busy_model_ids.add(node.active_model_id)

    if not busy_model_ids:
        return GPUContentionStatus(is_contended=False)

    remaining = TaskRecord.objects.filter(
        status__in=[TaskRecordStatus.RUNNING, TaskRecordStatus.READY],
        target_model_id__in=busy_model_ids,
    ).count()

    if remaining <= 0:
        return GPUContentionStatus(
            is_contended=False,
            requested_model_id=target.pk,
            requested_model_name=target.name,
            has_mini_model=has_mini,
        )

    busy_model_name = (
        busy_nodes[0].active_model.name
        if busy_nodes and busy_nodes[0].active_model
        else "another model"
    )
    return GPUContentionStatus(
        is_contended=True,
        requested_model_id=target.pk,
        requested_model_name=target.name,
        busy_node_ids=[n.node_id for n in busy_nodes],
        busy_model_name=busy_model_name,
        busy_batch_remaining=remaining,
        has_mini_model=has_mini,
    )


def generate_mini_model_text(
    messages: list[dict[str, str]],
    *,
    max_tokens: int = 256,
    timeout_seconds: float = 8.0,
) -> str | None:
    """
    Invokes the local CPU Mini-Model (llama.cpp) for fast concierge advisories or
    quick answers. Returns None cleanly if llama.cpp is offline.
    """
    try:
        from llm_api import llamacpp_client
        if not llamacpp_client.is_server_online():
            return None
        return llamacpp_client.chat_completion(
            messages=messages,
            max_tokens=max_tokens,
            timeout=timeout_seconds,
        )
    except Exception as exc:
        logger.debug(f"CPU Mini-Model invocation unavailable: {exc}")
        return None


def build_concierge_advisory(status: GPUContentionStatus, user_prompt: str) -> str:
    """
    Produces a brief, friendly status advisory explaining GPU batch contention,
    using the CPU Mini-Model when online and falling back deterministically.
    """
    nodes_str = ", ".join(status.busy_node_ids) or "GPU"
    deterministic = (
        f"The GPU ({nodes_str}) is currently running **{status.busy_model_name}** "
        f"with **{status.busy_batch_remaining}** active/queued batch task(s). "
        f"Your message needs **{status.requested_model_name}**. "
        "Choose whether to get a quick CPU Mini-Model answer now, interrupt the batch after the current item, "
        "or queue this for later while you keep working."
    )
    if not status.has_mini_model:
        return deterministic

    mini_messages = [
        {
            "role": "system",
            "content": (
                "You are a concise cluster concierge. In 1-2 short sentences, let the user know "
                f"that the GPU ({nodes_str}) is currently busy running {status.busy_model_name} "
                f"({status.busy_batch_remaining} batch item(s) remaining) while their request needs "
                f"{status.requested_model_name}, and invite them to pick one of the three buttons below."
            ),
        },
        {"role": "user", "content": user_prompt[:300]},
    ]
    reply = generate_mini_model_text(mini_messages, max_tokens=120, timeout_seconds=4.0)
    return reply.strip() if reply and reply.strip() else deterministic


def dispatch_concierge_choice(
    choice: str,
    *,
    log: PromptResponseLog,
    pending: dict[str, Any],
) -> dict[str, Any]:
    """
    Executes the user's chosen preemption action (`quick_answer`, `preempt`, or `queue_later`).
    """
    from llm_api.tasks import task_generate_response

    messages = pending.get("messages") or []
    max_new_tokens = int(pending.get("max_new_tokens", 1500))
    user_id = pending.get("user_id")
    parent_log_id = pending.get("parent_log_id")
    conversation_id = pending.get("conversation_id")
    rag_selections = pending.get("rag_selections") or []
    requested_model_id = pending.get("requested_model_id")
    requested_model = (
        LocalAIModel.objects.filter(pk=requested_model_id).first()
        if requested_model_id
        else None
    )

    if choice == "quick_answer":
        reply = generate_mini_model_text(messages, max_tokens=min(max_new_tokens, 512), timeout_seconds=20.0)
        if not reply:
            reply = (
                "*CPU Mini-Model is currently unavailable. Please choose 'Interrupt Batch' "
                "or 'Queue for Later' instead.*"
            )
        log.generated_response = reply
        log.save(update_fields=["generated_response"])
        clear_pending_concierge_request(str(log.id))
        return {"mode": "quick_answer", "response_text": reply}

    if choice not in ("preempt", "queue_later"):
        raise ValueError(f"Unsupported concierge choice: {choice!r}")

    run_id = str(uuid4())
    is_preempt = choice == "preempt"
    urgency = TaskUrgency.INTERACTIVE if is_preempt else TaskUrgency.BATCH

    task_rec = enqueue_targeted_task(
        task_generate_response,
        target_model=requested_model,
        urgency=urgency,
        preempt_batch=is_preempt,
        messages=messages,
        max_new_tokens=max_new_tokens,
        user_id=user_id,
        run_id=run_id,
        log_id=str(log.id),
        parent_log_id=parent_log_id,
        conversation_id=conversation_id,
        rag_selections=rag_selections,
    )
    clear_pending_concierge_request(str(log.id))

    if not is_preempt:
        model_label = requested_model.name if requested_model else "the target model"
        log.generated_response = (
            f"*Queued for later on **{model_label}** (Task `{task_rec.id[:8]}`). "
            "You can continue the conversation in the interim—this turn will populate automatically when ready.*"
        )
        log.save(update_fields=["generated_response"])
        return {"mode": "queue_later", "task_id": task_rec.id, "run_id": run_id}

    return {"mode": "preempt", "task_id": task_rec.id, "run_id": run_id}

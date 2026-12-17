"""
Principal Batch Planner for WS54 model-affinity scheduling.

Unifies 1-GPU anti-thrash batch switching (e.g. a lone 16 GB VRAM laptop) and
N-GPU automatic specialization (e.g. an A40 VM fleet) behind one pure planner
loop guarded by a PostgreSQL advisory lock.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.conf import settings
from django.db import connection, models, transaction
from django.utils import timezone

from verbal_tasks.models import (
    ComputeNode,
    ComputeNodeStatus,
    TaskRecord,
    TaskRecordStatus,
    TaskUrgency,
)

logger = logging.getLogger(__name__)

PLANNER_ADVISORY_LOCK_KEY = 7854001
DEFAULT_DWELL_SECONDS = 180
DEFAULT_MIN_BATCH_SIZE = 3
DEFAULT_MAX_WAIT_SECONDS = 600
DEFAULT_IDLE_COOLDOWN_SECONDS = 60


@dataclass(frozen=True)
class ModelDemand:
    model_id: int
    model: Any
    ready_count: int
    oldest_enqueued_at: datetime
    has_preempt: bool
    has_interactive: bool
    max_priority: int

    def sort_key(self, now: datetime) -> tuple:
        age_seconds = max(0.0, (now - self.oldest_enqueued_at).total_seconds())
        return (
            1 if self.has_preempt else 0,
            1 if self.has_interactive else 0,
            self.max_priority,
            self.ready_count,
            age_seconds,
        )


def _collect_ready_demand(now: datetime) -> dict[int, ModelDemand]:
    """Aggregates due READY tasks by target_model_id."""
    ready_tasks = (
        TaskRecord.objects.select_related("target_model")
        .filter(
            status=TaskRecordStatus.READY,
            target_model__isnull=False,
        )
        .filter(models.Q(run_after__isnull=True) | models.Q(run_after__lte=now))
    )

    grouped: dict[int, list[TaskRecord]] = {}
    for rec in ready_tasks:
        grouped.setdefault(rec.target_model_id, []).append(rec)

    demand: dict[int, ModelDemand] = {}
    for model_id, recs in grouped.items():
        demand[model_id] = ModelDemand(
            model_id=model_id,
            model=recs[0].target_model,
            ready_count=len(recs),
            oldest_enqueued_at=min(r.enqueued_at for r in recs),
            has_preempt=any(r.urgency == TaskUrgency.INTERACTIVE and r.preempt_batch for r in recs),
            has_interactive=any(r.urgency == TaskUrgency.INTERACTIVE for r in recs),
            max_priority=max(r.priority for r in recs),
        )
    return demand


def _running_model_ids() -> set[int]:
    return set(
        TaskRecord.objects.filter(
            status=TaskRecordStatus.RUNNING,
            target_model__isnull=False,
        ).values_list("target_model_id", flat=True)
    )


def _node_eligible_demands(
    node: ComputeNode,
    cached_ids: set[int],
    demands: dict[int, ModelDemand],
    now: datetime,
) -> list[ModelDemand]:
    eligible = [
        d for mid, d in demands.items()
        if mid in cached_ids and node.can_run_model(d.model)
    ]
    eligible.sort(key=lambda d: d.sort_key(now), reverse=True)
    return eligible


def _should_switch_busy_node(
    node: ComputeNode,
    candidate: ModelDemand,
    *,
    dwell_seconds: int,
    min_batch_size: int,
    max_wait_seconds: int,
    now: datetime,
) -> bool:
    """Determines whether a node with active READY work on its current model should switch."""
    if candidate.has_preempt:
        return True

    loaded_at = node.model_loaded_at
    if loaded_at is not None:
        dwelled = (now - loaded_at).total_seconds()
        if dwelled < dwell_seconds:
            return False

    wait_age = (now - candidate.oldest_enqueued_at).total_seconds()
    return candidate.ready_count >= min_batch_size or wait_age >= max_wait_seconds


def plan_model_assignments(
    *,
    dwell_seconds: int | None = None,
    min_batch_size: int | None = None,
    max_wait_seconds: int | None = None,
    idle_cooldown_seconds: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """
    Computes and persists `ComputeNode.desired_model` assignments across all ONLINE nodes.

    - 1-GPU scarcity: stays warm on `active_model` until drained, preempted, or past dwell
      time with sufficient batch depth / starvation wait on another cached model.
    - N-GPU abundance: keeps sticky nodes warm while assigning idle/available nodes to
      unserved models for automatic specialization.
    - Reports `unservable_models` for READY demand that no ONLINE node can currently host.
    """
    ts = now or timezone.now()
    dwell = (
        dwell_seconds
        if dwell_seconds is not None
        else int(getattr(settings, "MODEL_BATCH_DWELL_SECONDS", DEFAULT_DWELL_SECONDS))
    )
    min_batch = (
        min_batch_size
        if min_batch_size is not None
        else int(getattr(settings, "MODEL_BATCH_MIN_SIZE", DEFAULT_MIN_BATCH_SIZE))
    )
    max_wait = (
        max_wait_seconds
        if max_wait_seconds is not None
        else int(getattr(settings, "MODEL_MAX_WAIT_SECONDS", DEFAULT_MAX_WAIT_SECONDS))
    )
    idle_cooldown = (
        idle_cooldown_seconds
        if idle_cooldown_seconds is not None
        else int(getattr(settings, "NODE_IDLE_REASSIGN_COOLDOWN_SECONDS", DEFAULT_IDLE_COOLDOWN_SECONDS))
    )

    demands = _collect_ready_demand(ts)
    if not demands:
        return {"assignments": {}, "switched": [], "unservable_models": []}

    running_models = _running_model_ids()
    online_nodes = list(
        ComputeNode.objects.filter(status=ComputeNodeStatus.ONLINE)
        .prefetch_related("cached_models")
        .order_by("-cuda_available", "-total_vram_mb", "-available_ram_mb", "node_id")
    )

    node_cached: dict[str, set[int]] = {
        n.node_id: set(n.cached_models.values_list("pk", flat=True))
        for n in online_nodes
    }

    served_models: set[int] = set()
    assignments: dict[str, int | None] = {}
    switched: list[tuple[str, int | None, int | None]] = []

    # Pass 1: Keep busy nodes sticky on their active_model unless preempted or past dwell
    unassigned_nodes: list[ComputeNode] = []
    for node in online_nodes:
        active_id = node.active_model_id
        active_has_work = active_id is not None and (
            active_id in demands or active_id in running_models
        )
        if active_has_work:
            eligible = _node_eligible_demands(node, node_cached[node.node_id], demands, ts)
            alt_candidates = [
                d for d in eligible
                if d.model_id != active_id and d.model_id not in served_models
            ]
            chosen_id = active_id
            for cand in alt_candidates:
                if _should_switch_busy_node(
                    node,
                    cand,
                    dwell_seconds=dwell,
                    min_batch_size=min_batch,
                    max_wait_seconds=max_wait,
                    now=ts,
                ):
                    chosen_id = cand.model_id
                    break
            assignments[node.node_id] = chosen_id
            served_models.add(chosen_id)
        else:
            unassigned_nodes.append(node)

    # Pass 2: Assign idle/unloaded nodes to unserved demand first (specialization),
    # then to highest-priority eligible demand if idle past cooldown.
    for node in unassigned_nodes:
        eligible = _node_eligible_demands(node, node_cached[node.node_id], demands, ts)
        unserved = [d for d in eligible if d.model_id not in served_models]

        chosen_id: int | None = node.desired_model_id or node.active_model_id
        if unserved:
            chosen_id = unserved[0].model_id
        elif eligible:
            # All queued models already have at least one node assigned; respect idle cooldown
            loaded_at = node.model_loaded_at
            past_cooldown = loaded_at is None or (ts - loaded_at).total_seconds() >= idle_cooldown
            if past_cooldown or node.active_model_id is None:
                chosen_id = eligible[0].model_id

        assignments[node.node_id] = chosen_id
        if chosen_id is not None:
            served_models.add(chosen_id)

    # Persist desired_model updates
    for node in online_nodes:
        new_desired = assignments.get(node.node_id)
        if new_desired is not None and node.desired_model_id != new_desired:
            old_desired = node.desired_model_id
            node.desired_model_id = new_desired
            node.save(update_fields=["desired_model"])
            switched.append((node.node_id, old_desired, new_desired))

    unservable = sorted(mid for mid in demands if mid not in served_models)
    return {
        "assignments": assignments,
        "switched": switched,
        "unservable_models": unservable,
    }


def run_principal_planner_tick(**kwargs: Any) -> dict[str, Any] | None:
    """
    Runs `plan_model_assignments` under a PostgreSQL transaction-level advisory lock
    so concurrent schedulers across peer nodes never double-plan.
    """
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_xact_lock(%s)",
                    [PLANNER_ADVISORY_LOCK_KEY],
                )
                row = cursor.fetchone()
                if not row or not row[0]:
                    return None
        return plan_model_assignments(**kwargs)

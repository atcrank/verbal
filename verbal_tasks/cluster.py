"""
Cluster coordination primitives for distributed hosting and model-affinity claiming (WS54).

Single-install deployments operate as the degenerate N = 1 case with one auto-registered
principal ComputeNode.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
from datetime import datetime, timedelta
from typing import Any

import psutil
from django.conf import settings
from django.db import models, transaction
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone

from verbal_tasks.models import (
    ComputeNode,
    ComputeNodeStatus,
    TaskRecord,
    TaskRecordStatus,
    TaskUrgency,
)

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15
DEFAULT_NODE_TIMEOUT_SECONDS = 45
DEFAULT_LEASE_SECONDS = 60
LEGACY_STALE_TASK_MINUTES = 15


def get_local_node_id() -> str:
    """Returns a stable, URL-safe identifier for the current host."""
    raw = (
        os.environ.get("REASON_NODE_ID")
        or getattr(settings, "REASON_NODE_ID", None)
        or socket.gethostname()
        or "local-node"
    )
    sanitized = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-").lower()
    return (sanitized or "local-node")[:64]


def detect_worker_hardware_profile() -> Any:
    """
    Zero-VRAM host hardware snapshot safe for worker/scheduler processes (Invariant 4).
    Uses psutil for CPU/RAM and nvidia-smi (never torch.cuda) for GPU VRAM telemetry.
    """
    from llm_api.hardware import GPUDeviceInfo, HardwareProfile, HostCPUInfo

    vm = psutil.virtual_memory()
    host_cpu = HostCPUInfo(
        physical_cores=psutil.cpu_count(logical=False) or 1,
        total_threads=psutil.cpu_count(logical=True) or 1,
        total_ram_mb=round(vm.total / (1024.0 * 1024.0), 2),
        available_ram_mb=round(vm.available / (1024.0 * 1024.0), 2),
    )

    devices: list[GPUDeviceInfo] = []
    if shutil.which("nvidia-smi"):
        try:
            proc = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,memory.free,memory.used",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                for idx, line in enumerate(proc.stdout.strip().splitlines()):
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) < 4:
                        continue
                    total_mb = float(parts[1])
                    free_mb = float(parts[2])
                    used_mb = float(parts[3])
                    devices.append(
                        GPUDeviceInfo(
                            index=idx,
                            name=parts[0],
                            total_vram_mb=total_mb,
                            free_vram_mb=free_mb,
                            used_vram_mb=used_mb,
                            compute_capability=(0, 0),
                            supports_bf16=False,
                            supports_fp16=True,
                            supports_flash_attention=False,
                        )
                    )
        except Exception as exc:
            logger.debug(f"Zero-VRAM nvidia-smi probe skipped: {exc}")

    return HardwareProfile(
        cuda_available=bool(devices),
        devices=devices,
        primary_device=devices[0] if devices else None,
        host_cpu=host_cpu,
    )


def _extract_hardware_fields(hardware_profile: Any | None) -> dict[str, Any]:
    """Maps a HardwareProfile dataclass into ComputeNode field values."""
    if hardware_profile is None:
        return {}
    primary = getattr(hardware_profile, "primary_device", None)
    host_cpu = getattr(hardware_profile, "host_cpu", None)
    fields: dict[str, Any] = {
        "cuda_available": bool(getattr(hardware_profile, "cuda_available", False)),
    }
    if primary is not None:
        fields["gpu_name"] = str(getattr(primary, "name", ""))[:128]
        fields["total_vram_mb"] = float(getattr(primary, "total_vram_mb", 0.0))
        fields["free_vram_mb"] = float(getattr(primary, "free_vram_mb", 0.0))
    else:
        fields["gpu_name"] = ""
        fields["total_vram_mb"] = 0.0
        fields["free_vram_mb"] = 0.0

    if host_cpu is not None:
        fields["cpu_cores"] = max(1, int(getattr(host_cpu, "physical_cores", 1)))
        fields["available_ram_mb"] = float(getattr(host_cpu, "available_ram_mb", 0.0))
    return fields


def register_or_heartbeat_node(
    node_id: str | None = None,
    *,
    hostname: str | None = None,
    hardware_profile: Any | None = None,
    is_principal: bool | None = None,
    active_model: Any | None = None,
    set_active_model: bool = False,
    cached_model_ids: list[int] | None = None,
    capabilities: list[str] | None = None,
    status: str | None = None,
    web_base_url: str | None = None,
    api_base_url: str | None = None,
    has_mini_model: bool | None = None,
    now: datetime | None = None,
) -> ComputeNode:
    """
    Upserts a ComputeNode row and refreshes its heartbeat and live hardware envelope.

    Preserves externally-set DRAINING status unless `status` is explicitly passed.
    When `is_principal` is omitted on first creation and no principal exists yet,
    the node defaults to `is_principal=True` so single-install (N = 1) works out of the box.
    """
    resolved_id = node_id or get_local_node_id()
    ts = now or timezone.now()
    hw_fields = _extract_hardware_fields(hardware_profile)

    with transaction.atomic():
        node = ComputeNode.objects.select_for_update().filter(node_id=resolved_id).first()
        if node is None:
            if is_principal is None:
                is_principal = not ComputeNode.objects.filter(is_principal=True).exists()
            node = ComputeNode.objects.create(
                node_id=resolved_id,
                hostname=hostname or socket.gethostname() or resolved_id,
                is_principal=bool(is_principal),
                status=status or ComputeNodeStatus.ONLINE,
                last_heartbeat=ts,
                web_base_url=web_base_url or "",
                api_base_url=api_base_url or "",
                has_mini_model=bool(has_mini_model) if has_mini_model is not None else False,
                available_capabilities=list(capabilities) if capabilities is not None else [],
                **hw_fields,
            )
            if set_active_model:
                node.active_model = active_model
                node.model_loaded_at = ts if active_model is not None else None
                node.save(update_fields=["active_model", "model_loaded_at"])
        else:
            update_fields = ["last_heartbeat"]
            node.last_heartbeat = ts

            if hostname is not None and node.hostname != hostname:
                node.hostname = hostname
                update_fields.append("hostname")
            if is_principal is not None and node.is_principal != is_principal:
                node.is_principal = is_principal
                update_fields.append("is_principal")

            if status is not None:
                if node.status != status:
                    node.status = status
                    update_fields.append("status")
            elif node.status == ComputeNodeStatus.OFFLINE:
                node.status = ComputeNodeStatus.ONLINE
                update_fields.append("status")

            for key, val in hw_fields.items():
                if getattr(node, key) != val:
                    setattr(node, key, val)
                    update_fields.append(key)

            if set_active_model:
                new_model_id = active_model.pk if active_model is not None else None
                if node.active_model_id != new_model_id:
                    node.active_model_id = new_model_id
                    node.model_loaded_at = ts if new_model_id is not None else None
                    update_fields.extend(["active_model", "model_loaded_at"])

            if web_base_url is not None and node.web_base_url != web_base_url:
                node.web_base_url = web_base_url
                update_fields.append("web_base_url")
            if api_base_url is not None and node.api_base_url != api_base_url:
                node.api_base_url = api_base_url
                update_fields.append("api_base_url")
            if has_mini_model is not None and node.has_mini_model != has_mini_model:
                node.has_mini_model = has_mini_model
                update_fields.append("has_mini_model")
            if capabilities is not None:
                caps_list = list(capabilities)
                if node.available_capabilities != caps_list:
                    node.available_capabilities = caps_list
                    update_fields.append("available_capabilities")

            node.save(update_fields=update_fields)

        if cached_model_ids is not None:
            node.cached_models.set(cached_model_ids)

    return node


def renew_task_lease(
    record_id: str,
    node_id: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> bool:
    """Extends lease_expires_at for an actively RUNNING task owned by node_id."""
    ts = now or timezone.now()
    new_expiry = ts + timedelta(seconds=lease_seconds)
    updated = TaskRecord.objects.filter(
        id=record_id,
        status=TaskRecordStatus.RUNNING,
        assigned_node_id=node_id,
    ).update(lease_expires_at=new_expiry)
    return updated > 0


def sweep_stale_nodes_and_leases(
    *,
    node_timeout_seconds: int = DEFAULT_NODE_TIMEOUT_SECONDS,
    legacy_stale_minutes: int = LEGACY_STALE_TASK_MINUTES,
    now: datetime | None = None,
) -> dict[str, int]:
    """
    Marks silent ComputeNodes OFFLINE and recovers RUNNING tasks whose leases expired.

    Tasks with attempts < max_attempts return to READY; tasks that exhausted max_attempts
    are marked FAILED with a clear diagnostic message.
    """
    ts = now or timezone.now()
    node_cutoff = ts - timedelta(seconds=node_timeout_seconds)
    legacy_cutoff = ts - timedelta(minutes=legacy_stale_minutes)

    nodes_marked_offline = ComputeNode.objects.filter(
        status__in=[ComputeNodeStatus.ONLINE, ComputeNodeStatus.DRAINING],
        last_heartbeat__lt=node_cutoff,
    ).update(status=ComputeNodeStatus.OFFLINE)

    tasks_requeued = 0
    tasks_failed = 0

    with transaction.atomic():
        expired_qs = TaskRecord.objects.select_for_update(skip_locked=True).filter(
            status=TaskRecordStatus.RUNNING,
        ).filter(
            models.Q(lease_expires_at__lt=ts)
            | models.Q(lease_expires_at__isnull=True, started_at__lt=legacy_cutoff)
        )

        for record in expired_qs:
            if record.attempts < record.max_attempts:
                record.status = TaskRecordStatus.READY
                record.assigned_node = None
                record.lease_expires_at = None
                record.worker_id = None
                record.save(
                    update_fields=["status", "assigned_node", "lease_expires_at", "worker_id"]
                )
                tasks_requeued += 1
            else:
                record.status = TaskRecordStatus.FAILED
                record.finished_at = ts
                record.lease_expires_at = None
                prev_node = record.assigned_node_id or record.worker_id or "unknown"
                record.error_traceback = (
                    f"Task lease expired on node '{prev_node}' after {record.attempts} "
                    f"attempt(s) (max_attempts={record.max_attempts})."
                )
                record.save(
                    update_fields=["status", "finished_at", "lease_expires_at", "error_traceback"]
                )
                tasks_failed += 1

    return {
        "nodes_marked_offline": nodes_marked_offline,
        "tasks_requeued": tasks_requeued,
        "tasks_failed": tasks_failed,
    }


def enqueue_targeted_task(
    task_func: Any,
    *args: Any,
    target_model: Any | None = None,
    urgency: str = TaskUrgency.BATCH,
    preempt_batch: bool = False,
    required_capabilities: list[str] | None = None,
    max_attempts: int = 3,
    **kwargs: Any,
) -> TaskRecord:
    """
    Enqueues a standard Django @task and stamps WS54 routing metadata onto its TaskRecord.
    """
    task_result = task_func.enqueue(*args, **kwargs)
    record = TaskRecord.objects.get(id=task_result.id)
    record.target_model = target_model
    record.urgency = urgency
    record.preempt_batch = bool(preempt_batch)
    record.required_capabilities = list(required_capabilities) if required_capabilities else []
    record.max_attempts = max(1, int(max_attempts))
    record.save(
        update_fields=[
            "target_model",
            "urgency",
            "preempt_batch",
            "required_capabilities",
            "max_attempts",
        ]
    )
    return record


def _capabilities_satisfied(required: list[str] | None, available: list[str] | None) -> bool:
    if not required:
        return True
    avail_set = set(available or [])
    return all(cap in avail_set for cap in required)


def _node_can_claim_record(node: ComputeNode, record: TaskRecord, cached_ids: set[int]) -> bool:
    if not _capabilities_satisfied(record.required_capabilities, node.available_capabilities):
        return False

    if record.target_model_id is None:
        return True

    # If the node already has a model loaded, strictly prefer/match it (model-affinity claiming)
    if node.active_model_id is not None:
        return record.target_model_id == node.active_model_id

    # Otherwise, the node must have the exact model cached locally and satisfy its hardware envelope
    if record.target_model_id not in cached_ids:
        return False
    return node.can_run_model(record.target_model)


def claim_next_task_for_node(
    queues: list[str],
    worker_id: str,
    *,
    node: ComputeNode | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> str | None:
    """
    Atomically locks and claims the next eligible READY task for a worker/node.

    - DRAINING or OFFLINE nodes never claim new tasks.
    - Enforces exact LocalAIModel affinity when `node.active_model` is loaded, or
      local cache + hardware envelope match when idle.
    - Orders INTERACTIVE+preempt_batch first, then active-model affinity, then priority/FIFO.
    """
    ts = now or timezone.now()

    if node is not None:
        node.refresh_from_db()
        if node.status != ComputeNodeStatus.ONLINE:
            return None
        cached_ids = set(node.cached_models.values_list("pk", flat=True))
    else:
        cached_ids = set()

    with transaction.atomic():
        qs = (
            TaskRecord.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("target_model")
            .filter(
                status=TaskRecordStatus.READY,
                queue_name__in=queues,
            )
            .filter(models.Q(run_after__isnull=True) | models.Q(run_after__lte=ts))
        )

        if node is not None and node.active_model_id is not None:
            qs = qs.filter(
                models.Q(target_model__isnull=True)
                | models.Q(target_model_id=node.active_model_id)
            ).annotate(
                _affinity_rank=Case(
                    When(target_model_id=node.active_model_id, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
            order_fields = [
                "-preempt_batch",
                Case(
                    When(urgency=TaskUrgency.INTERACTIVE, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                ).desc(),
                "-_affinity_rank",
                "-priority",
                "enqueued_at",
            ]
        else:
            order_fields = [
                "-preempt_batch",
                Case(
                    When(urgency=TaskUrgency.INTERACTIVE, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                ).desc(),
                "-priority",
                "enqueued_at",
            ]

        qs = qs.order_by(*order_fields)

        chosen: TaskRecord | None = None
        for candidate in qs[:50]:
            if node is None or _node_can_claim_record(node, candidate, cached_ids):
                chosen = candidate
                break

        if chosen is None:
            return None

        chosen.status = TaskRecordStatus.RUNNING
        chosen.started_at = ts
        chosen.last_attempted_at = ts
        chosen.worker_id = worker_id
        chosen.assigned_node = node
        chosen.lease_expires_at = ts + timedelta(seconds=lease_seconds)
        chosen.attempts += 1
        chosen.save(
            update_fields=[
                "status",
                "started_at",
                "last_attempted_at",
                "worker_id",
                "assigned_node",
                "lease_expires_at",
                "attempts",
            ]
        )
        return chosen.id


def reconcile_node_desired_model(
    node: ComputeNode,
    *,
    inference_url: str | None = None,
    http_post: Any | None = None,
    timeout_seconds: int = 120,
    now: datetime | None = None,
) -> bool:
    """
    Reconciles a ComputeNode's local inference daemon when `desired_model` differs
    from `active_model` (WS54 Phase 2).

    Enforces Invariant 7 (offline-first): refuses to load models not present in
    `node.cached_models`. Updates `active_model` and `model_loaded_at` only after
    the local inference daemon confirms the load succeeded.
    """
    node.refresh_from_db()
    if node.desired_model_id is None or node.desired_model_id == node.active_model_id:
        return True

    if not node.cached_models.filter(pk=node.desired_model_id).exists():
        logger.warning(
            "Node '%s' skipping load of desired_model=%s: not present in local cached_models.",
            node.node_id,
            node.desired_model_id,
        )
        return False

    base_url = (inference_url or getattr(settings, "INFERENCE_URL", "http://127.0.0.1:8001/api/llm")).rstrip("/")
    load_url = f"{base_url}/internal/load-model/"

    if http_post is None:
        import requests
        http_post = requests.post

    try:
        resp = http_post(
            load_url,
            json={"model_id": node.desired_model_id, "sync": True},
            timeout=timeout_seconds,
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.error(
            "Node '%s' failed to load desired_model=%s via %s: %s",
            node.node_id,
            node.desired_model_id,
            load_url,
            exc,
        )
        return False

    ts = now or timezone.now()
    node.active_model_id = node.desired_model_id
    node.model_loaded_at = ts
    node.save(update_fields=["active_model", "model_loaded_at"])
    logger.info("Node '%s' reconciled active_model=%s", node.node_id, node.active_model_id)
    return True


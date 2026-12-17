import time
import signal
import threading
import traceback
import logging
from django.core.management.base import BaseCommand
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.module_loading import import_string
from django.db import close_old_connections, connection, OperationalError, InterfaceError
from django.tasks.base import TaskContext, TaskResult, TaskResultStatus
from verbal_tasks.models import TaskRecord, TaskRecordStatus
from verbal_tasks.cluster import (
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    DEFAULT_LEASE_SECONDS,
    claim_next_task_for_node,
    detect_worker_hardware_profile,
    get_local_node_id,
    reconcile_node_desired_model,
    register_or_heartbeat_node,
    renew_task_lease,
    sweep_stale_nodes_and_leases,
)
from verbal_tasks.task_backend import _normalize_json
from verbal_tasks.telemetry import TaskTelemetryContext

logger = logging.getLogger("verbal_tasks.worker")


class Command(BaseCommand):
    help = "Run the background task worker for PostgreSQL-backed Django Tasks."

    def add_arguments(self, parser):
        parser.add_argument(
            '--queues',
            nargs='+',
            default=['default'],
            help="Queue name(s) to process (default: 'default')"
        )
        parser.add_argument(
            '--burst',
            action='store_true',
            help="Run in burst mode: process all ready tasks and exit when queue is empty."
        )
        parser.add_argument(
            '--interval',
            type=float,
            default=1.0,
            help="Sleep interval in seconds when no tasks are ready (default: 1.0)"
        )
        parser.add_argument(
            '--max-tasks',
            type=int,
            default=None,
            help="Maximum number of tasks to execute before stopping the worker."
        )
        parser.add_argument(
            '--node-id',
            type=str,
            default=None,
            help="Stable ComputeNode identifier (defaults to REASON_NODE_ID or hostname)."
        )
        parser.add_argument(
            '--lease-seconds',
            type=int,
            default=DEFAULT_LEASE_SECONDS,
            help=f"Task lease duration in seconds (default: {DEFAULT_LEASE_SECONDS})."
        )
        parser.add_argument(
            '--heartbeat-interval',
            type=int,
            default=DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
            help=f"Node heartbeat and lease renewal interval in seconds (default: {DEFAULT_HEARTBEAT_INTERVAL_SECONDS})."
        )

    def handle(self, *args, **options):
        queues = options['queues']
        burst = options['burst']
        interval = options['interval']
        max_tasks = options['max_tasks']
        node_id = options['node_id'] or get_local_node_id()
        lease_seconds = max(10, int(options['lease_seconds']))
        heartbeat_interval = max(5, int(options['heartbeat_interval']))

        worker_id = f"worker-{get_random_string(8)}"
        self._node = None
        self._active_task_id: str | None = None
        self._stop_heartbeat = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None

        try:
            hw = detect_worker_hardware_profile()
            self._node = register_or_heartbeat_node(node_id, hardware_profile=hw)
        except Exception as e:
            logger.warning(f"Could not register ComputeNode '{node_id}': {e}")

        self.stdout.write(self.style.SUCCESS(
            f"🚀 Starting Django Tasks worker [{worker_id}] on node [{node_id}] queues: {', '.join(queues)}"
        ))

        # Stale node & lease recovery on startup
        try:
            sweep = sweep_stale_nodes_and_leases()
            if sweep["tasks_requeued"] or sweep["tasks_failed"]:
                self.stdout.write(self.style.WARNING(
                    f"⚠️ Recovered stale leases: {sweep['tasks_requeued']} requeued, {sweep['tasks_failed']} failed."
                ))
        except Exception as e:
            logger.warning(f"Could not check for stale tasks on startup: {e}")

        self.running = True

        def _handle_signal(signum, frame):
            self.stdout.write(self.style.WARNING(f"\nReceived signal {signum}. Shutting down worker gracefully..."))
            self.running = False
            self._stop_heartbeat.set()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        if self._node is not None and not burst:
            self._heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop,
                args=(node_id, heartbeat_interval, lease_seconds),
                daemon=True,
                name=f"heartbeat-{node_id}",
            )
            self._heartbeat_thread.start()

        processed_count = 0

        try:
            while self.running:
                if self._node is not None:
                    try:
                        reconcile_node_desired_model(self._node)
                    except (OperationalError, InterfaceError) as db_err:
                        logger.warning(f"Database error reconciling model on [{node_id}]: {db_err}")
                        if not connection.in_atomic_block:
                            close_old_connections()

                try:
                    record_id = self._claim_next_task(queues, worker_id, lease_seconds=lease_seconds)
                except (OperationalError, InterfaceError) as db_err:
                    logger.warning(f"Database error in worker [{worker_id}]: {db_err}. Reconnecting...")
                    if not connection.in_atomic_block:
                        close_old_connections()
                    time.sleep(max(interval, 2.0))
                    continue

                if record_id:
                    self._active_task_id = record_id
                    try:
                        self._execute_claimed_task(record_id, worker_id)
                    except (OperationalError, InterfaceError) as db_err:
                        logger.warning(f"Database error executing task {record_id}: {db_err}")
                        if not connection.in_atomic_block:
                            close_old_connections()
                    finally:
                        self._active_task_id = None
                        if not connection.in_atomic_block:
                            close_old_connections()
                    processed_count += 1
                    if max_tasks and processed_count >= max_tasks:
                        self.stdout.write(self.style.SUCCESS(f"Reached max task limit ({max_tasks}). Exiting."))
                        break
                else:
                    if burst:
                        self.stdout.write(self.style.SUCCESS(f"Burst complete: processed {processed_count} task(s)."))
                        break
                    time.sleep(interval)
        finally:
            self._stop_heartbeat.set()
            if self._heartbeat_thread is not None:
                self._heartbeat_thread.join(timeout=2.0)

        self.stdout.write(self.style.SUCCESS(f"Worker [{worker_id}] stopped cleanly."))

    def _heartbeat_loop(self, node_id: str, interval: int, lease_seconds: int):
        """Background daemon thread keeping ComputeNode heartbeat and active task lease fresh."""
        while not self._stop_heartbeat.wait(interval):
            try:
                hw = detect_worker_hardware_profile()
                register_or_heartbeat_node(node_id, hardware_profile=hw)
                active_id = self._active_task_id
                if active_id:
                    renew_task_lease(active_id, node_id, lease_seconds=lease_seconds)
            except Exception as exc:
                logger.debug(f"Heartbeat/lease renewal error on node '{node_id}': {exc}")
            finally:
                close_old_connections()

    def _claim_next_task(
        self,
        queues,
        worker_id,
        *,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> str | None:
        """Atomically locks and claims the next ready task record."""
        return claim_next_task_for_node(
            queues,
            worker_id,
            node=self._node,
            lease_seconds=lease_seconds,
        )

    def _execute_claimed_task(self, record_id: str, worker_id: str):
        """Executes the task outside the row-lock transaction so long jobs don't stall DB locks."""
        try:
            record = TaskRecord.objects.get(id=record_id)
        except TaskRecord.DoesNotExist:
            return

        self.stdout.write(f"⏳ [{worker_id}] Executing task: {record.task_path} (ID: {record.id})")

        with TaskTelemetryContext() as telemetry:
            try:
                task_target = import_string(record.task_path)
                task_func = getattr(task_target, 'func', task_target)
                takes_context = getattr(task_target, 'takes_context', False)

                if takes_context:
                    task_result = TaskResult(
                        task=task_target,
                        id=record.id,
                        status=TaskResultStatus.RUNNING,
                        enqueued_at=record.enqueued_at,
                        started_at=record.started_at,
                        last_attempted_at=record.last_attempted_at,
                        finished_at=None,
                        args=record.args_json,
                        kwargs=record.kwargs_json,
                        backend='default',
                        errors=[],
                        worker_ids=[worker_id],
                    )
                    context = TaskContext(task_result=task_result)
                    return_value = task_func(context, *record.args_json, **record.kwargs_json)
                else:
                    return_value = task_func(*record.args_json, **record.kwargs_json)

                # If the return_value is a dict and has custom metrics/tokens, blend them
                if isinstance(return_value, dict):
                    if "input_tokens" in return_value or "output_tokens" in return_value:
                        telemetry.record_generation(
                            input_tokens=return_value.get("input_tokens", 0),
                            output_tokens=return_value.get("output_tokens", 0),
                        )

                record.status = TaskRecordStatus.SUCCESSFUL
                record.finished_at = timezone.now()
                record.lease_expires_at = None
                record.duration_ms = telemetry.duration_ms
                record.input_tokens = telemetry.input_tokens
                record.output_tokens = telemetry.output_tokens
                record.total_tokens = telemetry.total_tokens
                record.metrics_json = telemetry.to_dict()
                record.return_value_json = _normalize_json(return_value)
                record.save(update_fields=[
                    'status', 'finished_at', 'lease_expires_at', 'duration_ms',
                    'input_tokens', 'output_tokens', 'total_tokens',
                    'metrics_json', 'return_value_json'
                ])

                tokens_str = f" | {telemetry.total_tokens:,} tokens" if telemetry.total_tokens else ""
                self.stdout.write(self.style.SUCCESS(
                    f"✅ [{worker_id}] Task {record.short_task_name} completed in {record.duration_formatted}{tokens_str}"
                ))

            except Exception as e:
                tb_str = traceback.format_exc()
                logger.error(f"Task {record.task_path} (ID: {record.id}) failed: {e}\n{tb_str}")

                record.status = TaskRecordStatus.FAILED
                record.finished_at = timezone.now()
                record.lease_expires_at = None
                record.duration_ms = telemetry.duration_ms
                record.input_tokens = telemetry.input_tokens
                record.output_tokens = telemetry.output_tokens
                record.total_tokens = telemetry.total_tokens
                record.metrics_json = telemetry.to_dict()
                record.error_traceback = tb_str
                record.save(update_fields=[
                    'status', 'finished_at', 'lease_expires_at', 'duration_ms',
                    'input_tokens', 'output_tokens', 'total_tokens',
                    'metrics_json', 'error_traceback'
                ])

                self.stdout.write(self.style.ERROR(
                    f"❌ [{worker_id}] Task {record.short_task_name} failed in {record.duration_formatted}: {e}"
                ))

from django.db import models
from django.utils import timezone
from datetime import datetime
import logging

logger = logging.getLogger(__name__)


def match_cron_field(field_pattern: str, val: int, min_val: int, max_val: int, is_dow: bool = False) -> bool:
    """Matches an integer value against a standard cron field expression."""
    for part in field_pattern.split(','):
        part = part.strip()
        if not part:
            continue
        if part == '*':
            return True
        if '/' in part:
            range_part, step_str = part.split('/', 1)
            step = int(step_str)
            if range_part == '*' or range_part == '':
                start, end = min_val, max_val
            elif '-' in range_part:
                s_str, e_str = range_part.split('-', 1)
                start, end = int(s_str), int(e_str)
            else:
                start, end = int(range_part), max_val
            if start <= val <= end and (val - start) % step == 0:
                return True
        elif '-' in part:
            s_str, e_str = part.split('-', 1)
            if int(s_str) <= val <= int(e_str):
                return True
        else:
            target = int(part)
            if is_dow:
                if (target in (0, 7) and val in (0, 7)) or target == val:
                    return True
            elif target == val:
                return True
    return False


def cron_matches(cron_expr: str, dt: datetime) -> bool:
    """
    Evaluates whether a datetime matches a standard 5-field cron expression
    (minute hour day_of_month month day_of_week).
    """
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression '{cron_expr}'. Must have exactly 5 fields.")

    min_pat, hour_pat, dom_pat, month_pat, dow_pat = parts

    # Standard cron day-of-week: 0=Sun, 1=Mon, ..., 6=Sat, 7=Sun
    # Python dt.weekday(): 0=Mon, ..., 6=Sun -> (dt.weekday() + 1) % 7
    cron_dow = (dt.weekday() + 1) % 7

    if not match_cron_field(min_pat, dt.minute, 0, 59):
        return False
    if not match_cron_field(hour_pat, dt.hour, 0, 23):
        return False
    if not match_cron_field(dom_pat, dt.day, 1, 31):
        return False
    if not match_cron_field(month_pat, dt.month, 1, 12):
        return False
    if not match_cron_field(dow_pat, cron_dow, 0, 7, is_dow=True):
        return False

    return True


class TaskRecordStatus(models.TextChoices):
    READY = 'READY', 'Ready'
    RUNNING = 'RUNNING', 'Running'
    SUCCESSFUL = 'SUCCESSFUL', 'Successful'
    FAILED = 'FAILED', 'Failed'


class ComputeNodeStatus(models.TextChoices):
    ONLINE = 'ONLINE', 'Online'
    DRAINING = 'DRAINING', 'Draining'
    OFFLINE = 'OFFLINE', 'Offline'


class TaskUrgency(models.TextChoices):
    INTERACTIVE = 'INTERACTIVE', 'Interactive'
    BATCH = 'BATCH', 'Batch'


class ComputeNode(models.Model):
    """
    Represents a host participating in the Reason compute cluster (WS54).
    Single-install deployments auto-register a single principal ComputeNode (N = 1).
    """
    node_id = models.CharField(max_length=64, primary_key=True)
    hostname = models.CharField(max_length=255, blank=True, default="")
    web_base_url = models.URLField(
        blank=True,
        default="",
        help_text="Optional URL for Admin peer links (e.g. 'https://antec.local').",
    )
    api_base_url = models.URLField(
        blank=True,
        default="",
        help_text="Internal node API URL for authenticated artifact proxy fetches.",
    )
    is_principal = models.BooleanField(default=False, db_index=True)
    status = models.CharField(
        max_length=16,
        choices=ComputeNodeStatus.choices,
        default=ComputeNodeStatus.ONLINE,
        db_index=True,
    )
    last_heartbeat = models.DateTimeField(default=timezone.now, db_index=True)
    cuda_available = models.BooleanField(default=False)
    gpu_name = models.CharField(max_length=128, blank=True, default="")
    total_vram_mb = models.FloatField(default=0.0)
    free_vram_mb = models.FloatField(default=0.0)
    cpu_cores = models.PositiveIntegerField(default=1)
    available_ram_mb = models.FloatField(default=0.0)
    active_model = models.ForeignKey(
        'llm_api.LocalAIModel',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='active_on_nodes',
        help_text="Exact LocalAIModel currently loaded on this node.",
    )
    desired_model = models.ForeignKey(
        'llm_api.LocalAIModel',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='desired_on_nodes',
        help_text="Target LocalAIModel assigned by the Principal Coordinator.",
    )
    model_loaded_at = models.DateTimeField(null=True, blank=True)
    has_mini_model = models.BooleanField(default=False)
    sync_artifacts_to_principal = models.BooleanField(default=True)
    cached_models = models.ManyToManyField(
        'llm_api.LocalAIModel',
        blank=True,
        related_name='cached_on_nodes',
        help_text="LocalAIModel records verified cached on this node's local disk.",
    )
    available_capabilities = models.JSONField(
        default=list,
        blank=True,
        help_text="Local service/tool capabilities (e.g. ['grobid', 'sandbox', 'diffusers']).",
    )

    class Meta:
        verbose_name = "Compute Node"
        verbose_name_plural = "Compute Nodes"
        ordering = ['-is_principal', 'node_id']

    def __str__(self) -> str:
        role = "Principal" if self.is_principal else "Peer"
        return f"{self.node_id} [{role} | {self.status}]"

    def is_stale(self, timeout_seconds: int = 45, now: datetime | None = None) -> bool:
        """Returns True if this node has not heartbeated within timeout_seconds."""
        ref = now or timezone.now()
        return (ref - self.last_heartbeat).total_seconds() > timeout_seconds

    @property
    def hardware_summary(self) -> str:
        if self.cuda_available and self.gpu_name:
            return (
                f"{self.gpu_name} ({self.free_vram_mb / 1024:.1f}/{self.total_vram_mb / 1024:.1f} GB VRAM free), "
                f"{self.cpu_cores} cores, {self.available_ram_mb / 1024:.1f} GB RAM free"
            )
        return f"CPU-only ({self.cpu_cores} cores, {self.available_ram_mb / 1024:.1f} GB RAM free)"

    def can_run_model(self, model) -> bool:
        """Evaluates whether this node's hardware envelope can host the requested LocalAIModel."""
        if model is None:
            return True
        min_vram = getattr(model, 'min_vram_mb', 0) or 0
        if min_vram <= 0:
            return True
        if self.cuda_available and self.total_vram_mb >= min_vram:
            return True
        if getattr(model, 'allow_cpu_fallback', False) and self.available_ram_mb >= min_vram:
            return True
        return False


class TaskRecord(models.Model):
    """
    Database record representing an enqueued, executing, or completed background task.
    Serves as the PostgreSQL-backed storage for django.tasks.
    """
    id = models.CharField(max_length=64, primary_key=True)
    task_path = models.CharField(max_length=255, help_text="Dotted python import path to the task function")
    queue_name = models.CharField(max_length=64, default="default", db_index=True)
    priority = models.IntegerField(default=0, db_index=True)
    target_model = models.ForeignKey(
        'llm_api.LocalAIModel',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='targeted_tasks',
        db_index=True,
        help_text="Optional exact LocalAIModel required by this task (None = any compatible active model).",
    )
    urgency = models.CharField(
        max_length=16,
        choices=TaskUrgency.choices,
        default=TaskUrgency.BATCH,
        db_index=True,
    )
    preempt_batch = models.BooleanField(
        default=False,
        help_text="When True on an INTERACTIVE task, requests a GPU model swap after the current item finishes.",
    )
    assigned_node = models.ForeignKey(
        ComputeNode,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_tasks',
        db_index=True,
    )
    lease_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Timestamp after which a RUNNING task is considered abandoned and eligible for recovery.",
    )
    max_attempts = models.PositiveIntegerField(default=3)
    required_capabilities = models.JSONField(
        default=list,
        blank=True,
        help_text="Local node capabilities required to run this task (e.g. ['sandbox']).",
    )
    args_json = models.JSONField(default=list, blank=True)
    kwargs_json = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=32,
        choices=TaskRecordStatus.choices,
        default=TaskRecordStatus.READY,
        db_index=True
    )
    enqueued_at = models.DateTimeField(default=timezone.now, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    last_attempted_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    run_after = models.DateTimeField(null=True, blank=True, db_index=True)
    return_value_json = models.JSONField(null=True, blank=True)
    error_traceback = models.TextField(null=True, blank=True)
    worker_id = models.CharField(max_length=128, null=True, blank=True)
    duration_ms = models.FloatField(null=True, blank=True, help_text="Execution duration in milliseconds")
    input_tokens = models.PositiveIntegerField(default=0, help_text="Prompt/input tokens consumed by LLM calls")
    output_tokens = models.PositiveIntegerField(default=0, help_text="Generated/output tokens from LLM calls")
    total_tokens = models.PositiveIntegerField(default=0, db_index=True, help_text="Total LLM tokens consumed")
    metrics_json = models.JSONField(default=dict, blank=True, help_text="Structured execution and telemetry metrics")

    class Meta:
        verbose_name = "Task Record"
        verbose_name_plural = "Task Records"
        ordering = ['-priority', 'enqueued_at']
        indexes = [
            models.Index(fields=['status', 'queue_name', 'priority', 'enqueued_at']),
            models.Index(fields=['status', 'run_after']),
            models.Index(fields=['status', 'enqueued_at']),
            models.Index(fields=['status', 'target_model', 'urgency', 'priority', 'enqueued_at']),
            models.Index(fields=['status', 'lease_expires_at']),
        ]

    def __str__(self):
        return f"TaskRecord({self.id}, task={self.short_task_name}, status={self.status})"

    @property
    def short_task_name(self) -> str:
        """Returns a shortened representation of the task path (e.g. 'grips.tasks.generate_concept_narrative')."""
        if not self.task_path:
            return "Unknown"
        parts = self.task_path.split('.')
        if len(parts) >= 3:
            return f"{parts[-3]}.{parts[-2]}.{parts[-1]}"
        return self.task_path

    @property
    def duration_formatted(self) -> str:
        """Returns human-readable duration."""
        if self.duration_ms is not None:
            ms = self.duration_ms
            if ms < 1000:
                return f"{int(ms)}ms"
            elif ms < 60000:
                return f"{ms / 1000:.2f}s"
            else:
                mins = int(ms // 60000)
                secs = int((ms % 60000) // 1000)
                return f"{mins}m {secs}s"
        elif self.started_at and self.finished_at:
            delta = (self.finished_at - self.started_at).total_seconds()
            if delta < 1:
                return f"{int(delta * 1000)}ms"
            elif delta < 60:
                return f"{delta:.2f}s"
            else:
                mins = int(delta // 60)
                secs = int(delta % 60)
                return f"{mins}m {secs}s"
        return "-"

    @property
    def queue_latency_ms(self) -> float | None:
        """Calculates latency spent waiting in queue before execution started."""
        if self.enqueued_at and self.started_at:
            return max(0.0, (self.started_at - self.enqueued_at).total_seconds() * 1000.0)
        return None

    @property
    def queue_latency_formatted(self) -> str:
        """Human-readable queue latency."""
        latency = self.queue_latency_ms
        if latency is None:
            return "-"
        if latency < 1000:
            return f"{int(latency)}ms"
        elif latency < 60000:
            return f"{latency / 1000:.2f}s"
        return f"{int(latency // 60000)}m {int((latency % 60000) // 1000)}s"

    @property
    def tokens_formatted(self) -> str:
        """Returns formatted token count breakdown."""
        if not self.total_tokens:
            return "0"
        return f"{self.total_tokens:,} (In: {self.input_tokens:,}, Out: {self.output_tokens:,})"


class ScheduledTask(models.Model):
    """
    Periodic task schedule stored in PostgreSQL.
    Replaces Celery Beat and django_celery_beat.
    """
    name = models.CharField(max_length=255, unique=True, help_text="Unique label for this scheduled task")
    task_name = models.CharField(
        max_length=255,
        help_text="Dotted import path to the @task function (e.g. 'metacognition.tasks.task_run_blueprint_async')"
    )
    cron_expression = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Standard 5-field cron expression (e.g. '0 21 * * *' for 9 PM daily)"
    )
    interval_seconds = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text="Interval in seconds between task executions (alternative to cron)"
    )
    args_json = models.JSONField(default=list, blank=True, help_text="JSON list of positional arguments")
    kwargs_json = models.JSONField(default=dict, blank=True, help_text="JSON dict of keyword arguments")
    queue_name = models.CharField(max_length=64, default="default")
    priority = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    total_run_count = models.PositiveIntegerField(default=0)
    last_task_record = models.ForeignKey(
        TaskRecord,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="scheduled_triggers"
    )

    class Meta:
        verbose_name = "Scheduled Task"
        verbose_name_plural = "Scheduled Tasks"
        ordering = ['name']

    def __str__(self):
        schedule_info = self.cron_expression or f"every {self.interval_seconds}s"
        return f"{self.name} ({self.task_name} @ {schedule_info})"

    def is_due(self, current_time: datetime | None = None) -> bool:
        """Determines whether the task is due for execution at current_time."""
        if not self.is_active:
            return False

        dt = current_time or timezone.now()

        if self.cron_expression:
            try:
                if not cron_matches(self.cron_expression, dt):
                    return False
            except ValueError as e:
                logger.error(f"Invalid cron expression on ScheduledTask '{self.name}': {e}")
                return False

            # Prevent executing multiple times within the same minute
            if self.last_run_at:
                # Compare in local/same timezone
                last = self.last_run_at
                if (last.year == dt.year and last.month == dt.month and
                        last.day == dt.day and last.hour == dt.hour and
                        last.minute == dt.minute):
                    return False
            return True

        if self.interval_seconds:
            if not self.last_run_at:
                return True
            elapsed = (dt - self.last_run_at).total_seconds()
            return elapsed >= self.interval_seconds

        return False

    def trigger(self) -> TaskRecord | None:
        """Enqueues the task via django.tasks and records execution metadata."""
        from django.utils.module_loading import import_string
        task_func = import_string(self.task_name)

        args = self.args_json or []
        kwargs = self.kwargs_json or {}

        task_result = task_func.enqueue(*args, **kwargs)
        record = TaskRecord.objects.filter(id=task_result.id).first()

        self.last_run_at = timezone.now()
        self.total_run_count += 1
        if record:
            self.last_task_record = record
        self.save(update_fields=['last_run_at', 'total_run_count', 'last_task_record'])

        logger.info(f"Triggered ScheduledTask '{self.name}' (Task ID: {task_result.id})")
        return record


class RuntimeFlag(models.Model):
    """
    PostgreSQL-backed ephemeral key-value flag shared across web and worker processes
    (used for cross-process run cancellation tokens and partial-stream reconnect snapshots).
    """
    key = models.CharField(max_length=255, primary_key=True)
    value = models.TextField(default="", blank=True)
    expires_at = models.DateTimeField(db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"RuntimeFlag({self.key})"


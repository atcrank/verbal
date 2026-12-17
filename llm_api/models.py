import logging
logger = logging.getLogger(__name__)

import os
import shutil
import uuid
import typing
from django.db import models
from django_cryptography.fields import encrypt
from django.conf import settings
from django.contrib.auth.models import User
from django.db.models.signals import post_delete
from django.dispatch import receiver


# Create your models here.
class ConversationQuerySet(models.QuerySet):
    """
    A custom QuerySet for the Conversation model to add optimized queries.
    """

    def with_message_logs(self):
        """
        Returns a QuerySet that has pre-fetched all related logs
        and the conversation's user, to prevent N+1 queries.

        - select_related('user'): Fetches the User with the Conversation
          in a single SQL JOIN.
        - prefetch_related('logs'): Fetches all PromptResponseLog entries
          for the Conversation(s) in a separate, efficient query.
        """
        return self.select_related('user').prefetch_related('logs')


class ConversationManager(models.Manager):
    """
    A custom Manager for the Conversation model.
    """

    def get_queryset(self):
        """
        Tells the manager to use our custom ConversationQuerySet.
        """
        return ConversationQuerySet(self.model, using=self._db)

    def with_message_logs(self):
        """
        A helper to easily call the QuerySet's method.
        Usage: Conversation.objects.with_message_logs().get(id=...)
        """
        return self.get_queryset().with_message_logs()


class Conversation(models.Model):
    """
    A single, continuous chat session.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    start_time = models.DateTimeField(auto_now_add=True)

    # You can auto-generate this title from the first user_prompt!
    title = models.CharField(max_length=255, blank=True, default="New Conversation")
    state_tree = models.JSONField(blank=True, null=True, default=dict, help_text="Hierarchical task and topic tracking tree (WS7).")
    objects = ConversationManager()
    


    class Meta:
        ordering = ['-start_time']

    def __str__(self):
        return f"Conversation with {self.user.username} (started {self.start_time.strftime('%Y-%m-%d')})"

    def as_messages(self, leaf_log_id=None, max_logs: int | None = None, system_override: str | None = None, include_state_tree: bool = True):
        """
        Reconstructs the conversation as a list of message dicts along the active DAG path.

        Traces the path from the specified leaf_log_id back to the root via parent_log_id.
        If no leaf is provided, it defaults to the most recently created log.

        To prevent system prompt multiplication and conflicting instructions across
        different ReasoningSteps, intermediate step system prompts are NOT concatenated
        into the message history. Exactly ONE system prompt is placed at index 0:
        either `system_override` (if provided) or the root system prompt.

        When max_logs is set, only the most recent N logs are included in the
        returned messages, with a condensation note inserted. When include_state_tree
        is enabled, the condensation note anchors the active focal state tree.
        """
        messages = []
        logs = list(self.logs.order_by('created_at'))
        if not logs:
            if system_override:
                return [{"role": "system", "content": system_override}]
            return messages

        # Resolve max_logs default from model context window
        if max_logs is None:
            max_logs = self._default_max_logs()

        # Check if the tree is linked
        is_linked = any(log.parent_log_id for log in logs)

        path = []
        if is_linked:
            # Map both UUID and string representations to handle leaf_log_id / parent_log_id lookups
            log_dict = {log.id: log for log in logs}
            log_dict.update({str(log.id): log for log in logs})

            if leaf_log_id:
                current_log = log_dict.get(leaf_log_id) or log_dict.get(str(leaf_log_id))
            else:
                # Default to the most recent turn log if available, else latest log
                turn_logs = [l for l in logs if getattr(l, 'log_kind', 'TURN') == 'TURN']
                current_log = turn_logs[-1] if turn_logs else logs[-1]

            visited_ids = set()
            while current_log and current_log.id not in visited_ids:
                visited_ids.add(current_log.id)
                path.append(current_log)
                parent_id = current_log.parent_log_id
                current_log = log_dict.get(parent_id) or log_dict.get(str(parent_id)) if parent_id else None
            path.reverse()
        else:
            path = logs  # Fallback to chronological order

        if not path:
            if system_override:
                return [{"role": "system", "content": system_override}]
            return messages

        # Determine master system prompt: system_override takes precedence, then root log prompt
        root_system_prompt = system_override or (path[0].system_prompt if path[0].system_prompt else None)

        # Apply log window limit
        condensed_count = 0
        if max_logs > 0 and len(path) > max_logs:
            condensed_count = len(path) - max_logs
            path = path[-max_logs:]

        # Insert condensation note if logs were omitted
        if condensed_count > 0:
            content = f"[Context note: {condensed_count} earlier conversation turns were omitted to fit the context window. The conversation continues from this point.]"
            if include_state_tree:
                # Prioritize active leaf log snapshot for branch isolation, fallback to conv.state_tree
                active_snapshot = path[-1].state_tree_snapshot if path and path[-1].state_tree_snapshot else self.state_tree
                if active_snapshot:
                    from .state_tree import format_focal_state_tree
                    focal_tree = format_focal_state_tree(active_snapshot)
                    if focal_tree:
                        content = (
                            f"[Context note: {condensed_count} earlier conversation turns were omitted to fit the context window. "
                            f"The active working memory map is preserved below:]\n\n{focal_tree}"
                        )
            messages.append({
                "role": "assistant",
                "content": content
            })

        # Reconstruct chat history turn-by-turn along the path (excluding internal execution traces)
        for log in path:
            if getattr(log, 'log_kind', 'TURN') == 'TRACE':
                continue
            if log.user_prompt:
                messages.append({
                    "role": "user",
                    "content": log.user_prompt
                })
            if log.generated_response and not str(log.generated_response).lstrip().startswith(
                ('<div id="gen-stream-', '<div id="blueprint-exec-')
            ):
                messages.append({
                    "role": "assistant",
                    "content": log.generated_response
                })

        # Prepend the single top-level system message
        if root_system_prompt:
            messages.insert(0, {
                "role": "system",
                "content": root_system_prompt
            })

        return messages

    def _default_max_logs(self) -> int:
        """
        Derives a sensible max_logs from the active model's context_window.

        Heuristic: each log pair (user + assistant) averages ~200 tokens.
        We reserve 30% of the context window for the new prompt + generation,
        so usable_tokens = context_window * 0.7, and max_logs ≈ usable / 200.
        Clamped to [6, 50].
        """
        try:
            from llm_api.models import SystemConfiguration
            config = SystemConfiguration.get_solo()
            if config and config.active_local_model:
                context_window = config.active_local_model.context_window
            else:
                context_window = 8000  # Conservative default
            usable = int(context_window * 0.7)
            return max(6, min(50, usable // 200))
        except Exception:
            return 20  # Safe fallback

    def get_workspace_dir(self) -> str:
        """
        Returns the absolute path to this conversation's dedicated workspace.

        Resolution hierarchy:
        1. In-memory override (_workspace_dir_override).
        2. State tree metadata override (state_tree['_workspace_dir']).
        3. Doctest / trial detection (test_user, rag_test_user, or trial titles).
        4. Standard conversation workspace under workspaces/conversations/<uuid>.
        5. Legacy fallback to workspaces/<uuid> if the folder already exists.
        """
        # 1. In-memory override
        if getattr(self, '_workspace_dir_override', None):
            return self._workspace_dir_override

        # 2. State tree metadata override
        if isinstance(self.state_tree, dict) and self.state_tree.get('_workspace_dir'):
            override = self.state_tree['_workspace_dir']
            if os.path.isabs(override):
                return override
            return os.path.join(settings.BASE_DIR, 'workspaces', override)

        # 3. Doctest / trial detection
        username = getattr(self.user, 'username', '') if self.user else ''
        title = self.title or ''
        if username in ('test_user', 'rag_test_user') or title.startswith(('Metacognition Trial:', 'Doctest:', 'Trial:')):
            return os.path.join(settings.BASE_DIR, 'workspaces', 'doctests', 'metacognition')

        # 4. Standard conversation workspace under workspaces/conversations/<uuid>
        conv_dir = os.path.join(settings.BASE_DIR, 'workspaces', 'conversations', str(self.id))

        # 5. Backward compatibility with existing flat workspaces/<uuid>
        legacy_dir = os.path.join(settings.BASE_DIR, 'workspaces', str(self.id))
        if os.path.exists(legacy_dir) and not os.path.exists(conv_dir):
            return legacy_dir

        return conv_dir

    def get_workspace_files(self) -> str:
        """Produces a directory listing of the workspace."""
        workspace_dir = self.get_workspace_dir()
        if not os.path.exists(workspace_dir):
            return "(workspace does not exist)"
            
        import stat
        entries = []
        for root, dirs, files in os.walk(workspace_dir):
            if '.git' in dirs:
                dirs.remove('.git')  # Hide version control internals
            for name in files:
                file_path = os.path.join(root, name)
                rel_path = os.path.relpath(file_path, workspace_dir)
                try:
                    info = os.stat(file_path)
                    mode = stat.filemode(info.st_mode)
                    size = info.st_size
                    entries.append(f"{mode} {size:>8} bytes  {rel_path}")
                except OSError:
                    pass
        return "\n".join(entries) if entries else "(empty workspace)"

    def get_git_history(self) -> str:
        """Produces a summary of the Git commit history for this workspace."""
        workspace_dir = self.get_workspace_dir()
        if not os.path.exists(os.path.join(workspace_dir, '.git')):
            return "No git history."
            
        import subprocess
        try:
            result = subprocess.run(["git", "log", "--oneline", "--decorate", "--all", "-n", "10"], cwd=workspace_dir, capture_output=True, text=True, check=True)
            return result.stdout.strip() or "No commits yet."
        except Exception as e:
            return f"Git history error: {str(e)}"
            
    def get_file_at_commit(self, filename: str, commit_hash: str) -> typing.Optional[str]:
        """Extracts the file content from a specific git commit hash."""
        workspace_dir = self.get_workspace_dir()
        if not os.path.exists(workspace_dir):
            return None
            
        import subprocess
        try:
            safe_filename = filename.replace("\\", "/").lstrip("/")
            result = subprocess.run(["git", "show", f"{commit_hash}:{safe_filename}"], cwd=workspace_dir, capture_output=True, text=True, check=True)
            return result.stdout
        except Exception:
            return None


@receiver(post_delete, sender=Conversation)
def delete_conversation_workspace(sender, instance, **kwargs):
    """
    Automatically wipes the physical Git workspace folder when a Conversation 
    is deleted from the database to prevent disk space leaks.
    Protects shared namespaces (doctests, agent_scripts, grips_okf, etc.).
    """
    if not instance.id:
        return

    try:
        workspace_dir = instance.get_workspace_dir()
    except Exception:
        workspace_dir = os.path.join(settings.BASE_DIR, 'workspaces', 'conversations', str(instance.id))

    workspaces_root = os.path.abspath(os.path.join(settings.BASE_DIR, 'workspaces'))
    abs_workspace = os.path.abspath(workspace_dir)
    rel_path = os.path.relpath(abs_workspace, workspaces_root)

    # Safety guard: only delete if workspace is conversation-specific
    # (i.e. under workspaces/conversations/ or legacy workspaces/<uuid>),
    # NEVER delete shared directories like workspaces/doctests, agent_scripts, or grips_okf.
    is_safe_to_delete = (
        rel_path.startswith('conversations' + os.sep) or 
        (os.sep not in rel_path and rel_path == str(instance.id))
    )

    if is_safe_to_delete and os.path.exists(abs_workspace):
        try:
            shutil.rmtree(abs_workspace)
            logger.info(f'🗑️ Cleaned up workspace folder for deleted conversation {instance.id}')
        except Exception as e:
            logger.info(f'⚠️ Failed to delete workspace {abs_workspace}: {e}')

class PromptResponseLog(models.Model):
    class Feedback(models.IntegerChoices):
        THUMB_UP = 1, 'Thumb Up'
        THUMB_DOWN = -1, 'Thumb Down'

    class LogKind(models.TextChoices):
        TURN = 'TURN', 'Conversation Turn'
        TRACE = 'TRACE', 'Intermediate Execution Trace'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    log_kind = models.CharField(
        max_length=10,
        choices=LogKind.choices,
        default=LogKind.TURN,
        db_index=True,
        help_text="Discriminates top-level conversational turns from internal node/tool execution traces."
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    system_prompt = models.TextField()
    user_prompt = models.TextField(blank=True, null=True)
    generated_response = models.TextField()
    rag_selections = models.JSONField(blank=True, null=True, default=list)
    state_tree_snapshot = models.JSONField(blank=True, null=True, default=dict, help_text="Snapshot of the conversation state_tree at this turn.")
    git_commit_hash = models.CharField(max_length=40, blank=True, null=True)
    parent_log = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='child_logs')
    input_tokens = models.IntegerField(default=0, help_text="Number of tokens in the prompt")
    output_tokens = models.IntegerField(default=0, help_text="Number of tokens in the generated response")
    generation_duration_ms = models.FloatField(null=True, blank=True, 
        help_text="Total wall-clock duration of the generation call in milliseconds")
    tokens_per_second = models.FloatField(null=True, blank=True,
        help_text="Output tokens generated per second")
    model_name = models.CharField(max_length=255, null=True, blank=True,
        help_text="The AI model used for this generation")

    # Telemetry for NightManager Performance Tracking
    reasoning_step = models.ForeignKey('metacognition.ReasoningStep', on_delete=models.SET_NULL, null=True, blank=True, related_name="prompt_logs")
    
    class StepStatus(models.TextChoices):
        SUCCESS = 'SUCCESS', 'Success'
        RETRY = 'RETRY', 'Retry (Self)'
        FAILURE = 'FAILURE', 'Failure (Re-plan)'
        
    step_status = models.CharField(max_length=20, choices=StepStatus.choices, null=True, blank=True)

    user_feedback = models.SmallIntegerField(
        choices=Feedback.choices,
        null=True,  # null=True means 'no feedback given'
        blank=True
    )
    conversation = models.ForeignKey(
        Conversation,
        null=True, blank=True,
        on_delete=models.CASCADE,
        related_name="logs"  # Lets you do conversation.logs.all()
    )
    blueprint = models.ForeignKey(
        'metacognition.CognitiveBlueprint',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="conversations",
        help_text="The cognitive blueprint driving this conversation, if any."
    )
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['conversation']),
            # A GinIndex speeds up JSON containment queries e.g., contains '[{"id": "xxx"}]'
            # Note: Requires django.contrib.postgres in INSTALLED_APPS
            # GinIndex(fields=['rag_selections'])
        ]

class LocalAIModel(models.Model):
    """Configuration for an LLM loaded natively into VRAM or served via local containers."""

    class QuantizationMode(models.TextChoices):
        NONE = 'none', 'Unquantized (16-bit FP16 / BF16)'
        INT8 = 'int8', '8-bit Integer (BitsAndBytes)'
        NF4 = 'nf4', '4-bit NormalFloat (BitsAndBytes NF4 - High Precision)'
        FP4 = 'fp4', '4-bit Float (BitsAndBytes FP4)'
        AWQ = 'awq', 'AWQ (vLLM / Transformers)'
        GPTQ = 'gptq', 'GPTQ (vLLM / Transformers)'
        GGUF_Q4_K_M = 'gguf_q4_k_m', 'GGUF 4-bit (Medium - Recommended for CPU)'
        GGUF_Q5_K_M = 'gguf_q5_k_m', 'GGUF 5-bit (High Precision)'
        GGUF_Q8_0 = 'gguf_q8_0', 'GGUF 8-bit (Full Integer)'
        GGUF_OTHER = 'gguf_other', 'GGUF Other Quantization'

    name = models.CharField(max_length=255, help_text="Friendly name (e.g. 'Gemma 4 E2B')")
    hf_model_id = models.CharField(max_length=255, help_text="HuggingFace ID")
    description = models.TextField(blank=True, help_text="Notes on capabilities, VRAM usage, etc.")
    
    quantization_mode = models.CharField(
        max_length=20,
        choices=QuantizationMode.choices,
        default=QuantizationMode.NF4,
        help_text="Quantization method to apply when loading model into memory or container."
    )
    compute_dtype = models.CharField(
        max_length=20,
        choices=[
            ('auto', 'Auto-detect (Recommended based on GPU capability)'),
            ('float16', 'Float16 (FP16)'),
            ('bfloat16', 'BFloat16 (BF16 - requires Ampere / CC 8.0+)'),
            ('float32', 'Float32 (FP32 - CPU fallback)'),
        ],
        default='auto',
        help_text="Precision used for tensor computations."
    )
    vllm_gpu_memory_utilization = models.FloatField(
        null=True, blank=True,
        help_text="vLLM GPU memory utilization fraction (0.1 - 1.0). Leave blank to auto-calculate from free VRAM."
    )
    vllm_max_model_len = models.IntegerField(
        null=True, blank=True,
        help_text="Max model sequence length for vLLM KV-cache. Defaults to model context window."
    )
    gguf_file_path = models.CharField(
        max_length=500, blank=True,
        help_text="Path to local .gguf file or filename in /srv/reason/models/."
    )
    context_window = models.IntegerField(default=4096, help_text="Max tokens")

    class RunnerKind(models.TextChoices):
        LLM = 'llm', 'Text / Multimodal LLM'
        IMAGE_GEN = 'image_gen', 'Image Generator'
        MESH_3D = 'mesh_3d', '3D Mesh Generator'

    runner_kind = models.CharField(
        max_length=24,
        choices=RunnerKind.choices,
        default=RunnerKind.LLM,
        db_index=True,
        help_text="Execution runner kind used to load and invoke this model (WS54).",
    )
    min_vram_mb = models.PositiveIntegerField(
        default=0,
        help_text="Minimum GPU VRAM in MB required to host this model (0 if CPU-capable).",
    )
    allow_cpu_fallback = models.BooleanField(
        default=False,
        help_text="Whether CPU-only nodes may run tasks targeting this model when no capable GPU node is online.",
    )

    @property
    def is_multimodal(self) -> bool:
        """Dynamically introspects whether this model architecture supports visual/multimodal inputs."""
        if not self.hf_model_id:
            return False
        if self.quantization_mode in [
            self.QuantizationMode.GGUF_Q4_K_M,
            self.QuantizationMode.GGUF_Q5_K_M,
            self.QuantizationMode.GGUF_Q8_0,
            self.QuantizationMode.GGUF_OTHER,
        ] or bool(self.gguf_file_path):
            return False
        from .modality_detector import introspect_hf_modality
        return introspect_hf_modality(self.hf_model_id)

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded_quantization_mode = instance.__dict__.get("quantization_mode")
        instance._loaded_compute_dtype = instance.__dict__.get("compute_dtype")
        instance._loaded_hf_model_id = instance.__dict__.get("hf_model_id")
        return instance

    def save(self, *args, **kwargs):
        has_baseline = hasattr(self, "_loaded_quantization_mode")
        runtime_params_changed = bool(
            not self._state.adding
            and has_baseline
            and (
                self.quantization_mode != self._loaded_quantization_mode
                or self.compute_dtype != getattr(self, "_loaded_compute_dtype", self.compute_dtype)
                or self.hf_model_id != getattr(self, "_loaded_hf_model_id", self.hf_model_id)
            )
        )

        super().save(*args, **kwargs)

        self._loaded_quantization_mode = self.quantization_mode
        self._loaded_compute_dtype = self.compute_dtype
        self._loaded_hf_model_id = self.hf_model_id

        if (
            runtime_params_changed
            and not kwargs.get("raw")
            and getattr(settings, "ENABLE_HOSTING_BACKEND_SYNC", True)
        ):
            try:
                is_active_pytorch = SystemConfiguration.objects.filter(
                    pk=1,
                    hosting_backend=SystemConfiguration.HostingBackend.PYTORCH,
                    active_local_model_id=self.pk,
                ).exists()
                if is_active_pytorch:
                    import requests
                    inf_url = getattr(settings, "INFERENCE_URL", "http://127.0.0.1:8001/api/llm")
                    logger.info(
                        "Active PyTorch LocalAIModel '%s' updated (quantization=%s, dtype=%s); "
                        "prompting inference server to reload...",
                        self.name,
                        self.quantization_mode,
                        self.compute_dtype,
                    )
                    requests.post(f"{inf_url.rstrip('/')}/internal/reload-model/", timeout=10)
            except Exception as exc:
                logger.debug(f"Could not signal inference server after LocalAIModel update: {exc}")

    def __str__(self):
        modality_label = " [Vision]" if self.is_multimodal else ""
        return f"{self.name}{modality_label} ({self.get_quantization_mode_display()})"


class LoRAAdapter(models.Model):
    """Configuration for a LoRA adapter that can be dynamically loaded over the base model."""
    name = models.CharField(max_length=255, help_text="Adapter short name (e.g., 'python_coder')")
    file_path = models.CharField(max_length=500, help_text="Absolute path to the adapter directory on disk or HF hub ID")
    description = models.TextField(blank=True, help_text="What this adapter specializes in.")
    base_model = models.ForeignKey(LocalAIModel, on_delete=models.CASCADE, related_name="adapters", help_text="The base model this adapter was trained for.")
    dataset = models.ForeignKey('benchmarking.FineTuningDataset', on_delete=models.SET_NULL, null=True, blank=True, help_text="The dataset this LoRA was trained on.")
    verbose_name = "Low Rank Adaptation Model"
    
    @property
    def is_stale(self):
        """Returns True if the underlying dataset is stale."""
        if self.dataset:
            return self.dataset.is_stale
        return False

    def __str__(self):
        return f"{self.name} (LoRA for {self.base_model.name})"


def discover_gguf_files(models_dir: str | None = None) -> list[str]:
    """
    Returns a sorted list of .gguf filenames present in REASON_MODELS_DIR
    (default: /srv/reason/models). Returns an empty list if the directory
    does not exist or is unreadable.
    """
    base_dir = models_dir or getattr(settings, "REASON_MODELS_DIR", "/srv/reason/models")
    try:
        if not os.path.isdir(base_dir):
            return []
        entries = []
        for entry in os.scandir(base_dir):
            if entry.is_file() and entry.name.lower().endswith(".gguf"):
                entries.append(entry.name)
        return sorted(entries)
    except OSError:
        return []


class MiniModel(models.Model):
    """
    Lightweight single-file GGUF CPU model stored in /srv/reason/models/
    and served by llama.cpp (llama-server). Used for non-blocking utility
    tasks (Conversation Title generation, fast CPU tokenization) and/or
    primary CPU inference when hosting_backend == 'llamacpp'.
    """
    name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Friendly display name (e.g. 'Gemma 4 E4B'). Auto-derived from filename if left blank.",
    )
    gguf_filename = models.CharField(
        max_length=255,
        unique=True,
        help_text="GGUF filename in /srv/reason/models/ (e.g. 'Gemma-4-e4B-it-Q5_K_M.gguf') or absolute path.",
    )
    context_window = models.IntegerField(
        default=4096,
        help_text="Context window size (-c flag for llama-server).",
    )
    threads = models.IntegerField(
        null=True,
        blank=True,
        help_text="Optional CPU thread limit (-t flag for llama-server). Leave blank for automatic.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Whether this GGUF model is available for selection.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "CPU Mini-Model (GGUF)"
        verbose_name_plural = "CPU Mini-Models (GGUF)"
        ordering = ["name", "gguf_filename"]

    @property
    def gguf_path(self) -> str:
        if os.path.isabs(self.gguf_filename):
            return self.gguf_filename
        base_dir = getattr(settings, "REASON_MODELS_DIR", "/srv/reason/models")
        return os.path.join(base_dir, self.gguf_filename)

    @property
    def file_exists(self) -> bool:
        try:
            return os.path.isfile(self.gguf_path)
        except OSError:
            return False

    @property
    def is_multimodal(self) -> bool:
        return False

    def save(self, *args, **kwargs):
        if not self.name and self.gguf_filename:
            stem = os.path.splitext(os.path.basename(self.gguf_filename))[0]
            self.name = stem
        super().save(*args, **kwargs)

    def __str__(self):
        label = self.name or self.gguf_filename
        return f"{label} ({os.path.basename(self.gguf_filename)})"


class SystemConfiguration(models.Model):
    """Singleton model for global system settings and VRAM management."""
    
    class HostingBackend(models.TextChoices):
        PYTORCH = 'pytorch', 'Local PyTorch (CPU/GPU)'
        VLLM = 'vllm', 'Local vLLM Container'
        OLLAMA = 'ollama', 'Local Ollama Container'
        LLAMACPP = 'llamacpp', 'Local llama.cpp Server (CPU/GGUF)'

    hosting_backend = models.CharField(
        max_length=20,
        choices=HostingBackend.choices,
        default=HostingBackend.PYTORCH,
        help_text="Select the primary inference engine used by the local proxy server."
    )

    active_local_model = models.ForeignKey(
        LocalAIModel, on_delete=models.SET_NULL, null=True, blank=True,
        help_text="The PyTorch model loaded into VRAM. Used only when 'Local PyTorch' is the active hosting backend."
    )
    active_ollama_model = models.ForeignKey(
        LocalAIModel, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="ollama_configurations",
        help_text="The selected model running in the local Ollama container. Used only when 'Ollama Container' is the active hosting backend."
    )

    active_vllm_model = models.ForeignKey(
        LocalAIModel, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="vllm_configurations",
        help_text="Model loaded in the vLLM service. Used only when 'Local vLLM Container' is the active hosting backend."
    )

    active_llamacpp_model = models.ForeignKey(
        LocalAIModel, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="llamacpp_configurations",
        help_text="Legacy LocalAIModel reference for llama.cpp. Prefer setting active_mini_model below."
    )

    active_mini_model = models.ForeignKey(
        MiniModel, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="system_configurations",
        help_text="Lightweight GGUF CPU mini-model in /srv/reason/models/ served by llama.cpp for utility tasks (conversation titles, token counting) and/or CPU inference."
    )

    use_mini_model_for_utilities = models.BooleanField(
        default=True,
        help_text="When enabled and llama.cpp is online, use the active Mini-Model for non-blocking conversation title generation and token counting."
    )

    system_tokenizer = models.ForeignKey(
        'LocalAIModel', on_delete=models.SET_NULL, null=True, blank=True,
        related_name="system_tokenizer_configurations",
        verbose_name="Legacy Fallback Tokenizer",
        help_text="Optional Hugging Face tokenizer reference loaded into CPU RAM only if no CPU Mini-Model (GGUF) is configured."
    )
    class Meta:
        verbose_name = "System Configuration"
        verbose_name_plural = "System Configuration"
    
    def save(self, *args, **kwargs):
        self.pk = 1  # Enforce singleton pattern
        super().save(*args, **kwargs)
        # Best-effort sync of active Mini-Model path to REASON_MODELS_DIR/.active_minimodel
        # so reason-llamacpp.service can resolve -m instantaneously on startup/restart.
        try:
            models_dir = getattr(settings, "REASON_MODELS_DIR", "/srv/reason/models")
            marker_path = os.path.join(models_dir, ".active_minimodel")
            if self.active_mini_model_id and self.active_mini_model:
                if os.path.isdir(models_dir) and os.access(models_dir, os.W_OK):
                    with open(marker_path, "w", encoding="utf-8") as fh:
                        fh.write(self.active_mini_model.gguf_path + "\n")
            elif os.path.isfile(marker_path) and os.access(models_dir, os.W_OK):
                os.remove(marker_path)
        except OSError:
            pass

    @classmethod
    def get_solo(cls):
        from django.db import OperationalError, ProgrammingError
        try:
            obj, _ = cls.objects.get_or_create(pk=1)
            return obj
        except (ProgrammingError, OperationalError) as e:
            err_msg = str(e).lower()
            if "does not exist" in err_msg or "no such table" in err_msg:
                # Fails gracefully only during initial unmigrated DB bootstrap
                logger.info(f"Warning: SystemConfiguration.get_solo() failed: {e}")
                return None
            logger.error(f"SystemConfiguration.get_solo() database failure: {e}", exc_info=True)
            raise
        except Exception as e:
            logger.error(f"SystemConfiguration.get_solo() unexpected failure: {e}", exc_info=True)
            raise
        
    def __str__(self):
        return "Global System Configuration"


class ExternalAIModel(models.Model):
    """Configuration for an external API like OpenAI or Anthropic."""
    name = models.CharField(max_length=255, help_text="e.g. 'OpenAI GPT-4o'")
    provider = models.CharField(max_length=50, default="openai")
    api_url = models.URLField(default="https://api.openai.com/v1/chat/completions")
    api_model_name = models.CharField(max_length=255, help_text="e.g. 'gpt-4o'")
    context_window = models.IntegerField(default=128000)
    @property
    def is_multimodal(self) -> bool:
        """Dynamically introspects whether this external API endpoint supports visual/multimodal inputs."""
        from .modality_detector import introspect_external_modality
        return introspect_external_modality(self.api_model_name or self.name)

    def __str__(self):
        modality_label = " [Vision]" if self.is_multimodal else ""
        return f"{self.name}{modality_label} ({self.provider})"

class UserAPIKey(models.Model):
    """Secure storage for user API keys. (Prototype: Plaintext)."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="api_keys")
    provider = models.CharField(max_length=50, help_text="Must match ExternalAIModel provider (e.g., 'openai')")
    api_key = encrypt(models.CharField(max_length=255))

    def __str__(self):
        return f"{self.provider} key for {self.user.username}"

class UserActiveModel(models.Model):
    """User preference: Route generation to local GPU or external API."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="ai_settings")
    active_external = models.ForeignKey(ExternalAIModel, null=True, blank=True, on_delete=models.SET_NULL)
    use_external = models.BooleanField(default=False, help_text="Route requests to external API instead of local GPU.")

    def __str__(self):
        return f"AI Settings for {self.user.username}"


from django.db.models.signals import pre_save, post_save
from django.dispatch import receiver
from . import ollama_client
from . import vllm_client


@receiver(pre_save, sender=SystemConfiguration)
def track_backend_model_changes(sender, instance, **kwargs):
    """Track the old model and backend so we know what to unload, restart, or clear."""
    if instance.pk:
        try:
            old_instance = SystemConfiguration.objects.get(pk=instance.pk)
            instance._old_ollama_model = old_instance.active_ollama_model
            instance._old_vllm_model = old_instance.active_vllm_model
            instance._old_local_model = old_instance.active_local_model
            instance._old_hosting_backend = old_instance.hosting_backend
        except SystemConfiguration.DoesNotExist:
            instance._old_ollama_model = None
            instance._old_vllm_model = None
            instance._old_local_model = None
            instance._old_hosting_backend = None
    else:
        instance._old_ollama_model = None
        instance._old_vllm_model = None
        instance._old_local_model = None
        instance._old_hosting_backend = None


@receiver(post_save, sender=SystemConfiguration)
def manage_hosting_backend(sender, instance, **kwargs):
    """Unload old models, clear VRAM, and manage Docker containers for the backend."""
    if kwargs.get("raw") or not getattr(settings, "ENABLE_HOSTING_BACKEND_SYNC", True):
        return

    old_backend = getattr(instance, '_old_hosting_backend', None)
    new_backend = instance.hosting_backend

    old_ollama = getattr(instance, '_old_ollama_model', None)
    new_ollama = instance.active_ollama_model

    old_vllm = getattr(instance, '_old_vllm_model', None)
    new_vllm = instance.active_vllm_model

    # 1. Unload old Ollama model if switching away or changing models
    if old_backend == 'ollama' and old_ollama:
        if new_backend != 'ollama' or old_ollama != new_ollama:
            logger.info(f"Unloading Ollama model: {old_ollama.hf_model_id}")
            ollama_client.set_ollama_model_state(old_ollama.hf_model_id, active=False)

    # 2. Release PyTorch VRAM if switching away from in-process PyTorch
    if old_backend == 'pytorch' and new_backend != 'pytorch':
        logger.info(f"Switching from PyTorch to '{new_backend}'. Prompting inference server to release VRAM...")
        try:
            import requests
            inf_url = getattr(settings, 'INFERENCE_URL', 'http://127.0.0.1:8001/api/llm')
            requests.post(f"{inf_url.rstrip('/')}/internal/unload-vram/", timeout=5)
        except Exception as e:
            logger.debug(f"Could not signal inference server to unload VRAM: {e}")

    # If switching to PyTorch or changing active PyTorch model, prompt reload
    if new_backend == 'pytorch' and (old_backend != 'pytorch' or getattr(instance, '_old_local_model', None) != instance.active_local_model):
        logger.info("Switching to or updating PyTorch model. Prompting inference server to reload model...")
        try:
            import requests
            inf_url = getattr(settings, 'INFERENCE_URL', 'http://127.0.0.1:8001/api/llm')
            requests.post(f"{inf_url.rstrip('/')}/internal/reload-model/", timeout=10)
        except Exception as e:
            logger.debug(f"Could not signal inference server to reload PyTorch model: {e}")

    # 3. Manage Docker Containers if backend changed
    sync_warning = None
    if old_backend != new_backend:
        logger.info(f"Switching hosting backend from '{old_backend}' to '{new_backend}'")
        if new_backend == 'vllm':
            logger.info("Stopping Ollama and starting vLLM container...")
            ollama_client.stop_container()
            if new_vllm:
                ok, detail = vllm_client.start_container(new_vllm, pull_policy="never")
                if not ok:
                    sync_warning = detail
        elif new_backend == 'ollama':
            logger.info("Stopping vLLM and starting Ollama container...")
            vllm_client.stop_container()
            ok, detail = ollama_client.start_container(pull_policy="never")
            if not ok:
                sync_warning = detail
        elif new_backend in ('pytorch', 'llamacpp'):
            logger.info(f"Stopping both Ollama and vLLM containers (switching to {new_backend})...")
            ollama_client.stop_container()
            vllm_client.stop_container()

    # 4. If active backend is vLLM and model changed while backend stayed vllm
    elif new_backend == 'vllm' and old_backend == 'vllm':
        if old_vllm != new_vllm and new_vllm:
            logger.info(f"vLLM model changed to {new_vllm.name}. Restarting vLLM container...")
            ok, detail = vllm_client.start_container(new_vllm, pull_policy="never")
            if not ok:
                sync_warning = detail

    if sync_warning:
        instance._backend_sync_warning = sync_warning

    try:
        from metacognition.context_processors import clear_primary_backend_health_cache
        clear_primary_backend_health_cache()
    except Exception:
        pass

    # 5. If active backend is Ollama, and either just switched to it OR changed model
    if new_backend == 'ollama' and new_ollama:
        if old_backend != 'ollama' or old_ollama != new_ollama:
            logger.info(f"Loading Ollama model: {new_ollama.hf_model_id}")
            ollama_client.set_ollama_model_state(new_ollama.hf_model_id, active=True)


class WorkspaceArtifact(models.Model):
    """
    Federated index of files produced in `workspaces/conversations/<uuid>/` across
    single-install or multi-node clusters (WS54 Phase 3).

    Text/code/data artifacts are mirrored directly into PostgreSQL (`text_content`) so
    they stay readable even when the originating home node is powered off. Binary files
    (images, 3D meshes, PDFs) live on the executing node and are best-effort mirrored
    to the Principal or proxied on demand.
    """

    class ArtifactKind(models.TextChoices):
        TEXT = 'TEXT', 'Text / Markdown'
        IMAGE = 'IMAGE', 'Image'
        MESH_3D = 'MESH_3D', '3D Mesh'
        DOCUMENT = 'DOCUMENT', 'Document'
        CODE = 'CODE', 'Code'
        DATA = 'DATA', 'Structured Data'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name='artifacts',
        db_index=True,
    )
    task_record = models.ForeignKey(
        'verbal_tasks.TaskRecord',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='artifacts',
    )
    prompt_log = models.ForeignKey(
        PromptResponseLog,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='artifacts',
    )
    origin_node = models.ForeignKey(
        'verbal_tasks.ComputeNode',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='originated_artifacts',
    )
    relative_path = models.CharField(
        max_length=512,
        help_text="Path relative to workspaces/conversations/<conversation_id>/.",
    )
    artifact_kind = models.CharField(
        max_length=16,
        choices=ArtifactKind.choices,
        default=ArtifactKind.DATA,
        db_index=True,
    )
    media_type = models.CharField(max_length=128, default="application/octet-stream")
    size_bytes = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    text_content = models.TextField(
        blank=True,
        default="",
        help_text="PostgreSQL mirror for text/code/data artifacts (always available offline).",
    )
    mirrored_on_principal = models.BooleanField(default=False, db_index=True)
    pack_slug = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Optional Domain Pack identifier that produced this artifact.",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Workspace Artifact"
        verbose_name_plural = "Workspace Artifacts"
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['conversation', 'relative_path'],
                name='unique_artifact_per_conversation_path',
            )
        ]

    def __str__(self) -> str:
        node = self.origin_node_id or "local"
        return f"{self.relative_path} [{self.artifact_kind} @ {node}]"


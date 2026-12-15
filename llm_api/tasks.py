import logging
import threading
from django.tasks import task, TaskContext
from django.core.cache import cache
import huggingface_hub.utils
import tqdm.auto
from huggingface_hub import snapshot_download

logger = logging.getLogger(__name__)


class TaskProgressTqdm(tqdm.auto.tqdm):
    """
    Custom tqdm class that reports progress to a task state.
    Because huggingface_hub uses multiple threads/progress bars for downloading files,
    we aggregate the total bytes across all active bars.
    """

    # Global state for the current task execution to aggregate across threads
    _lock = threading.Lock()
    _active_bars = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.task_id = cache.get('current_download_task_id')

        with self._lock:
            if self.task_id not in self.__class__._active_bars:
                self.__class__._active_bars[self.task_id] = []
            self.__class__._active_bars[self.task_id].append(self)

    def update(self, n=1):
        super().update(n)
        self._report_progress()

    def close(self):
        super().close()
        # Clean up this bar
        with self._lock:
            if self.task_id in self.__class__._active_bars:
                if self in self.__class__._active_bars[self.task_id]:
                    self.__class__._active_bars[self.task_id].remove(self)
        self._report_progress()

    def _report_progress(self):
        if not self.task_id:
            return

        with self._lock:
            bars = self.__class__._active_bars.get(self.task_id, [])
            total_expected = sum(b.total for b in bars if hasattr(b, 'total') and b.total)
            total_downloaded = sum(b.n for b in bars if hasattr(b, 'n') and b.n)

        if total_expected > 0:
            percentage = min(100, int((total_downloaded / total_expected) * 100))
            cache.set(f"model_download_progress_{self.task_id}", {
                "percentage": percentage,
                "downloaded": total_downloaded,
                "total": total_expected
            }, timeout=300)


@task(takes_context=True)
def download_model_cache(context: TaskContext, hf_model_id: str):
    task_id = context.task_result.id
    logger.info(f"Starting background download for {hf_model_id} (Task ID: {task_id})")

    cache.set('current_download_task_id', task_id, timeout=3600)
    cache.set(f"model_download_progress_{task_id}", {
        "percentage": 0,
        "downloaded": 0,
        "total": 0,
        "status": "Starting..."
    }, timeout=3600)

    try:
        snapshot_download(
            repo_id=hf_model_id,
            tqdm_class=TaskProgressTqdm
        )
        cache.set(f"model_download_progress_{task_id}", {
            "percentage": 100,
            "status": "Complete"
        }, timeout=3600)
        return {"status": "Complete", "model_id": hf_model_id}
    except Exception as e:
        logger.error(f"Failed to download model {hf_model_id}: {e}")
        cache.set(f"model_download_progress_{task_id}", {
            "percentage": 0,
            "status": f"Failed: {str(e)}"
        }, timeout=3600)
        raise e
    finally:
        # Cleanup
        cache.delete('current_download_task_id')
        with TaskProgressTqdm._lock:
            if task_id in TaskProgressTqdm._active_bars:
                del TaskProgressTqdm._active_bars[task_id]


PARTIAL_FLUSH_INTERVAL_SECONDS = 2.0
PARTIAL_SNAPSHOT_INTERVAL_SECONDS = 10.0
PARTIAL_DELTA_MAX_BYTES = 5000


def get_partial_generation_key(run_id: str) -> str:
    """Returns the RuntimeFlag key storing reconnect snapshots for an in-flight generation."""
    return f"partial_gen_{run_id}"


@task
def task_generate_response(
    messages: list,
    max_new_tokens: int,
    user_id: int | None,
    run_id: str,
    log_id: str,
    parent_log_id: str | None = None,
    conversation_id: str | None = None,
    rag_selections: list | None = None
):
    """
    Background worker task to generate an LLM response asynchronously,
    flushing throttled partial deltas over PostgreSQL NOTIFY, supporting mid-generation
    cancellation via RuntimeFlag, and persisting the final PromptResponseLog.
    """
    import time
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from llm_api.ai_service import GenerationCancelledError
    from llm_api.apps import service_registry
    from llm_api.models import PromptResponseLog
    from metacognition.events import clear_cancellation_flag, is_cancelled
    from verbal_tasks.postgres_events import clear_runtime_flag, publish_pg_event, set_runtime_flag

    user = None
    if user_id:
        user = get_user_model().objects.filter(id=user_id).first()

    log = PromptResponseLog.objects.filter(id=log_id).first()
    partial_key = get_partial_generation_key(run_id)
    flush_interval = float(
        getattr(settings, "LLM_STREAM_FLUSH_INTERVAL_SECONDS", PARTIAL_FLUSH_INTERVAL_SECONDS)
    )
    snapshot_interval = float(
        getattr(settings, "LLM_STREAM_SNAPSHOT_INTERVAL_SECONDS", PARTIAL_SNAPSHOT_INTERVAL_SECONDS)
    )

    accumulated_parts: list[str] = []
    pending_delta_parts: list[str] = []
    last_flush_ts = time.monotonic()
    last_snapshot_ts = last_flush_ts

    def _on_chunk(delta: str) -> None:
        nonlocal last_flush_ts, last_snapshot_ts
        if not delta:
            return
        accumulated_parts.append(delta)
        pending_delta_parts.append(delta)

        now = time.monotonic()
        if now - last_flush_ts < flush_interval:
            return

        delta_text = "".join(pending_delta_parts)
        pending_delta_parts.clear()
        last_flush_ts = now

        delta_bytes = len(delta_text.encode("utf-8"))
        needs_snapshot = (delta_bytes > PARTIAL_DELTA_MAX_BYTES) or (
            now - last_snapshot_ts >= snapshot_interval
        )
        if needs_snapshot:
            set_runtime_flag(partial_key, "".join(accumulated_parts), ttl=600)
            last_snapshot_ts = now

        if delta_bytes > PARTIAL_DELTA_MAX_BYTES:
            publish_pg_event(
                f"verbal_events_{run_id}",
                "partial",
                {"log_id": str(log_id), "run_id": run_id, "use_snapshot": True},
            )
        else:
            publish_pg_event(
                f"verbal_events_{run_id}",
                "partial",
                {"log_id": str(log_id), "run_id": run_id, "delta": delta_text},
            )

    def _should_cancel() -> bool:
        return is_cancelled(run_id)

    try:
        [raw_response] = service_registry.ai_service.generate_response2(
            messages=messages,
            max_new_tokens=max_new_tokens,
            log_kwargs={"skip_log": True},
            user=user,
            on_chunk=_on_chunk,
            should_cancel=_should_cancel,
        )
        cleaned_response = service_registry.ai_service.clean_response(raw_response)
        output_tokens = service_registry.ai_service.count_conversation_tokens(
            [{"role": "assistant", "content": cleaned_response}]
        )

        if log:
            log.generated_response = cleaned_response
            log.output_tokens = output_tokens
            log.save(update_fields=["generated_response", "output_tokens"])

        if conversation_id and not parent_log_id:
            from llm_api.llamacpp_client import maybe_refine_conversation_title
            prompt_for_title = log.user_prompt if log else ""
            if prompt_for_title:
                maybe_refine_conversation_title(str(conversation_id), prompt_for_title)

        publish_pg_event(f"verbal_events_{run_id}", "completed", {
            "final_response": cleaned_response,
            "log_id": str(log_id),
            "run_id": run_id,
            "output_tokens": output_tokens,
            "input_tokens": log.input_tokens if log else 0,
        })

        return {
            "status": "completed",
            "log_id": str(log_id),
            "run_id": run_id,
            "output_tokens": output_tokens
        }

    except GenerationCancelledError as cancel_exc:
        partial_raw = cancel_exc.partial_text or "".join(accumulated_parts)
        cleaned_partial = service_registry.ai_service.clean_response(partial_raw) if partial_raw else ""
        final_stopped_text = (
            f"{cleaned_partial}\n\n*[Stopped by user]*" if cleaned_partial else "*[Stopped by user]*"
        )
        output_tokens = (
            service_registry.ai_service.count_conversation_tokens(
                [{"role": "assistant", "content": cleaned_partial}]
            )
            if cleaned_partial
            else 0
        )
        if log:
            log.generated_response = final_stopped_text
            log.output_tokens = output_tokens
            log.save(update_fields=["generated_response", "output_tokens"])

        clear_cancellation_flag(run_id)
        publish_pg_event(f"verbal_events_{run_id}", "cancelled", {
            "final_response": final_stopped_text,
            "log_id": str(log_id),
            "run_id": run_id,
            "output_tokens": output_tokens,
            "input_tokens": log.input_tokens if log else 0,
        })
        return {
            "status": "cancelled",
            "log_id": str(log_id),
            "run_id": run_id,
            "output_tokens": output_tokens,
        }

    except Exception as e:
        logger.error(f"Error in task_generate_response for run {run_id}: {e}")
        err_msg = f"Generation failed: {str(e)}"
        if log:
            log.generated_response = err_msg
            log.save(update_fields=["generated_response"])

        publish_pg_event(f"verbal_events_{run_id}", "error", {
            "error": err_msg,
            "log_id": str(log_id),
            "run_id": run_id
        })
        raise
    finally:
        clear_runtime_flag(partial_key)


import logging
logger = logging.getLogger(__name__)

import json
import os
import subprocess
import typing

from ninja import Router, Schema
from django.http import JsonResponse
from django.views.decorators.csrf import ensure_csrf_cookie

from uuid import uuid4
from django.http import JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import ensure_csrf_cookie

from .tasks import run_blueprint, task_run_blueprint_async, task_resume_blueprint_async
from .events import set_cancellation_flag, subscribe_blueprint_events, subscribe_blueprint_events_sync
from .datastar import DatastarSSE
from llm_api.models import PromptResponseLog, Conversation

try:
    import markdown
except ImportError:
    markdown = None

router = Router()


class BlueprintRunIn(Schema):
    blueprint_id: int
    user_prompt: str
    conversation_id: typing.Optional[str] = None
    parent_log_id: typing.Optional[str] = None
    run_id: typing.Optional[str] = None
    async_mode: bool = False

class BlueprintDispatchIn(Schema):
    blueprint_id: int
    user_prompt: str
    conversation_id: typing.Optional[str] = None

class CancelBlueprintIn(Schema):
    run_id: str

class ApproveToolIn(Schema):
    run_id: str
    thread_id: str
    tool_name: str
    blueprint_id: int
    user_prompt: typing.Optional[str] = None


@router.post("/execute_blueprint/")
@ensure_csrf_cookie
def execute_blueprint(request, payload: BlueprintRunIn):
    """
    Executes a multi-step Cognitive Blueprint via the backend executor.
    Supports async_mode=True delegating to dispatch_blueprint with task tracking.
    """
    if payload.async_mode:
        dispatch_in = BlueprintDispatchIn(
            blueprint_id=payload.blueprint_id,
            user_prompt=payload.user_prompt,
            conversation_id=payload.conversation_id
        )
        return dispatch_blueprint(request, dispatch_in)

    user_id = getattr(request.auth, 'id', None) if hasattr(request, 'auth') else None
    if not user_id and hasattr(request, 'user') and request.user.is_authenticated:
        user_id = request.user.id

    # Rewind the physical Git workspace if branching from an earlier state
    if payload.parent_log_id and payload.conversation_id:
        try:
            parent_log = PromptResponseLog.objects.get(id=payload.parent_log_id)
            if parent_log.git_commit_hash:
                conv = Conversation.objects.get(id=payload.conversation_id)
                workspace_dir = conv.get_workspace_dir()
                
                if os.path.exists(workspace_dir):
                    subprocess.run(["git", "checkout", "-f", parent_log.git_commit_hash], cwd=workspace_dir, check=True, capture_output=True)
                    logger.info(f'Rewound workspace {workspace_dir} to commit {parent_log.git_commit_hash[:7]}')
        except (PromptResponseLog.DoesNotExist, Conversation.DoesNotExist):
            pass
        except subprocess.CalledProcessError as e:
            logger.info(f'Failed to rewind workspace: {e.stderr}')

    result = run_blueprint(
        blueprint_id=payload.blueprint_id,
        user_prompt=payload.user_prompt,
        conversation_id=payload.conversation_id,
        user_id=user_id,
        parent_log_id=payload.parent_log_id,
        run_id=payload.run_id
    )
    
    if "error" in result:
        status_code = result.get("status", 400)
        return JsonResponse({"error": result["error"]}, status=status_code)
        
    return JsonResponse(result)


@router.post("/dispatch_blueprint/")
@ensure_csrf_cookie
def dispatch_blueprint(request, payload: BlueprintDispatchIn):
    """
    Asynchronously dispatches a Cognitive Blueprint execution to background task worker.
    Returns the task_id, run_id, and stream URL for Datastar SSE consumption.
    """
    user_id = getattr(request.auth, 'id', None) if hasattr(request, 'auth') else None
    if not user_id and hasattr(request, 'user') and request.user.is_authenticated:
        user_id = request.user.id

    run_id = str(uuid4())
    
    task_res = task_run_blueprint_async.enqueue(
        blueprint_id=payload.blueprint_id,
        user_prompt=payload.user_prompt,
        conversation_id=payload.conversation_id,
        user_id=user_id,
        run_id=run_id
    )

    return JsonResponse({
        "status": "dispatched",
        "task_id": str(task_res.id),
        "run_id": run_id,
        "conversation_id": payload.conversation_id,
        "stream_url": f"/api/meta/stream_blueprint/?run_id={run_id}"
    })


@router.post("/cancel_blueprint/")
@ensure_csrf_cookie
def cancel_blueprint(request, payload: CancelBlueprintIn):
    """
    Cancels an active blueprint run by setting the PostgreSQL runtime cancellation flag.
    """
    set_cancellation_flag(payload.run_id)
    return JsonResponse({
        "status": "cancellation_requested",
        "run_id": payload.run_id
    })


@router.post("/approve_tool/")
@ensure_csrf_cookie
def approve_tool(request, payload: ApproveToolIn):
    """
    Authorizes a pending tool execution and resumes the suspended LangGraph checkpoint.
    """
    task_resume_blueprint_async.enqueue(
        blueprint_id=payload.blueprint_id,
        thread_id=payload.thread_id,
        run_id=payload.run_id,
        approved_tool=payload.tool_name,
        user_prompt=payload.user_prompt
    )
    return JsonResponse({
        "status": "resumed",
        "run_id": payload.run_id,
        "approved_tool": payload.tool_name
    })


_SSE_BLUEPRINT_TIMEOUT_SECONDS = 600.0


def _load_blueprint_stream_context(log_id: typing.Optional[str]):
    """
    Fetches `(target_bp, completed_text, input_tokens, output_tokens)` for `log_id`.
    `completed_text` is non-None only if `PromptResponseLog.generated_response` has
    transitioned out of the `<div id="blueprint-exec-..."` placeholder.
    """
    if not log_id:
        return None, None, None, None
    try:
        log = PromptResponseLog.objects.filter(id=log_id).select_related("blueprint").first()
    except Exception:
        return None, None, None, None
    if not log:
        return None, None, None, None

    target_bp = log.blueprint
    if log.generated_response and not log.generated_response.startswith('<div id="blueprint-exec-'):
        return target_bp, log.generated_response, log.input_tokens, log.output_tokens
    return target_bp, None, log.input_tokens, log.output_tokens


def _is_blueprint_task_unclaimed_ready(run_id: str) -> bool:
    """Returns True if the background task for `run_id` is still sitting unclaimed in `READY` status."""
    if not run_id:
        return False
    try:
        from verbal_tasks.models import TaskRecord, TaskRecordStatus

        task = TaskRecord.objects.filter(kwargs_json__run_id=run_id).order_by("-enqueued_at").first()
        return bool(task and task.status == TaskRecordStatus.READY)
    except Exception:
        return False


def _scoped_id(base: str, run_id: str) -> str:
    return f"{base}-{run_id}" if run_id else base


def _stream_signal_key(run_id: str) -> str:
    import re
    return f"isStreaming_{re.sub(r'[^a-zA-Z0-9_]', '_', str(run_id))}" if run_id else "isStreaming"


def _render_blueprint_completed_frames(
    final_resp: str,
    log_id: typing.Optional[str],
    target_bp,
    completed_step_names: list[str],
    failed_step_names: list[str],
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    route_to: str | None = None,
    run_id: str = "",
) -> list[str]:
    from .visualizer import render_blueprint_visualizer_html

    final_id = _scoped_id("blueprint-final-response", run_id)
    status_id = _scoped_id("blueprint-status", run_id)
    viz_id = _scoped_id("blueprint-visualizer", run_id)
    sig_key = _stream_signal_key(run_id)

    html = (
        markdown.markdown(final_resp, extensions=['fenced_code', 'tables', 'nl2br', 'sane_lists'])
        if markdown
        else final_resp
    )
    frag = f"""<div id="{final_id}" class="response-content">
                    <div class="markdown-body">{html}</div>
                </div>"""
    awaiting_reply = route_to == "USER_INPUT_REQUIRED"
    if awaiting_reply:
        status_frag = (
            f"""<div id="{status_id}" class="agent-step" """
            """style="font-size: 0.78rem; color: var(--text-muted); padding: 4px 8px;">"""
            """💬 Awaiting your reply</div>"""
        )
    else:
        status_frag = f"""<div id="{status_id}" class="agent-step completed" style="display: none;"></div>"""

    frames = [
        DatastarSSE.patch_elements(frag, selector=f"#{final_id}", mode="morph"),
        DatastarSSE.patch_elements(status_frag, selector=f"#{status_id}", mode="morph"),
    ]
    if target_bp:
        viz_html = render_blueprint_visualizer_html(
            target_bp,
            completed_steps=completed_step_names,
            active_step=None,
            failed_steps=failed_step_names,
            element_id=viz_id,
        )
        if viz_html:
            frames.append(DatastarSSE.patch_elements(viz_html, selector=f"#{viz_id}", mode="morph"))

    if log_id and output_tokens is not None:
        out_frag = f'<span id="token-out-{log_id}" style="color: var(--text-main); font-weight: 600;">{output_tokens}</span>'
        frames.append(DatastarSSE.patch_elements(out_frag, selector=f"#token-out-{log_id}", mode="morph"))
    if log_id and input_tokens is not None:
        in_frag = f'<span id="token-in-{log_id}" style="color: var(--text-main); font-weight: 600;">{input_tokens}</span>'
        frames.append(DatastarSSE.patch_elements(in_frag, selector=f"#token-in-{log_id}", mode="morph"))

    # Refresh the Demo UI Workspace Files panel if the blueprint wrote any workspace documents
    if log_id:
        try:
            from django.template.loader import render_to_string
            from demo_ui.views import _get_workspace_files_list

            log_obj = PromptResponseLog.objects.select_related("conversation").filter(id=log_id).first()
            if log_obj and log_obj.conversation:
                ws_files = _get_workspace_files_list(log_obj.conversation)
                if ws_files:
                    ws_html = render_to_string(
                        "demo_ui/workspace_files.html",
                        {"files": ws_files, "conversation_id": str(log_obj.conversation.id)},
                    )
                    frames.append(
                        DatastarSSE.patch_elements(ws_html, selector="#workspace-files-container", mode="morph")
                    )
        except Exception as exc:
            logger.debug("Skipping workspace-files SSE refresh for log %s: %s", log_id, exc)

    signals = {
        "isStreaming": False,
        "status": "awaiting_input" if awaiting_reply else "completed",
    }
    signals[sig_key] = False
    frames.append(DatastarSSE.patch_signals(signals))
    return frames


def _render_blueprint_event_frames(
    run_id: str,
    event_type: str,
    payload: dict,
    target_bp,
    completed_step_names: list[str],
    failed_step_names: list[str],
) -> tuple[list[str], bool]:
    """
    Renders non-completion blueprint SSE frames (`step_started`, `approval_required`,
    `step_completed`, `cancelled`, `error`). Returns `(frames, should_stop)`.
    """
    from .visualizer import render_blueprint_visualizer_html

    status_id = _scoped_id("blueprint-status", run_id)
    viz_id = _scoped_id("blueprint-visualizer", run_id)
    approval_id = _scoped_id("tool-approval-container", run_id)
    monologue_id = _scoped_id("monologue-stream", run_id)
    summary_id = _scoped_id("thinking-trace-summary", run_id)
    sig_key = _stream_signal_key(run_id)

    frames: list[str] = []
    if event_type == "step_started":
        step_name = payload.get("step_name", "")
        step_count = payload.get("step_count", 0)
        frag = f"""<div id="{status_id}" class="agent-step active">
                    <span class="badge">Step {step_count}</span>
                    <strong>Executing: {step_name}</strong>
                </div>"""
        frames.append(DatastarSSE.patch_elements(frag, selector=f"#{status_id}", mode="morph"))
        frames.append(DatastarSSE.patch_signals({"currentStep": step_name, "stepCount": step_count}))
        if target_bp:
            viz_html = render_blueprint_visualizer_html(
                target_bp,
                completed_steps=completed_step_names,
                active_step=step_name,
                failed_steps=failed_step_names,
                element_id=viz_id,
            )
            if viz_html:
                frames.append(DatastarSSE.patch_elements(viz_html, selector=f"#{viz_id}", mode="morph"))
        return frames, False

    if event_type == "approval_required":
        tool_name = payload.get("tool_name", "")
        tool_args = payload.get("tool_args", {})
        tool_desc = payload.get("tool_description", "")
        thread_id = payload.get("thread_id", "")
        step_id = payload.get("step_id", 0)
        card_html = f"""<div id="tool-approval-card-{run_id}" class="approval-card pending">
                    <h4>⚠️ Approval Required for Tool: <code>{tool_name}</code></h4>
                    <p>{tool_desc}</p>
                    <pre><code>{json.dumps(tool_args, indent=2)}</code></pre>
                    <div class="actions">
                        <button data-on-click="@post('/api/meta/approve_tool/', {{run_id: '{run_id}', thread_id: '{thread_id}', tool_name: '{tool_name}', blueprint_id: {step_id}}})" class="btn-approve">Approve & Continue</button>
                        <button data-on-click="@post('/api/meta/cancel_blueprint/', {{run_id: '{run_id}'}})" class="btn-cancel">Cancel Run</button>
                    </div>
                </div>"""
        frames.append(DatastarSSE.patch_elements(card_html, selector=f"#{approval_id}", mode="morph"))
        frames.append(DatastarSSE.patch_signals({"requiresApproval": True, "pendingTool": tool_name}))
        return frames, False

    if event_type == "step_completed":
        step_name = payload.get("step_name", "")
        output = payload.get("output", "")
        route_to = payload.get("route_to", "")
        if route_to == "FAILURE":
            failed_step_names.append(step_name)
        else:
            completed_step_names.append(step_name)

        step_num = len(completed_step_names) + len(failed_step_names)
        icon = "❌" if route_to == "FAILURE" else "✅"
        out_html = markdown.markdown(output, extensions=['fenced_code', 'tables', 'nl2br', 'sane_lists']) if markdown else output
        frag = f"""<div class="thinking-step-item">
                    <div class="thinking-step-header">
                        <span class="thinking-step-badge">{icon} Step {step_num}</span>
                        <strong>{step_name}</strong>
                    </div>
                    <div class="thinking-step-body">{out_html}</div>
                </div>"""
        frames.append(DatastarSSE.patch_elements(frag, selector=f"#{monologue_id}", mode="append"))
        summary_frag = f"""<summary class="thinking-trace-summary" id="{summary_id}">💭 Thinking Trace ({step_num} step{'s' if step_num != 1 else ''})</summary>"""
        frames.append(DatastarSSE.patch_elements(summary_frag, selector=f"#{summary_id}", mode="morph"))
        return frames, False

    if event_type == "cancelled":
        frag = f"""<div id="{status_id}" class="agent-step cancelled">
                    <span class="badge badge-cancelled">Cancelled</span>
                    <strong>Execution halted by user.</strong>
                </div>"""
        frames.append(DatastarSSE.patch_elements(frag, selector=f"#{status_id}", mode="morph"))
        signals = {"isStreaming": False, "status": "cancelled"}
        signals[sig_key] = False
        frames.append(DatastarSSE.patch_signals(signals))
        return frames, True

    if event_type == "error":
        err_msg = payload.get("error", "Unknown error")
        frag = f"""<div id="{status_id}" class="agent-step error">
                    <span class="badge badge-error">Error</span>
                    <strong>{err_msg}</strong>
                </div>"""
        frames.append(DatastarSSE.patch_elements(frag, selector=f"#{status_id}", mode="morph"))
        signals = {"isStreaming": False, "status": "error"}
        signals[sig_key] = False
        frames.append(DatastarSSE.patch_signals(signals))
        return frames, True

    return frames, False


@router.get("/stream_blueprint/")
def stream_blueprint(request, run_id: str, log_id: typing.Optional[str] = None):
    """
    Server-Sent Events (SSE) streaming endpoint using the Datastar protocol.
    Uses native async `psycopg` LISTEN under Granian ASGI (and sync LISTEN under WSGI) with
    a 600s timeout, `: keepalive` heartbeats, and untruncated `PromptResponseLog` recovery.
    """
    from asgiref.sync import sync_to_async
    from .visualizer import render_blueprint_visualizer_html

    viz_id = _scoped_id("blueprint-visualizer", run_id)
    status_id = _scoped_id("blueprint-status", run_id)
    sig_key = _stream_signal_key(run_id)

    def sync_event_generator():
        yield DatastarSSE.merge_signals({
            "isStreaming": True,
            sig_key: True,
            "runId": run_id,
            "status": "running",
        })

        target_bp, completed_text, in_tok, out_tok = _load_blueprint_stream_context(log_id)
        completed_step_names: list[str] = []
        failed_step_names: list[str] = []

        if target_bp:
            init_viz = render_blueprint_visualizer_html(
                target_bp, completed_steps=(), active_step=None, element_id=viz_id
            )
            if init_viz:
                yield DatastarSSE.patch_elements(init_viz, selector=f"#{viz_id}", mode="morph")

        if completed_text is not None:
            for frame in _render_blueprint_completed_frames(
                completed_text, log_id, target_bp, completed_step_names, failed_step_names, in_tok, out_tok, run_id=run_id
            ):
                yield frame
            return

        terminal_sent = False
        for event_data in subscribe_blueprint_events_sync(run_id, timeout=_SSE_BLUEPRINT_TIMEOUT_SECONDS):
            event_type = event_data.get("event")
            payload = event_data.get("data", {})

            if event_type == "completed":
                _bp, db_text, db_in, db_out = _load_blueprint_stream_context(log_id)
                final_resp = db_text if db_text is not None else payload.get("final_response", "")
                for frame in _render_blueprint_completed_frames(
                    final_resp,
                    log_id,
                    target_bp or _bp,
                    completed_step_names,
                    failed_step_names,
                    db_in,
                    db_out,
                    route_to=payload.get("route_to"),
                    run_id=run_id,
                ):
                    yield frame
                terminal_sent = True
                break

            if event_type == "heartbeat":
                yield DatastarSSE.keepalive()
                _bp, db_text, db_in, db_out = _load_blueprint_stream_context(log_id)
                if db_text is not None:
                    for frame in _render_blueprint_completed_frames(
                        db_text, log_id, target_bp or _bp, completed_step_names, failed_step_names, db_in, db_out, run_id=run_id
                    ):
                        yield frame
                    terminal_sent = True
                    break
                if _is_blueprint_task_unclaimed_ready(run_id):
                    queued_frag = (
                        f'<div id="{status_id}" class="agent-step active">'
                        '<span class="badge">Queued</span>'
                        '<strong>Task queued in database — waiting for background task worker '
                        '(run ./start_background_services.sh)...</strong></div>'
                    )
                    yield DatastarSSE.patch_elements(queued_frag, selector=f"#{status_id}", mode="morph")
                continue

            frames, should_stop = _render_blueprint_event_frames(
                run_id, event_type, payload, target_bp, completed_step_names, failed_step_names
            )
            for frame in frames:
                yield frame
            if should_stop:
                terminal_sent = True
                break

        if not terminal_sent:
            _bp, db_text, db_in, db_out = _load_blueprint_stream_context(log_id)
            if db_text is not None:
                for frame in _render_blueprint_completed_frames(
                    db_text, log_id, target_bp or _bp, completed_step_names, failed_step_names, db_in, db_out, run_id=run_id
                ):
                    yield frame

    async def async_event_generator():
        load_ctx_async = sync_to_async(_load_blueprint_stream_context, thread_sensitive=True)
        render_viz_async = sync_to_async(render_blueprint_visualizer_html, thread_sensitive=True)
        render_event_async = sync_to_async(_render_blueprint_event_frames, thread_sensitive=True)
        render_complete_async = sync_to_async(_render_blueprint_completed_frames, thread_sensitive=True)
        check_ready_async = sync_to_async(_is_blueprint_task_unclaimed_ready, thread_sensitive=True)

        yield DatastarSSE.merge_signals({
            "isStreaming": True,
            sig_key: True,
            "runId": run_id,
            "status": "running",
        })

        target_bp, completed_text, in_tok, out_tok = await load_ctx_async(log_id)
        completed_step_names: list[str] = []
        failed_step_names: list[str] = []

        if target_bp:
            init_viz = await render_viz_async(
                target_bp, completed_steps=(), active_step=None, element_id=viz_id
            )
            if init_viz:
                yield DatastarSSE.patch_elements(init_viz, selector=f"#{viz_id}", mode="morph")

        if completed_text is not None:
            for frame in await render_complete_async(
                completed_text, log_id, target_bp, completed_step_names, failed_step_names, in_tok, out_tok, run_id=run_id
            ):
                yield frame
            return

        terminal_sent = False
        async for event_data in subscribe_blueprint_events(run_id, timeout=_SSE_BLUEPRINT_TIMEOUT_SECONDS):
            event_type = event_data.get("event")
            payload = event_data.get("data", {})

            if event_type == "completed":
                _bp, db_text, db_in, db_out = await load_ctx_async(log_id)
                final_resp = db_text if db_text is not None else payload.get("final_response", "")
                for frame in await render_complete_async(
                    final_resp,
                    log_id,
                    target_bp or _bp,
                    completed_step_names,
                    failed_step_names,
                    db_in,
                    db_out,
                    route_to=payload.get("route_to"),
                    run_id=run_id,
                ):
                    yield frame
                terminal_sent = True
                break

            if event_type == "heartbeat":
                yield DatastarSSE.keepalive()
                _bp, db_text, db_in, db_out = await load_ctx_async(log_id)
                if db_text is not None:
                    for frame in await render_complete_async(
                        db_text, log_id, target_bp or _bp, completed_step_names, failed_step_names, db_in, db_out, run_id=run_id
                    ):
                        yield frame
                    terminal_sent = True
                    break
                if await check_ready_async(run_id):
                    queued_frag = (
                        f'<div id="{status_id}" class="agent-step active">'
                        '<span class="badge">Queued</span>'
                        '<strong>Task queued in database — waiting for background task worker '
                        '(run ./start_background_services.sh)...</strong></div>'
                    )
                    yield DatastarSSE.patch_elements(queued_frag, selector=f"#{status_id}", mode="morph")
                continue

            frames, should_stop = await render_event_async(
                run_id, event_type, payload, target_bp, completed_step_names, failed_step_names
            )
            for frame in frames:
                yield frame
            if should_stop:
                terminal_sent = True
                break

        if not terminal_sent:
            _bp, db_text, db_in, db_out = await load_ctx_async(log_id)
            if db_text is not None:
                for frame in await render_complete_async(
                    db_text, log_id, target_bp or _bp, completed_step_names, failed_step_names, db_in, db_out, run_id=run_id
                ):
                    yield frame

    return DatastarSSE.streaming_response(request, sync_event_generator, async_event_generator)


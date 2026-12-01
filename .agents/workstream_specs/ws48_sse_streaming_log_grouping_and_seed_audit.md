# WS48: Live Datastar SSE Streaming Under Granian ASGI, TURN/TRACE Conversation Log Grouping, Seed Blueprint Evaluation Audit, and Restricted-Mode 500 Fixes

**Date**: 2026-12-01  
**Branch**: `feat/ws48-sse-streaming-log-grouping-and-seed-audit`  
**Status**: Completed  

## 1. Problem Statement & Root Causes

### Phase 1A — Live Datastar SSE Responses & Thinking Traces Never Flush in Production
1. **Hardcoded `30.0s` Listener Timeout**:
   - `subscribe_pg_events_sync` / `subscribe_pg_events_async` (`verbal_tasks/postgres_events.py`) and `subscribe_blueprint_events_sync` / `subscribe_blueprint_events` (`metacognition/events.py`) defaulted to `timeout=30.0`, causing any Gemma 4 12B generation or multi-step blueprint exceeding 30 seconds to close its SSE stream before `"completed"` arrived.
2. **Synchronous Generator Buffering Under `granian --interface asgi`**:
   - Passing a synchronous `def` generator to `StreamingHttpResponse` under `ASGIRequest` triggered `await sync_to_async(list)(self.streaming_content)`, buffering all SSE frames until exit.
3. **`pg_notify` 8 KB Payload Ceiling & Transient Spinner HTML Persisted to DB**:
   - `_serialize_pg_envelope` truncates `pg_notify` payloads above 7.5 KB; SSE endpoints must recover untruncated `PromptResponseLog.generated_response` from PostgreSQL.
   - `demo_ui/views.py` previously stored `<div id="gen-stream-...">` / `<div id="blueprint-exec-...">` spinner HTML directly into `PromptResponseLog.generated_response`.

### Phase 1B — Blueprint Replies Buried in Thinking Trace (`TURN` vs `TRACE` Grouping & Parent Lineage)
1. `group_conversation_logs_for_display()` ignored `LogKind` (`TURN` vs `TRACE`), selecting `run_logs[-1]` (the Evaluator's `TRACE` JSON) as the main bubble, burying the `TURN` reply in `💭 Thinking Trace`, and collapsing multiple turns of interactive blueprints (`"Grill me!"`) into one bubble.
2. `send_message` attached `parent_log` without filtering `log_kind='TURN'`, and `branch_conversation` omitted `log_kind`.

### Phase 2 — `"Grill me!"` Off-by-One Lag (`p1 → r1, p2 → r1, p3 → r2`), Checkpointer Deadlock & `seed.py` Audit
1. **`_intercept_failure` Missing `"_action"` Suffix**:
   - `metacognition/compiler.py:_intercept_failure` set `resume_to = f"step_{root_mapping.get(step.id)}"` instead of `f"step_{root_mapping.get(step.id)}_action"`. On Turn 2 (`p2`), `interrupt_node` routed to a nonexistent node (`step_<id>`), skipped the LLM completely, and returned Turn 1's cached `r1` a second time (`p1 → r1, p2 → r1, p3 → r2`).
2. **LangGraph `BackgroundExecutor` Two-Connection PostgreSQL Deadlock**:
   - LangGraph's `BackgroundExecutor` ran `DjangoCheckpointer.put_writes` on a worker thread (`conn_worker`) while `graph.update_state` wrote the resumed `AgentCheckpoint` row on the caller's thread (`conn_main`). Inside `TestCase` or `transaction.atomic()`, `conn_worker` could not see `conn_main`'s uncommitted row and deadlocked indefinitely on PostgreSQL's unique index while `conn_main` waited on `BackgroundExecutor.__exit__`. Fixed in `metacognition/checkpointer.py:_db_scope()` by isolating `AgentCheckpoint` operations onto dedicated autocommit connections and closing worker thread connections on exit.
3. **Canonical `seed.py` Family Audit**:
   - Audited and remediated `"Grill me!"` (single `Grill User` self-loop with user-only stop `evaluation_criteria`), `The Architect`, `StrategicPlan`, `Reasoning with Code Sandbox`, `Escalation of Effort`, `Propose Blueprint`, `LintGripsEdge`, `LintGripsNode`, `EvaluateConceptNeighbors`, `EvaluateCrossDomain`, `Grips Stub Filler`, and `NM_*` queue loops.

### Phase 3 — Production HTTP 500s on `/admin/benchmarking/scenariogroup/` and `/wiki/`
1. **`/admin/benchmarking/scenariogroup/`**:
   - Unescaped `%` in `@admin.action(description="... (85% Train / 15% Val)")` and `"... (100% Train)"` (`benchmarking/admin.py`) crashed `ModelAdmin._get_choice_description` (`action.plural_description % model_format_dict(self.opts)`) with `ValueError: unsupported format character 'T'`.
2. **`/wiki/` in Restricted Mode & Symlinked `workspaces`**:
   - `get_wiki_reflog()` ran `subprocess.run(['git', 'log', ...], cwd=str(wiki_root))` unconditionally, raising `FileNotFoundError` when `/srv/reason/shared/workspaces/grips_okf` had not been created on Restricted-mode servers.
   - `assert_safe_path()` resolved symlinks (`get_wiki_root().resolve()`) whereas `get_page_content_and_sha()`, `save_and_commit_page()`, `get_page_history()`, and `get_page_diff()` used unresolved `get_wiki_root()`, raising `ValueError: ... is not in the subpath` whenever `/srv/reason/app/workspaces` was symlinked to `/srv/reason/shared/workspaces`.

## 2. Summary of Changes
- **Dual-Mode ASGI/WSGI SSE & Clean DB Storage**: `metacognition/datastar.py`, `verbal_tasks/postgres_events.py`, `metacognition/events.py`, `demo_ui/views.py`, `templates/demo_ui/chat_message.html`, `llm_api/models.py`, `metacognition/api.py`, `benchmarking/views.py`, `work_organisation/api.py`, `verbal_config/broadcast_views.py`.
- **`"Grill me!"` Resume Routing, Sync Checkpointer Durability & `seed.py` Audit**: `metacognition/compiler.py`, `metacognition/tasks.py`, `metacognition/tool_executor.py`, `metacognition/seed.py`.
- **Admin `%` Escaping & Restricted/Symlinked `/wiki/` Resilience**: `benchmarking/admin.py`, `grips/wiki_service.py`, `grips/wiki_views.py`.
- **Automated Regression Suites**: `demo_ui/tests.py`, `metacognition/tests.py`, `grips/tests.py`, `benchmarking/tests.py`.

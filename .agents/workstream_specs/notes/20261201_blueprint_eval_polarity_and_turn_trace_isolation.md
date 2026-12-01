# Blueprint `_call`/`_eval` Polarity, Sync Checkpointer Durability & `TURN`/`TRACE` Isolation

## Timestamp
2026-12-01 11:28:00 AEDT

## User says
"I think we should make some lessons-learned notes. What do you think summarises or connects these recent issues and fixes for them?"

## Current context
While remediating `demo_ui` conversation rendering, `"Grill me!"`, and canonical `seed.py` blueprints in WS46–WS48, three connected architectural seams emerged: (1) incomplete discriminator isolation (`TURN` vs `TRACE` logs and transient spinner markup), (2) blurred polarity/routing between `_action`, `_eval`, and `interrupt_node` resume targets, and (3) thread-local Django DB connection mismatches when LangGraph defaults to background async checkpointing.

## What needs to be done
Apply these **enduring design invariants** whenever authoring or reviewing Django models, `demo_ui` views, or `metacognition` blueprints:
1. **Single Source of Truth, Clean Database Text & Strict `TURN` vs. `TRACE` Isolation**:
   - Never persist transient UI spinner/streaming HTML (`<div id="gen-stream-...">` / `<div id="blueprint-exec-...">`) into `PromptResponseLog.generated_response` in PostgreSQL; keep `generated_response=""` until actual assistant text arrives, attach streaming markup only on transient view attributes (`log.html_response`), and surface an explicit inline notice when a `TaskRecord` remains unclaimed (`status=READY`) because `runtaskworker` is offline.
   - Every query, UI grouping pass (`group_conversation_logs_for_display`), and `parent_log` attachment (`send_message`) on `PromptResponseLog` must explicitly discriminate `LogKind.TURN` (public conversational turns) from `LogKind.TRACE` (internal `_action` and `_eval` step records). Never assume `logs.order_by('-created_at').last()` is the user-facing turn, never collapse multiple `TURN` rows of an interactive blueprint into one bubble, and always preserve `log_kind` when cloning/branching conversations.
2. **Unambiguous `_eval` Polarity, `_action` Resume Targets & Sync Checkpointer Durability**:
   - A single-step conversational loop such as `"Grill me!"` (`Grill User`, `on_failure_step = grill_step`, `on_success_step = None`, `is_autonomous=False`) produces **intermediate turn replies** (each containing a clarifying question), not a terminal `"FinalResponse"` on every turn.
   - When the user has not asked to stop, `_eval` must return `passed=False`, which `_intercept_failure` translates into `route_to = "USER_INPUT_REQUIRED"` and `resume_to = f"step_{canonical_id}_action"` (must always include `"_action"` to match LangGraph node registration!)—suspending the LangGraph checkpoint for the next user message while **immediately presenting that single step's question to the user in the main chat bubble** (`status="awaiting_input"`). Only when the user's latest message explicitly ends the interview (e.g. `"That's enough"`) does `Grill User` summarize the elicited details and `_eval` return `passed=True` to conclude the loop.
   - Isolate `DjangoCheckpointer` (`AgentCheckpoint`) reads/writes onto dedicated autocommit connections (`metacognition/checkpointer.py:_db_scope()`) and close worker-thread connections on exit so `graph.update_state` on an uncommitted transaction (`TestCase` or `transaction.atomic()`) never holds PostgreSQL unique-index locks against LangGraph's `BackgroundExecutor` `put_writes` threads or leaks idle pool connections.
   - Escape literal `%` as `%%` in all Django `@admin.action(description=...)` strings (`ModelAdmin._get_choice_description` interpolates `% model_format_dict(self.opts)`), and always `.resolve()` workspace roots consistently when `workspaces` may be symlinked in production (`/srv/reason/app/workspaces -> /srv/reason/shared/workspaces`).
3. **Terminal Deliverables vs. Meta-Critique & "No Silent Pass" on Side-Effects**:
   - If a verification/critique step is the terminal node of a user-facing blueprint (`StrategicPlan`, `Computational Logic`), its `system_prompt` must instruct presenting the **complete verified artifact** to the user when valid.
   - Any step whose purpose is executing code (`python_sandbox`) or mutating state (`create_blueprint`, `update_node_narrative`, `update_edge_justification`, `evaluate_*_tool`) must have the declared `ToolDefinition` attached in `available_tools` and gate `evaluation_criteria` on error-free tool execution (`RC=0`), while classification evaluators (`EvaluateCrossDomain`) must accept well-justified negative findings (`is_related=False`).

## Tags
metacognition, demo_ui, llm_api, grips, benchmarking, seed, compiler, checkpointer, grill_me, evaluation_criteria, log_kind, state_tree, single_source_of_truth, lessons_learned, enduring

## Status
enduring

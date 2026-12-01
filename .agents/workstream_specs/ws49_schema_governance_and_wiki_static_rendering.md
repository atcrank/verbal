# WS49: Schema Action Governance Enforcement, Admin Lockdown Labeling, and Grips Wiki Static/Content Rendering

**Date**: 2026-12-01  
**Branch**: `feat/ws49-schema-governance-and-wiki-static-rendering`  
**Status**: Completed  

## 1. Problem Statement & Root Causes

### 1A — `SCHEMA_ACTION_HANDLERS` Governance Bypass & Unlabeled Blocked Tools in Django Admin
1. **Schema-Driven Execution & Self-Modification Bypass (`ExecutionPlan`, `PromptVariant`, `CognitiveBlueprintProposal`)**:
   - In `metacognition/seed.py`, `"handle_execution_plan"` was classified as `("READ_ONLY", "STANDARD")` instead of `("CODE_EXECUTION", "TRUSTED")`.
   - When a `ReasoningStep` uses `output_schema = ExecutionPlan` (e.g. `ExecutionPlan`, `Scientific Inquiry`), `metacognition/compiler.py` dispatches `SCHEMA_ACTION_HANDLERS["ExecutionPlan"]` -> `handle_execution_plan` -> `_tool_write_file` / `_tool_execute_script` (`POST /execute` on the sandbox container) without checking `ALLOW_MODEL_CODE_EXECUTION` or user clearance.
   - Similarly, `PromptVariant` (`create_prompt_variant`) and `CognitiveBlueprintProposal` (`handle_blueprint_proposal`) mutate `ReasoningStep` / `CognitiveBlueprint` without checking `ALLOW_AGENT_SELF_MODIFICATION`.
   - `evaluate_blueprint_governance()` (`metacognition/governance.py`) inspected only `step.available_tools`, omitting `step.output_schema`, so schema-driven code-execution or self-modification blueprints were not marked `🔒 Locked` under `RESTRICTED` / `AIR_GAPPED` mode.
2. **Unlabeled Clamped Tools in Django Admin (`metacognition/admin.py`)**:
   - `ReasoningStepInline` displayed `available_tools` and `output_schema` choices with no visual indication when a tool or schema is blocked by the active host lockdown policy (`RESTRICTED` / `AIR_GAPPED`), making it appear selectable/active without warning.

### 1B — Deployed Grips Wiki Page Content, `crepe.css` `@import` Errors, and `crepe.bundle.mjs` MIME Rejection
1. **Grips Wiki Page Content Rendering (`grips/wiki_service.py`, `templates/grips/wiki/page.html`, `grips/admin.py`)**:
   - Unexported `ConceptNode` lookups needed case-insensitive/slugified fallback plus structured claims rendering; unexported `Document` (`doc-<id>`) and `Reference` (`ref-<id>`) pages returned empty `body = ''` when `workspaces/grips_okf` had not been exported to disk.
   - `templates/grips/wiki/page.html` was missing the opening `<div class="meta-badges">` tag (while keeping its closing `</div>`), prematurely closing `.header-meta-row`, `.page-header`, and `.page-wrapper` before `#view-mode`, and lacked an explicit `<h1>` title header when body markdown had no `#` H1 or when rendering empty/new pages.
   - `ConceptNodeAdmin.rendered_narrative` (`grips/admin.py`) hardcoded `background-color: #f9f9f9` without setting dark foreground text color, rendering light-on-light invisible preview text in Django's dark-mode Admin.
2. **`crepe.css` Mid-File Bare `@import` Rules (`static/vendor/milkdown/crepe.css`, `templates/grips/wiki/base_wiki.html`)**:
   - `static/vendor/milkdown/crepe.css` contained four unbundled bare npm `@import` directives mid-stylesheet (`@milkdown/kit/prose/gapcursor/...`, `prosemirror-virtual-cursor/...`, `katex/dist/katex.min.css`, `@milkdown/kit/prose/tables/...`), triggering browser CSS `@import` placement errors and broken sub-imports.
3. **`crepe.bundle.mjs` `application/octet-stream` MIME Rejection Under Nginx `nosniff`**:
   - Standard Debian/Ubuntu `/etc/nginx/mime.types` maps `.js` to `application/javascript` but omits `.mjs`, falling back to `default_type application/octet-stream`. Combined with `add_header X-Content-Type-Options "nosniff" always;`, browsers strictly reject `<script type="module">` imports of `.mjs` bundles, aborting the entire `<script type="module">` block in `page.html` before edit/cancel listeners attach.

## 2. Implementation Plan

1. **Unified Tool + Schema Governance (`metacognition/governance.py`, `metacognition/compiler.py`, `metacognition/actions.py`, `metacognition/seed.py`)**:
   - Add `SCHEMA_GOVERNANCE_REQUIREMENTS` and `is_schema_action_permitted(schema_name, user)` in `metacognition/governance.py`, and include `step.output_schema` in `evaluate_blueprint_governance()`.
   - Enforce `is_schema_action_permitted()` in `metacognition/compiler.py` (both before running steps with blocked `output_schema` and before invoking `SCHEMA_ACTION_HANDLERS`) and directly inside `handle_execution_plan`, `_tool_execute_script`, `python_sandbox`, `create_prompt_variant`, and `handle_blueprint_proposal` in `metacognition/actions.py`.
   - Reclassify `"handle_execution_plan"` to `("CODE_EXECUTION", "TRUSTED")` in `metacognition/seed.py`.
2. **Django Admin Governance Labels (`metacognition/admin.py`)**:
   - Annotate `available_tools` and `output_schema` form choices in `ReasoningStepInline` / `ReasoningStepAdmin` with `🔒 [BLOCKED in <MODE>]` when clamped by the active host policy, register `ToolDefinitionAdmin` with governance columns (`capability_category`, `required_clearance`, `host_policy_status`), and emit an admin warning banner if a saved blueprint references clamped tools/schemas.
3. **Grips Wiki Content & Asset Hardening (`grips/wiki_service.py`, `grips/admin.py`, `templates/grips/wiki/`, `static/vendor/milkdown/`, `deploy/fabric_deploy.py`, `verbal_config/settings.py`)**:
   - Synthesize full PostgreSQL fallback pages in `get_page_content_and_sha()` for `ConceptNode` (case-insensitive slug + structured claims), `Document` (`doc-<id>`), and `Reference` (`ref-<id>`), fix `page.html` tag nesting + `<h1>` header + structured claims display, and fix dark-mode text contrast in `ConceptNodeAdmin.rendered_narrative`.
   - Remove the four mid-file `@import` directives from `static/vendor/milkdown/crepe.css`, inline the ProseMirror gapcursor / virtual-cursor / table rules, and link vendored `vendor/katex/katex.min.css` directly in `base_wiki.html`.
   - Provide `static/vendor/milkdown/crepe.bundle.js` (alongside `crepe.bundle.mjs`), switch `page.html` to lazy dynamic `await import("{% static 'vendor/milkdown/crepe.bundle.js' %}")` inside `#btn-toggle-edit` (preserving textarea fallback even on asset load errors), add `.mjs -> text/javascript` to `generate_nginx_conf()` in `deploy/fabric_deploy.py`, and register `.mjs` in Python `mimetypes` in `verbal_config/settings.py`.
   - Add `"📤 Export OKF Workspace (Write Markdown & Git Commit)"` (`export_okf_workspace_action`) on both `DomainAdmin` and `ConceptNodeAdmin` (runnable with or without row checkboxes selected via `_OKFWorkspaceExportAdminMixin`), and harden `export_okf.py` with `get_wiki_root().resolve()`, explicit Git author/committer environment variables + `-c safe.directory=...` for `ProtectHome=yes` workers, and preservation of human-annotated `doc-*`/`ref-*` wiki pages unless `--overwrite-docs` is passed.

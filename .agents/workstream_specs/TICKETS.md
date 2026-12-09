# Project Tickets

- [x] [Improvement] Investigate workspace janitor and reuse empty workspaces (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260731_janitor_cleanup.md)
  *Summary*: The workspace janitor function reports deleting folders but leaves many behind. The doctrials should be updated to re-use empty workspaces instead of accumulating folders.

- [ ] [Feature] LoRA Affordances (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260804_unfinished_tasks.md)
  *Summary*: Implement workflows for creating training data, executing dimensioned LoRA training, and dynamically loading the trained adapters into the target LLM.

- [x] [Feature] Demo UI Doctests (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260804_unfinished_tasks.md)
  *Summary*: Set up and execute Playwright-driven doctests to automate testing of the Demo UI and capture animated screenshots of the features.

- [x] [Bug/Improvement] LLM API Message Roles (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260804_unfinished_tasks.md)
  *Summary*: Resolve the TODO in llm_api/api.py regarding the system prompt appearing only once and subsequent messages not being typed as system prompts.

- [ ] [Feature] Background Resources Multi-reading (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260804_unfinished_tasks.md)
  *Summary*: Complete the implementation and parameters for multi-reading and sub-chunking strategies noted in background_resources/models.py.

- [ ] [Feature] Grips Automated Curation (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260804_unfinished_tasks.md)
  *Summary*: Follow up on filling GRIPS ConceptNode stubs (Automated Curation via background Celery tasks, referenced in grips_app.rst and seed_grips_stub_filler).

- [ ] [Feature] Conversation logs as additional RAG knowledge-base (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260805_conversation_logs_rag.md)
  *Summary*: Investigate and design a system to index and retrieve past conversation logs as an additional RAG context source.

- [x] [Bug/Feature] Enforce dynamic tool authorization and add "stop" button (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260806_dynamic_tool_security_and_stop_button.md)
  *Summary*: The LangGraph compiler currently ignores the `requires_approval` flag, allowing unverified dynamic tools to run. We need to halt graph execution when approval is needed, and also add a general "stop" button to interrupt long-running blueprints.

- [ ] [Feature] NightManager archival and cleanup routines (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260806_nightmanager_pruning.md)
  *Summary*: Give the NightManager responsibility to delete old `PromptResponseLogs`, prune `ReasoningStep` variant trees to 3-4 generations max, and delete redundant or noisy `Chunk` records.

- [ ] [Feature] GRIPS testing and structured claims symbolic computation (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260807_grips_testing_and_claims_computation.md)
  *Summary*: Ensure grips test coverage includes realistic e2e tests for generated objects. Design a computational engine to process `structured_claims` objects for truth values, implications, and necessity/sufficiency.

- [x] [Feature] Model Admin and System Tokenizer UI (Status: done) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260812_model_admin_tokenizer.md)
  *Summary*: Implement "Look at local HuggingFace cache" functionality in LocalAIModel. Add controls to explicitly download/hold/remove cached models, handle progress bars via tqdm interceptors, and show disk usage. Refactor SystemConfiguration.system_tokenizer_id to be a relational field pointing to LocalAIModel.

- [x] [Feature] Work Organisation & Assisted Experiment Whiteboard (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260817_work_organisation_whiteboard_spec.md)
  *Summary*: Build Project, Workshop, WorkshopSession hierarchy with Django Group scoping, 4 anonymity/access modes, real-time Datastar SSE state sync, whiteboard card/cluster storage, and LLM idea clustering & causal factor extraction endpoints.

- [x] [Feature/Architecture] Migration from Celery / Redis to Native Django Tasks (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260831_django_tasks_migration.md)
  *Summary*: Migrate background task execution and periodic scheduling from Celery, Celery Beat, and Redis to Django 6.0's native django.tasks module with a PostgreSQL database backend. Eliminates the Redis container dependency and consolidates state in Postgres.

- [ ] [Review/Audit] Convene Multi-Model Comprehensive Review (Status: in-progress) -> [MULTI_MODEL_REVIEW_GUIDELINES.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/MULTI_MODEL_REVIEW_GUIDELINES.md)
  *Summary*: Convene a multi-model evaluation of Reason across 5 pillars (sociotechnical physics simulation value proposition, code quality & async integration, empirical test coverage vs. number-padding, documentation & doctest trials, and growth paths/blockers). Participating agents produce candidate specs in `.agents/workstream_specs/`.

- [x] [Security/Architecture] Layered Tool Governance & Lockdown Levels (Status: completed) -> [archive/ws17_layered_tool_governance.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws17_layered_tool_governance.md)
  *Summary*: Implement a 3-tier defense-in-depth governance model for model tools (Tier 1 .env/settings ceiling, Tier 2 database registry & RBAC, Tier 3 user clearance) with zero-trust compiler/executor enforcement, write_django_model allowlisting, UI lockdown header badge, and visual blueprint compatibility indicators.

- [x] [Bug/Performance] Prevent Uncommanded Hugging Face Polling & Unintended Lazy Service Reloads in Views (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20260929_uncommanded_reloads_and_hf_polling.md)
  *Summary*: Audit all views and API endpoints to ensure informational UI routes query relational state rather than triggering `service_registry.ai_service` lazy container reloads. Enforce `local_files_only=True` / offline Hugging Face resolution so external network polling never occurs without explicit user command in Model Admin.

- [x] [Deployment/Resilience] Deployment Hardening & Cognitive Execution Lifecycle (Status: completed) -> [archive/ws20_deployment_hardening_and_execution_lifecycle.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws20_deployment_hardening_and_execution_lifecycle.md)
  *Summary*: Resolve 11 operational items from multi-instance deployment testing: normalize sandbox Docker base image, add fail-fast sandbox error pathway, populate PromptResponseLog blueprint and parent_log ForeignKeys, update conversation titles from macro_objective, purge redundant TASK_COMPLETE tool, ensure synchronous SSE streaming, and add UI active model indicators and KaTeX math rendering.

- [ ] [Architecture/Discussion] Dynamic Heterogeneous Hardware Allocation & Multi-PC Task Routing (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261026_dynamic_heterogeneous_hardware_allocation.md)
  *Summary*: Deep grill-me architecture session to design dynamic multi-node capability advertisement, transient node failover, and hardware-aware task routing across fluctuating home network machines (e.g., 16GB VRAM laptop, 1660 Ti, and multi-core high-RAM CPU workstation).

- [x] [Feature/Inference] WS21: Native llama.cpp CPU-First Inference Support & GGUF Integration (Status: completed) -> [archive/ws21_native_llamacpp_inference_support.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws21_native_llamacpp_inference_support.md)
  *Summary*: Implement first-class support for llama.cpp as a dedicated CPU-first hosting backend in llm_api. Adds LLAMACPP hosting backend choice, GGUF quantization formats, client routing, CPU hardware inspection & thread advisor, and Docker/systemd deployment templates.

- [x] [Operations/Resilience] WS22: Service Logging Accessibility, Traceback Visibility & Dual Output Architecture (Status: completed) -> [archive/ws22_service_logging_accessibility.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws22_service_logging_accessibility.md)
  *Summary*: Eliminate restart churn obscuring Python tracebacks, set PYTHONUNBUFFERED=1, configure systemd restart rate limiting, add RotatingFileHandler dual logging to /srv/reason/logs/ (and /var/log/reason symlink), and implement first-class `fab logs` CLI tooling.

- [x] [Operations/RAG] WS23: Configurable RAG Embedding Model & Offline Path Resolution (Status: completed) -> [archive/ws23_configurable_rag_embeddings.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws23_configurable_rag_embeddings.md)
  *Summary*: Decouple RAGService and semantic diversity metrics from hardcoded all-MiniLM-L6-v2. Introduce REASON_EMBEDDING_MODEL and settings.EMBEDDING_MODEL_NAME defaulting to sentence-transformers/all-MiniLM-L6-v2, support offline local directory loading with local_files_only=True, and propagate environment directives into Fabric deployment templates while preserving the 384-dimensional pgvector schema.

- [x] [Architecture/Harness] WS27: Metacognition Architecture, Output Contract & Transcript Isolation (Status: completed) -> [archive/ws27_metacognition_harness_architecture.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws27_metacognition_harness_architecture.md)
  *Summary*: Resolve blueprint response corruption and transcript pollution across the metacognition execution harness. Establish explicit `output_kind` and `final_output` contracts, decouple public conversation turns (`TURN`) from intermediate execution traces (`TRACE`), fix UUID leaf lookups in `as_messages()`, prevent evaluation judge output hijacking, and restrict chat dropdown to user-facing answer blueprints.

- [x] [Operations/Diagnostics] WS30: Offline Restart Resilience & SystemConfiguration Admin Diagnostics (Status: completed) -> [archive/ws30_offline_restart_resilience_and_admin_diagnostics.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws30_offline_restart_resilience_and_admin_diagnostics.md)
  *Summary*: Prevent Docker and Hugging Face update checks or rebuilds during systemctl restarts and runtime startup (using `--no-build --pull never` and cache-first `local_files_only=True` resolution across RAG, embeddings, modality detection, and AI tokenization), while exposing clear inline availability status and Admin save warnings on `SystemConfiguration` without blocking database preference saves.

- [x] [Testing/Doctests] WS31: E2E Test & Doctest Alignment with Current Harness Architecture (Status: completed) -> [archive/ws31_e2e_and_doctest_alignment.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws31_e2e_and_doctest_alignment.md)
  *Summary*: Align `@tag('e2e')` tests, WS27 log-lineage tests, metacognition doctest trials (1–13, updating #8 statically without running), Demo UI Playwright trials, module doctests, and Sphinx documentation with current harness/governance contracts; prevent pytest fixture loads from managing host containers; return model identifiers on `/v1/chat/completions`; and retire stale `demo_ui/tests_ui.py` in favor of `demo_ui_trials`.

- [x] [Testing/Trials/Models] WS32: Trials Scientific Rigor, Honest Reporting & Gemma 4 Migration (Status: completed) -> [archive/ws32_trials_rigor_and_harness_cleanup.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/archive/ws32_trials_rigor_and_harness_cleanup.md)
  *Summary*: Full repository purge of Gemma 2 in favor of Gemma 4 E2B (`google/gemma-4-E2B-it`); complete removal of `TASK_COMPLETE` in favor of semantic evaluation node judgments; honest assertion reporting with independent post-trial review conversations in `metacognition/trial_review.py`; multimodal list formatting; and sub-blueprint error propagation.

- [x] [Launch/Hardening] WS33: Launch Hardening, Architectural Codification & Hygiene (Status: completed) -> [ws33_launch_hardening_and_architectural_codification.md](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/ws33_launch_hardening_and_architectural_codification.md)
  *Summary*: Codify enduring architectural invariants in notes and agent skills; purge legacy CeleryStatus; reconcile llm_api and sandbox_manager migrations; untrack documentation/build/ from git; consolidate multimodal checking; add model pre-warming in Fabric health-check; create local pre_push_check.sh; and archive historical workstream specs.

- [x] [Security/Feature] Retire `AIR_GAPPED` label and add Bare-LLM / Chat-Only lockdown level above `RESTRICTED` (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261207_lockdown_levels_and_bare_llm_mode.md)
  *Summary*: `AIR_GAPPED` is currently functionally identical to `RESTRICTED` and inaccurately implies OS/network isolation. Replace it with a genuine strictest tier that runs as a bare LLM host (straight chat only, blocking all model-invoked tools including model-generated RAG/DB searches, while preserving human-initiated drag-and-drop RAG in `demo_ui`).

- [ ] [Architecture/Feature] Composable Domain Packs (Seeds, Tools, Models) & Site Debadging/Theming (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261209_composable_domain_packs_and_debadging.md)
  *Summary*: Extract site branding/theme into a configurable `SiteProfile` and decouple `metacognition` seeds, tools, and write-allowlists into composable Domain Packs (e.g. `research`, `home_admin`, `money_manager`, `creative`) that can be combined in one deployment for cross-pack synergies.

- [ ] [UX/Feature] Smart Blueprint Router for Undirected Chat (Status: pending) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261209_smart_blueprint_router.md)
  *Summary*: Add a lightweight decision model ("Auto / Smart Route") that inspects undirected user chat against active, governance-permitted Blueprints and routes or suggests the best Blueprint automatically (bypassed in `CHAT_ONLY` mode).

- [x] [Feature/Workspace] Non-Executable Workspace Document & YAML Toolpack (Status: completed) -> [Link to note](file:///home/crank/coding/antigrav/verbal/.agents/workstream_specs/notes/20261209_non_executable_workspace_toolpack.md)
  *Summary*: Add zero-sandbox `READ_ONLY`/`STATE_MUTATION` tools (`list_workspace_files`, `read_workspace_file`, `write_workspace_file`) jailed to `Conversation.get_workspace_dir()` with safe non-executable extensions (`.md`, `.yaml`, `.yml`, `.json`, `.csv`, `.txt`) and syntax validation so study-design specs and configs work in `RESTRICTED` mode.






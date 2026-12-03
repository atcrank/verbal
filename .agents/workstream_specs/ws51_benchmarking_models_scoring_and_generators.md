# WS51: Benchmarking Studio Model Discovery, Runtime Switching, Authentic Scoring, Atomic Standard Candle, and Synthetic Scenario Hardening

**Date**: 2026-12-03  
**Branch**: `feat/ws51-benchmarking-models-scoring-and-generators`  
**Status**: Completed  

## 1. Problem Statement

1. **Shallow Benchmarking Studio Model Discovery, Runtime Switching & Placeholder Scoring**:
   - `benchmarking/templates/benchmarking/studio.html` and `partials/training_modal.html` hardcode `Qwen 2.5 7B`, `Llama 3.1 8B`, and `Mistral 7B` instead of querying configured `LocalAIModel` (and `MiniModel` GGUF) records. `studio_view` in `benchmarking/views.py` never passes `LocalAIModel` or `MiniModel` querysets to the template, and `llamacpp` is missing from the Studio's Hosting Backends selector.
   - `run_benchmark_api` never binds `Experiment.selected_model`, and Studio execution paths (`stream_benchmark_run`, `stream_investigation_matrix`, `task_execute_benchmark_run`) never switch `SystemConfiguration` or trigger `/internal/reload-model/` on the inference service—causing multi-model matrices to run every cell against whichever model happened to be loaded.
   - `_execute_single_scenario` in `benchmarking/views.py` writes hardcoded placeholder scores (`sem_score = 0.90`, `faith_score = 0.90`, `rel_score = 0.95`) instead of computing real embedding cosine similarity and LLM-as-a-Judge faithfulness/relevance metrics.

2. **Non-Atomic `create_standard_candle` Management Command**:
   - `benchmarking/management/commands/create_standard_candle.py` commits an empty `ScenarioGroup("Standard Candle Validation Set")` *before* initializing `service_registry.rag_service`, saving `.txt` files to `MEDIA_ROOT/documents/`, and ingesting chunks. If embedding initialization (e.g., `HF_HOME` cache resolution) or `MEDIA_ROOT` permissions fail mid-command on a deployed host, the empty `ScenarioGroup` remains in PostgreSQL with zero linked `BenchmarkScenario`s.

3. **Corrupted & Void Synthetic `BenchmarkScenario` Generation**:
   - In `benchmarking/generators.py`, `SyntheticQA` places `type: Literal['Factoid', 'Reasoning']` last while the prompt uses Markdown header bullets (`1. One 'Factoid' question`, `- The Question`, `- The Ideal Answer`) without referencing JSON keys. Under `outlines` FSM decoding on quantized local models, unconstrained string fields (`"question":"..."`, `"answer":"..."`) absorb leading delimiter/label tokens (`]Factoid:`, `,Factoid:`, `.Reasoning:`, `,,`, `:text:`, `:# Factoid Question`, `#: Ideal Answer:`).
   - `Field(min_length=10)` accepts pure header placeholders like `":# Factoid Question"` (19 chars) and `"#: Ideal Answer:"` (16 chars).
   - `ScenarioEvaluation` declares `passed: bool` *before* `reasoning: str`, forcing the judge model to commit to `"passed": true` on its first token before generating any reasoning.
   - Additionally, a duplicate `def create_benchmark_scenario` at the bottom of `metacognition/meta_tools.py` shadows the primary implementation and inserts ungrouped `BenchmarkScenario` rows with blank `ideal_answer=""`.

## 2. Target Architecture & API Design

### 2.1 Dynamic Model Catalog & Runtime Switching (`benchmarking/runner.py`, `benchmarking/views.py`, `benchmarking/tasks.py`)
- **`resolve_experiment_model(model_identifier: str)`**:
  - Resolves `"local:<pk>"`, `"mini:<pk>"`, `LocalAIModel.hf_model_id`, or `LocalAIModel.name` to `(LocalAIModel | None, MiniModel | None, canonical_model_id: str)`.
  - Preserves `"current"` (uses the currently active system model without forcing a switch) and raw string fallback for backwards compatibility.
- **`switch_experiment_runtime(experiment, config_dict=None, log_callback=None)`**:
  - Shared helper called by `runner.py:run_benchmark_suite`, `views.py:stream_benchmark_run`, `views.py:stream_investigation_matrix`, `tasks.py:task_execute_benchmark_run`, and `tasks.py:task_execute_investigation_matrix`.
  - Updates `SystemConfiguration` (`hosting_backend` across `pytorch`/`vllm`/`ollama`/`llamacpp`, plus `active_local_model`, `active_vllm_model`, `active_ollama_model`, or `active_mini_model`) and saves when changed (triggering `manage_hosting_backend` signal + `/internal/reload-model/` on multi-process deployments, and `service_registry.reload_ai_service()` when running in-process).
- **Studio & Training Templates (`studio.html`, `training_modal.html`)**:
  - `studio_view` passes `local_models` (`LocalAIModel.objects.all().order_by("name")`) and `mini_models` (`MiniModel.objects.filter(is_active=True).order_by("name")`).
  - `#model-checkboxes` renders `"Active Model (...)"` plus every configured `LocalAIModel` (showing quantization badge & `value="{{ m.hf_model_id }}"` so `hub_operational_bar.html` `applyOpportunity()` chips match seamlessly!) and active `MiniModel`s (`value="mini:{{ mm.id }}"`).
  - `#backend-checkboxes` includes `llamacpp` (`llama.cpp (CPU/GGUF)`) alongside `pytorch`, `vllm`, and `ollama`.
  - `training_modal.html` populates `#train_base_model` dynamically from `local_models` (excluding pure GGUF-only entries that lack a Hugging Face model ID, with sensible fallback if none exist).

### 2.2 Authentic Studio Scoring (`benchmarking/views.py`, `benchmarking/tasks.py`)
- Replace the hardcoded `0.90` / `0.95` constants in `_execute_single_scenario` with real evaluation:
  - **RAG Keyword Recall (`rag_recall_score`)**: exact fraction of `expected_keywords` matched in retrieved context (or response when `rag_strategy == "none"`).
  - **Semantic Similarity (`semantic_score`)**: real embedding cosine similarity via `_calculate_semantic_similarity(rag_service.embeddings, candidate_response, scenario.ideal_answer)` when `ideal_answer` and embeddings are available (`None` if unavailable, never fabricated).
  - **LLM-as-a-Judge Faithfulness & Relevance (`faithfulness_score`, `relevance_score`, `eval_success_rate`)**: calls `_evaluate_llm_metrics(ai_service, strat, raw_retrieved_text, scenario.question, candidate_response, num_sequences=2)` when `ai_service` supports `generate_outline`; stores genuine normalized `[0.0, 1.0]` scores (or `None` when judge parsing fails / `faithfulness` is N/A on `rag_strategy == "none"`), and aggregates `eval_success_rate` onto `BenchmarkRun`.

### 2.3 Atomic & Resilient `create_standard_candle` (`benchmarking/management/commands/create_standard_candle.py`)
- Ensure `MEDIA_ROOT/documents` exists before writing `.txt` fixtures and verify `rag_service` is initialized *before* mutating existing Standard Candle records.
- Wrap deletion + creation of `Investigation`, `BenchmarkCorpus`, `ScenarioGroup`, `Experiment`, `Document`s, `ReadingStrategy` ingestion, and `BenchmarkScenario` creation (`source_doc=doc`) inside `transaction.atomic()` so any failure rolls back completely rather than leaving an empty `ScenarioGroup`.

### 2.4 Hardened Synthetic Scenario Generator & Meta-Tool (`benchmarking/generators.py`, `metacognition/meta_tools.py`)
- **`sanitize_scenario_text(raw: str, kind: Literal["question", "answer"]) -> str`** (with doctests):
  - Strips leading Outlines/Markdown delimiter & label prefixes (`]`, `,`, `:`, `.`, `#`, `,,`, `:text:`, `[Factoid]:`, `]Factoid:`, `,Factoid:`, `.Reasoning:`, `Question:`, `Ideal Answer:`, etc.).
  - Rejects (`ValueError`) void placeholders (`:# Factoid Question`, `#: Ideal Answer:`, strings with `< 3` alphabetic words or `< 12` cleaned characters, or questions that are bare field labels).
- **`SyntheticQA` Schema**:
  - Reorder fields so `type: Literal['Factoid', 'Reasoning']` is **first**, followed by `question`, `answer`, and `keywords` (cleaned & validated).
- **`ScenarioEvaluation` Judge Schema**:
  - Reorder fields so `reasoning: str` is generated **before** `passed: bool`, preventing token-1 rubber-stamping.
- **JSON-Aligned Prompt**:
  - Rewrite the extraction prompt in `generate_scenarios_for_document` to reference the exact JSON schema keys without Markdown bullet labels, explicitly forbidding prefixes like `Factoid:` or `# Question` inside string values.
- **Deduplicate `create_benchmark_scenario` in `metacognition/meta_tools.py`**:
  - Remove the shadowing stub at line 1337 and validate in the canonical `create_benchmark_scenario` (line 211) that both `question` and `ideal_answer` are non-empty before creating a `BenchmarkScenario`.

## 3. Verification Test Suite (`benchmarking/tests.py`)
1. `test_synthetic_qa_sanitizes_prefixes_and_rejects_void_placeholders`: Verifies `SyntheticQA` strips `]Factoid:`, `,Factoid:`, `.Reasoning:`, `,,`, `:text:` cleanly while rejecting `:# Factoid Question` and `#: Ideal Answer:`, and verifies `ScenarioEvaluation` places `reasoning` before `passed`.
2. `test_create_standard_candle_rolls_back_atomically_on_ingestion_failure`: Simulates an ingestion/embedding failure mid-command and proves `ScenarioGroup("Standard Candle Validation Set")` is NOT left behind with 0 scenarios; then verifies clean execution links all 6 scenarios with `source_doc` populated.
3. `test_studio_renders_configured_local_and_mini_models_without_hardcoded_list`: Verifies `/benchmarking/studio/` and `training_modal.html` render dynamic `LocalAIModel` and `MiniModel` entries and omit hardcoded `Mistral 7B` / `Llama 3.1 8B`.
4. `test_studio_run_binds_selected_model_switches_runtime_and_computes_real_scores`: Verifies `POST /benchmarking/api/run/` sets `Experiment.selected_model`, `stream_benchmark_run` / `task_execute_benchmark_run` invoke `switch_experiment_runtime`, and `_execute_single_scenario` computes genuine embedding cosine similarity + judge scores rather than hardcoded `0.90`/`0.95`.

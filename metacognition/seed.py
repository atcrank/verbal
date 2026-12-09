import json
from django.apps import apps


# =============================================================================
# Tool Input Schemas
# Each schema tells the LLM exactly what parameters a tool expects.
# Without these, the compiler emits an empty {"type": "object", "properties": {}}
# and the LLM invents plausible but wrong parameters (Finding 2.1).
# =============================================================================

TOOL_SCHEMAS = {
    "list_available_tools": {
        "type": "object",
        "properties": {},
    },
    "create_tool": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Unique name for the new tool."},
            "description": {"type": "string", "description": "What the tool does."},
            "tool_type": {"type": "string", "enum": ["builtin", "api", "blueprint", "django_action"], "description": "The type of tool."},
            "python_path": {"type": "string", "description": "Dotted Python path to the callable (for builtin type)."},
            "input_schema": {"type": "string", "description": "JSON Schema string for the tool's input parameters."},
        },
        "required": ["name", "description", "tool_type"],
    },
    "list_blueprints": {
        "type": "object",
        "properties": {},
    },
    "create_blueprint": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name for the new blueprint."},
            "description": {"type": "string", "description": "Description of what the blueprint does."},
            "steps": {
                "type": "array",
                "description": "List of step definitions, each with 'name', 'system_prompt', and optional 'schema_name'.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "system_prompt": {"type": "string"},
                        "schema_name": {"type": "string"},
                    },
                    "required": ["name", "system_prompt"],
                },
            },
        },
        "required": ["name", "description"],
    },
    "review_benchmark_results": {
        "type": "object",
        "properties": {
            "experiment_id": {"type": "integer", "description": "Optional ID of a specific experiment. Omit to see the 5 most recent runs."},
        },
    },
    "get_conversation_metrics": {
        "type": "object",
        "properties": {},
    },
    "fetch_log_details": {
        "type": "object",
        "properties": {
            "log_id": {"type": "string", "description": "The UUID of the PromptResponseLog to fetch."},
        },
        "required": ["log_id"],
    },
    "search_rag_chunks": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query."},
            "k": {"type": "integer", "description": "Number of results to return."},
        },
        "required": ["query"],
    },
    "search_grips_nodes": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query."},
            "k": {"type": "integer", "description": "Number of results to return."},
        },
        "required": ["query"],
    },
    "search_past_conversations": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query."},
            "k": {"type": "integer", "description": "Number of results to return."},
        },
        "required": ["query"],
    },
    "get_rag_efficiency_metrics": {
        "type": "object",
        "properties": {},
    },
    "get_grips_metrics": {
        "type": "object",
        "properties": {},
    },
    "get_empty_grips_stubs": {
        "type": "object",
        "properties": {},
    },
    "create_benchmark_scenario": {
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "The benchmark question."},
            "ideal_answer": {"type": "string", "description": "The ground-truth answer for semantic comparison."},
            "expected_keywords": {"type": "string", "description": "Comma-separated keywords that should appear in retrieved context."},
            "group_name": {"type": "string", "description": "Name of the ScenarioGroup to add this scenario to."},
        },
        "required": ["question", "ideal_answer"],
    },
    "document_reader": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["search_document", "fetch_chunk", "fetch_whole_document"],
                "description": "The operation to perform.",
            },
            "query": {"type": "string", "description": "Search query (required when action is 'search_document')."},
            "target_id": {"type": "string", "description": "Chunk ID or document filename (required for fetch operations)."},
            "doc_range": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "Range of surrounding chunks to fetch, e.g. [-2, 2].",
            },
        },
        "required": ["action"],
    },
    "inspect_chart_image": {
        "type": "object",
        "properties": {
            "image_path": {"type": "string", "description": "Filesystem or media path to the image/figure asset to inspect."},
            "query": {"type": "string", "description": "Specific extraction goal, e.g. 'Extract the numerical values from the radar error curve at 100C, 200C, and 250C'."},
        },
        "required": ["image_path"],
    },
    "delegate_task": {
        "type": "object",
        "properties": {
            "blueprint_name": {"type": "string", "description": "Name of the blueprint to delegate to."},
            "task_prompt": {"type": "string", "description": "The prompt/goal to pass to the delegated blueprint."},
        },
        "required": ["blueprint_name", "task_prompt"],
    },
    "run_benchmark": {
        "type": "object",
        "properties": {
            "scenario_group": {"type": "string", "description": "Name of the ScenarioGroup to benchmark."},
        },
        "required": ["scenario_group"],
    },
    "django_shell_script": {
        "type": "object",
        "properties": {
            "script_content": {"type": "string", "description": "Python code to execute in the Django environment. Do NOT use .delete() — use is_active=False instead."},
        },
        "required": ["script_content"],
    },
    "system_janitor": {
        "type": "object",
        "properties": {},
    },
    "database_backup": {
        "type": "object",
        "properties": {},
    },
    "read_django_models": {
        "type": "object",
        "properties": {
            "app_label": {"type": "string"},
            "model_name": {"type": "string"},
            "kwargs": {"type": "object"},
            "limit": {"type": "integer"},
        },
        "required": ["app_label", "model_name"],
    },

    "update_conversation_state": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add_task", "update_task_status"]},
            "task_path": {"type": "string"},
            "status": {"type": "string"},
        },
        "required": ["action", "task_path"],
    },
    "run_sub_blueprint": {
        "type": "object",
        "properties": {
            "blueprint_name": {"type": "string"},
            "task_prompt": {"type": "string"},
        },
        "required": ["blueprint_name", "task_prompt"],
    },
    "discover_django_models": {
        "type": "object",
        "properties": {
            "app_label": {"type": "string", "description": "The Django app label (e.g., 'grips', 'background_resources')."},
            "model_name": {"type": "string", "description": "Optional model name. If omitted, returns the whole spine of the app."},
        },
        "required": ["app_label"],
    },
    "write_django_model": {
        "type": "object",
        "properties": {
            "app_label": {"type": "string"},
            "model_name": {"type": "string"},
            "action": {"type": "string", "enum": ["create", "update", "update_or_create", "create_variant"]},
            "pk": {"type": "integer", "description": "Primary key for updates or creating variants."},
            "parameters": {"type": "object", "description": "Dictionary of fields to set/update."},
        },
        "required": ["app_label", "model_name", "action", "parameters"],
    },
    "list_workspace_files": {
        "type": "object",
        "properties": {},
        "required": [],
    },
    "read_workspace_file": {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Relative path of a non-executable document inside the conversation workspace (e.g. 'study_config.yaml').",
            },
        },
        "required": ["filename"],
    },
    "write_workspace_file": {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Relative filename with allowed non-executable extension (.yaml, .yml, .json, .md, .txt, .csv). Do NOT use .rst.",
            },
            "content": {
                "type": "string",
                "description": "Complete UTF-8 text content for the document (validated for syntax and safety before saving).",
            },
        },
        "required": ["filename", "content"],
    },
}


def seed_tools(ToolDefinition):
    TOOL_CLASSIFICATIONS = {
        # Action Hooks
        "handle_research": ("READ_ONLY", "STANDARD"),
        "handle_execution_plan": ("CODE_EXECUTION", "TRUSTED"),
        "handle_difficult_prompt": ("READ_ONLY", "STANDARD"),
        "handle_result_critique": ("READ_ONLY", "STANDARD"),
        "python_sandbox": ("CODE_EXECUTION", "TRUSTED"),
        # Meta Tools
        "list_available_tools": ("READ_ONLY", "STANDARD"),
        "create_tool": ("META_GOVERNANCE", "ADMIN"),
        "list_blueprints": ("READ_ONLY", "STANDARD"),
        "create_blueprint": ("META_GOVERNANCE", "ADMIN"),
        "get_benchmark_stats": ("READ_ONLY", "STANDARD"),
        "read_benchmark_topic": ("READ_ONLY", "STANDARD"),
        "review_benchmark_results": ("READ_ONLY", "STANDARD"),
        "get_conversation_metrics": ("READ_ONLY", "STANDARD"),
        "fetch_log_details": ("READ_ONLY", "STANDARD"),
        "get_rag_efficiency_metrics": ("READ_ONLY", "STANDARD"),
        "get_grips_metrics": ("READ_ONLY", "STANDARD"),
        "create_benchmark_scenario": ("STATE_MUTATION", "STANDARD"),
        "document_reader": ("READ_ONLY", "STANDARD"),
        "inspect_chart_image": ("READ_ONLY", "STANDARD"),
        "delegate_task": ("STATE_MUTATION", "STANDARD"),
        "run_benchmark": ("STATE_MUTATION", "STANDARD"),
        "django_shell_script": ("CODE_EXECUTION", "TRUSTED"),
        "system_janitor": ("STATE_MUTATION", "TRUSTED"),
        "get_empty_grips_stubs": ("READ_ONLY", "STANDARD"),
        "database_backup": ("STATE_MUTATION", "ADMIN"),
        "read_django_models": ("READ_ONLY", "STANDARD"),
        "update_conversation_state": ("STATE_MUTATION", "STANDARD"),
        "run_sub_blueprint": ("STATE_MUTATION", "STANDARD"),
        "discover_django_models": ("READ_ONLY", "STANDARD"),
        "write_django_model": ("STATE_MUTATION", "STANDARD"),
        "inspect_nightmanager_performance": ("READ_ONLY", "STANDARD"),
        "search_rag_chunks": ("READ_ONLY", "STANDARD"),
        "search_grips_nodes": ("READ_ONLY", "STANDARD"),
        "search_past_conversations": ("READ_ONLY", "STANDARD"),
        "record_signal": ("STATE_MUTATION", "STANDARD"),
        "list_workspace_files": ("READ_ONLY", "STANDARD"),
        "read_workspace_file": ("READ_ONLY", "STANDARD"),
        "write_workspace_file": ("STATE_MUTATION", "STANDARD"),
        "manage_dynamic_tools": ("META_GOVERNANCE", "ADMIN"),
        "promote_artifact": ("META_GOVERNANCE", "ADMIN"),
        "deprecate_tool": ("META_GOVERNANCE", "ADMIN"),
        "clone_and_modify_blueprint": ("META_GOVERNANCE", "ADMIN"),
    }

    ACTION_REGISTRY = {
        "handle_research": "metacognition.actions.handle_research",
        "handle_execution_plan": "metacognition.actions.handle_execution_plan",
        "handle_difficult_prompt": "metacognition.actions.handle_difficult_prompt",
        "handle_result_critique": "metacognition.actions.handle_result_critique",
        "python_sandbox": "metacognition.actions.python_sandbox",
    }

    for name, python_path in ACTION_REGISTRY.items():
        schema = ""
        if name == "python_sandbox":
            schema = '{"type": "object", "properties": {"code": {"type": "string", "description": "Python code string to execute"}}, "required": ["code"]}'
            
        cap, clear = TOOL_CLASSIFICATIONS.get(name, ("READ_ONLY", "STANDARD"))
        ToolDefinition.objects.update_or_create(
            name=name,
            defaults={
                'description': f"Action hook: {name}",
                'tool_type': 'builtin',
                'python_path': python_path,
                'is_active': True,
                'is_promoted': True,
                'input_schema': schema,
                'capability_category': cap,
                'required_clearance': clear,
            }
        )

    meta_tools = [
        ("list_available_tools", "Returns a summary of all active ToolDefinitions.", "builtin", "metacognition.meta_tools.list_available_tools"),
        ("create_tool", "Creates a new ToolDefinition in the database.", "builtin", "metacognition.meta_tools.create_tool"),
        ("list_blueprints", "Returns all available CognitiveBlueprints with their step topology.", "builtin", "metacognition.meta_tools.list_blueprints"),
        ("create_blueprint", "Creates a new CognitiveBlueprint with linked ReasoningSteps.", "builtin", "metacognition.meta_tools.create_blueprint"),
        ("get_benchmark_stats", "Fetches summary statistics for recent benchmark investigations using df.describe().", "builtin", "metacognition.meta_tools.get_benchmark_stats"),
        ("read_benchmark_topic", "Reads detailed performance for a specific investigation.", "builtin", "metacognition.meta_tools.read_benchmark_topic"),
        ("review_benchmark_results", "Fetches and summarises benchmark results for analysis.", "builtin", "metacognition.meta_tools.review_benchmark_results"),
        ("get_conversation_metrics", "Queries PromptResponseLog to summarize success rates and identify failing reasoning steps.", "builtin", "metacognition.meta_tools.get_conversation_metrics"),
        ("fetch_log_details", "Fetches full details of a specific PromptResponseLog for deep reading.", "builtin", "metacognition.meta_tools.fetch_log_details"),
        ("get_rag_efficiency_metrics", "Analyzes downstream impacts of RAG context on conversation failures.", "builtin", "metacognition.meta_tools.get_rag_efficiency_metrics"),
        ("get_grips_metrics", "Summarizes Grips ConceptNode stats and flags downstream failures.", "builtin", "metacognition.meta_tools.get_grips_metrics"),
        ("create_benchmark_scenario", "Creates a new BenchmarkScenario from the agent's analysis.", "builtin", "metacognition.meta_tools.create_benchmark_scenario"),
        ("document_reader", "Unified tool for navigating and fetching documents from the RAG database. You MUST specify the 'action' parameter.", "builtin", "metacognition.meta_tools.document_reader"),
        ("inspect_chart_image", "Multimodal visual inspection tool for charts, plots, and figures. Inspects axes, curves, and data points from an image asset.", "builtin", "metacognition.meta_tools.inspect_chart_image"),
        ("delegate_task", "Delegates a sub-task to another blueprint via verbal_tasks.", "builtin", "metacognition.meta_tools.delegate_task"),
        ("run_benchmark", "Triggers a benchmarking test for a group of scenarios.", "builtin", "metacognition.meta_tools.run_benchmark"),
        ("django_shell_script", "Executes raw Python code in the host Django environment. Pass code via 'script_content' parameter.", "builtin", "metacognition.meta_tools.django_shell_script"),
        ("system_janitor", "Deletes empty workspace directories.", "builtin", "metacognition.meta_tools.system_janitor"),
        ("get_empty_grips_stubs", "Returns IDs of empty ConceptNodes.", "builtin", "metacognition.meta_tools.get_empty_grips_stubs"),
        ("database_backup", "Takes a JSON backup of the Django DB.", "builtin", "metacognition.meta_tools.database_backup"),
        ("read_django_models", "Queries the database.", "builtin", "metacognition.meta_tools.read_django_models"),
        ("update_conversation_state", "Mutates the state_tree in the active Conversation.", "builtin", "metacognition.meta_tools.update_conversation_state"),
        ("run_sub_blueprint", "Executes a sub-blueprint synchronously.", "builtin", "metacognition.meta_tools.run_sub_blueprint"),
        ("discover_django_models", "Inspects the schema of Django models to discover fields and relationships.", "builtin", "metacognition.meta_tools.discover_django_models"),
        ("write_django_model", "Safely creates, updates, or variants a Django model instance.", "builtin", "metacognition.meta_tools.write_django_model"),
        ("inspect_nightmanager_performance", "Fetches aggregated diagnostic and quantitative health metrics for the NightManager.", "builtin", "metacognition.meta_tools.inspect_nightmanager_performance"),
        ("search_rag_chunks", "Searches knowledge base chunks for relevant context.", "builtin", "metacognition.meta_tools.search_rag_chunks"),
        ("search_grips_nodes", "Searches GRIPS knowledge graph for concept nodes.", "builtin", "metacognition.meta_tools.search_grips_nodes"),
        ("search_past_conversations", "Searches previous conversation logs for context.", "builtin", "metacognition.meta_tools.search_past_conversations"),
        ("record_signal", "Records telemetry/signals in working memory.", "builtin", "metacognition.meta_tools.record_signal"),
        ("list_workspace_files", "Lists non-hidden documents currently saved in the active conversation workspace.", "builtin", "metacognition.workspace_tools.list_workspace_files"),
        ("read_workspace_file", "Reads a validated non-executable text document (.yaml, .yml, .json, .md, .txt, .csv) from the active conversation workspace.", "builtin", "metacognition.workspace_tools.read_workspace_file"),
        ("write_workspace_file", "Validates syntax/safety and saves a non-executable document (.yaml, .yml, .json, .md, .txt, .csv) to the conversation workspace for download. Refuses .rst and executable scripts.", "builtin", "metacognition.workspace_tools.write_workspace_file"),
        ("manage_dynamic_tools", "Creates or updates dynamic Python tools (dev research mode).", "builtin", "metacognition.meta_tools.manage_dynamic_tools"),
        ("promote_artifact", "Promotes an artifact to production (dev research mode).", "builtin", "metacognition.meta_tools.promote_artifact"),
        ("deprecate_tool", "Marks a tool as inactive (dev research mode).", "builtin", "metacognition.meta_tools.deprecate_tool"),
        ("clone_and_modify_blueprint", "Clones and mutates an existing blueprint (dev research mode).", "builtin", "metacognition.meta_tools.clone_and_modify_blueprint"),
    ]

    for name, desc, ttype, path in meta_tools:
        schema = TOOL_SCHEMAS.get(name)
        cap, clear = TOOL_CLASSIFICATIONS.get(name, ("READ_ONLY", "STANDARD"))
        ToolDefinition.objects.update_or_create(
            name=name,
            defaults={
                'description': desc,
                'tool_type': ttype,
                'python_path': path,
                'input_schema': json.dumps(schema) if schema else '',
                'is_active': True,
                'is_promoted': True,
                'capability_category': cap,
                'required_clearance': clear,
            }
        )

    # Purge deprecated TASK_COMPLETE from database if lingering from earlier seeds
    ToolDefinition.objects.filter(name="TASK_COMPLETE").delete()

def seed_architect(CognitiveBlueprint, ReasoningStep, ToolDefinition=None):
    if ToolDefinition is None:
        ToolDefinition = apps.get_model('metacognition', 'ToolDefinition')

    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="The Architect",
        defaults={'description': "Meta-agent blueprint capable of self-composing tools and blueprints.", 'is_canonical': True, 'category': 'SYSTEM'}
    )

    ReasoningStep.objects.filter(blueprint=bp).delete()

    step1 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Understand Request",
        system_prompt="You are The Architect. Analyze the user's request and determine if you need to create a new cognitive blueprint, a new tool, or review benchmark results. Output your strategic analysis.",
        is_start_node=True,
    )

    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Research Existing Tools",
        system_prompt="Use `list_available_tools` and `list_blueprints` (and `review_benchmark_results` if relevant) to inspect existing capabilities you can reuse. When finished inspecting, output an empty `tool_calls: []` list.",
    )

    step3 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Compose Solution",
        system_prompt=(
            "Based on your research, compose and persist the requested solution using `create_blueprint` or `create_tool` "
            "as needed, then present a clear summary of the created or recommended architecture."
        ),
        evaluation_criteria=(
            "Pass only if any required `create_blueprint` or `create_tool` call executed without errors and the response "
            "clearly summarizes the resulting architecture."
        ),
        max_retries=2,
    )

    for tool_name in ("list_available_tools", "list_blueprints", "review_benchmark_results"):
        t_obj = ToolDefinition.objects.filter(name=tool_name).first()
        if t_obj:
            step2.available_tools.add(t_obj)

    for tool_name in ("create_blueprint", "create_tool"):
        t_obj = ToolDefinition.objects.filter(name=tool_name).first()
        if t_obj:
            step3.available_tools.add(t_obj)

    step1.on_success_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.save()
    step3.on_failure_step = step2
    step3.save()

def seed_grips_stub_filler(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="Grips Stub Filler",
        defaults={'description': "Reads a ConceptNode ID, researches context, and writes its narrative.", 'is_autonomous': True, 'is_canonical': True, 'category': 'GRIPS'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()
    step1 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Fill Stub",
        is_start_node=True,
        is_canonical=True,
        system_prompt=(
            "You are a research assistant filling in empty Grips ConceptNodes. The user prompt provides the ConceptNode ID. "
            "Query the database via `read_django_models`, research supporting literature via `document_reader` if necessary, "
            "and persist the expanded narrative using `write_django_model` or `django_shell_script`."
        ),
        evaluation_criteria=(
            "Pass only if the target ConceptNode was queried and its narrative was persisted cleanly via "
            "`write_django_model` or `django_shell_script` without tool execution errors."
        ),
        max_retries=3,
        max_new_tokens=800,
    )
    step1.on_success_step = None
    step1.on_failure_step = step1
    step1.save()
    for t in ["read_django_models", "write_django_model", "django_shell_script", "document_reader"]:
        tool, _ = ToolDefinition.objects.get_or_create(name=t)
        step1.available_tools.add(tool)

def seed_variant_scorer(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="Variant Scorer",
        defaults={'description': "Computes EWMA for ReasoningSteps and updates performance_score.", 'is_autonomous': True, 'is_canonical': True, 'category': 'SYSTEM'}
    )
def seed_nm_housekeeping(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp_qs = CognitiveBlueprint.objects.filter(name="NM_Housekeeping")
    if bp_qs.count() > 1:
        # Delete duplicates if they somehow got created
        bp = bp_qs.first()
        bp_qs.exclude(id=bp.id).delete()
    
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="NM_Housekeeping",
        defaults={'description': "NightManager sub-blueprint for system cleanup.", 'is_autonomous': True, 'is_canonical': True, 'category': 'SYSTEM'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Document Ingestions",
        is_start_node=True,
        is_canonical=True,
        system_prompt=(
            "Goal: Complete outstanding document ingestions from the background_resources app.\n"
            "Action: Use the `django_shell_script` tool to run the following exact script:\n"
            "```python\nfrom background_resources.tasks import sweep_unprocessed_documents\nprint(sweep_unprocessed_documents())\n```\n"
            "Self-Evaluation: Ensure the script executed without crashing."
        ),
        evaluation_criteria="Did the tool execute without crashing?",
        max_retries=2,
        max_new_tokens=400,
    )
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Grips Digestion and Linting",
        is_canonical=True,
        system_prompt=(
            "Goal: Run the grips app 3-levels of digestion and linting.\n"
            "Action: Use the `django_shell_script` tool to run the following exact script:\n"
            "```python\nfrom grips.tasks import sweep_unlinted_concepts, sweep_dirty_edges\nprint(sweep_unlinted_concepts())\nprint(sweep_dirty_edges())\n```\n"
            "Self-Evaluation: Ensure digestion completed without fatal errors."
        ),
        evaluation_criteria="Did digestion and linting run without crashing?",
        max_retries=2,
        max_new_tokens=400,
    )

    step3 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Database Backup",
        is_canonical=True,
        system_prompt=(
            "Goal: Backup the database.\n"
            "Action: Use the `database_backup` tool.\n"
            "Self-Evaluation: Ensure the backup tool returns success."
        ),
        evaluation_criteria="Did the backup tool return a success message?",
        max_retries=2,
        max_new_tokens=400,
    )

    step4 = ReasoningStep.objects.create(
        blueprint=bp,
        name="System Janitor",
        is_canonical=True,
        system_prompt=(
            "Goal: Delete unused workspaces.\n"
            "Action: Use the `system_janitor` tool.\n"
            "Self-Evaluation: Ensure the tool successfully deleted old temp files and workspaces."
        ),
        evaluation_criteria="Did system_janitor successfully complete?",
        max_retries=2,
        max_new_tokens=400,
    )

    step1.on_success_step = step2
    step1.on_failure_step = step2
    step1.save()
    
    step2.on_success_step = step3
    step2.on_failure_step = step3
    step2.save()
    
    step3.on_success_step = step4
    step3.on_failure_step = step4
    step3.save()
    
    step4.on_success_step = None
    step4.on_failure_step = None
    step4.save()
    
    tool_django, _ = ToolDefinition.objects.get_or_create(name="django_shell_script")
    tool_db, _ = ToolDefinition.objects.get_or_create(name="database_backup")
    tool_janitor, _ = ToolDefinition.objects.get_or_create(name="system_janitor")
    
    for s in [step1, step2, step3, step4]:
        s.save()
        
    step1.available_tools.add(tool_django)
    step2.available_tools.add(tool_django)
    step3.available_tools.add(tool_db)
    step4.available_tools.add(tool_janitor)

def seed_nm_deep_system_evaluation(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="NM_Deep_system_evaluation",
        defaults={'description': "Phase 1: Evaluates conversations, blueprint reasoning step variants, benchmark trends, RAG input efficiency, and Grips recall/precision.", 'is_autonomous': True, 'is_canonical': True, 'category': 'SYSTEM'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()

    # --- Domain 1: Conversations & Blueprints ---
    step_conv_fetch = ReasoningStep.objects.create(
        blueprint=bp, name="Fetch Conversation Metrics", is_start_node=True, is_canonical=True,
        system_prompt="Goal: Fetch recent conversation metrics.\nAction: Use `get_conversation_metrics`.",
        evaluation_criteria="Did the tool execute and return metrics?", max_retries=3, max_new_tokens=400
    )
    step_conv_analyze = ReasoningStep.objects.create(
        blueprint=bp, name="Analyze Conversation Metrics", is_canonical=True,
        system_prompt="Goal: Analyze the fetched conversation metrics to identify weak/strong reasoning step variants.\nAction: Write a brief analysis. You may use `fetch_log_details` to read specific logs if needed.",
        evaluation_criteria="Did the LLM write an analysis of conversation metrics?", max_retries=3, max_new_tokens=800
    )
    step_conv_record = ReasoningStep.objects.create(
        blueprint=bp, name="Record Conversation Findings", is_canonical=True,
        system_prompt="Goal: Queue identified modification tasks based on conversation analysis.\nAction: Use `update_conversation_state` (action: 'add_task', task_path: 'NM_Ideas_for_System_Modifications > conversation_metrics_optimization').\nTransition to the next phase happens automatically.",
        evaluation_criteria="Did the LLM queue modification tasks or confirm nothing to queue?", max_retries=3, max_new_tokens=400
    )

    # --- Domain 2: Benchmarks ---
    step_bench_fetch = ReasoningStep.objects.create(
        blueprint=bp, name="Fetch Benchmark Metrics", is_canonical=True,
        system_prompt="Goal: Fetch recent benchmark metrics.\nAction: Use `get_benchmark_stats`.",
        evaluation_criteria="Did the tool execute and return metrics?", max_retries=3, max_new_tokens=400
    )
    step_bench_analyze = ReasoningStep.objects.create(
        blueprint=bp, name="Analyze Benchmark Metrics", is_canonical=True,
        system_prompt="Goal: Analyze the fetched benchmark metrics for failure patterns.\nAction: Write a brief analysis. No tools needed.",
        evaluation_criteria="Did the LLM write an analysis of benchmark metrics?", max_retries=3, max_new_tokens=800
    )
    step_bench_record = ReasoningStep.objects.create(
        blueprint=bp, name="Record Benchmark Findings", is_canonical=True,
        system_prompt="Goal: Queue identified modification tasks based on benchmark analysis.\nAction: Use `update_conversation_state` (action: 'add_task', task_path: 'NM_Ideas_for_System_Modifications > benchmark_coverage_audit').\nTransition to the next phase happens automatically.",
        evaluation_criteria="Did the LLM queue modification tasks or confirm nothing to queue?", max_retries=3, max_new_tokens=400
    )

    # --- Domain 3: RAG Efficiency ---
    step_rag_fetch = ReasoningStep.objects.create(
        blueprint=bp, name="Fetch RAG Metrics", is_canonical=True,
        system_prompt="Goal: Fetch RAG efficiency metrics.\nAction: Use `get_rag_efficiency_metrics`.",
        evaluation_criteria="Did the tool execute and return metrics?", max_retries=3, max_new_tokens=400
    )
    step_rag_analyze = ReasoningStep.objects.create(
        blueprint=bp, name="Analyze RAG Metrics", is_canonical=True,
        system_prompt="Goal: Analyze RAG efficiency. Consider if RAG input is excessive, distracting, irrelevant, or insufficient downstream.\nAction: Write a brief analysis. You may use `fetch_log_details` to read specific logs if needed.",
        evaluation_criteria="Did the LLM write an analysis of RAG efficiency?", max_retries=3, max_new_tokens=800
    )
    step_rag_record = ReasoningStep.objects.create(
        blueprint=bp, name="Record RAG Findings", is_canonical=True,
        system_prompt="Goal: Queue identified modification tasks based on RAG analysis.\nAction: Use `update_conversation_state` (action: 'add_task', task_path: 'NM_Ideas_for_System_Modifications > rag_retrieval_refinement').\nTransition to the next phase happens automatically.",
        evaluation_criteria="Did the LLM queue modification tasks or confirm nothing to queue?", max_retries=3, max_new_tokens=400
    )

    # --- Domain 4: Grips ---
    step_grips_fetch = ReasoningStep.objects.create(
        blueprint=bp, name="Fetch Grips Metrics", is_canonical=True,
        system_prompt="Goal: Fetch Grips knowledge graph metrics.\nAction: Use `get_grips_metrics`.",
        evaluation_criteria="Did the tool execute and return metrics?", max_retries=3, max_new_tokens=400
    )
    step_grips_analyze = ReasoningStep.objects.create(
        blueprint=bp, name="Analyze Grips Metrics", is_canonical=True,
        system_prompt="Goal: Analyze Grips metrics. Consider if Grips failed to provide relevant content or provided too much irrelevant context.\nAction: Write a brief analysis. No tools needed.",
        evaluation_criteria="Did the LLM write an analysis of Grips metrics?", max_retries=3, max_new_tokens=800
    )
    step_grips_record = ReasoningStep.objects.create(
        blueprint=bp, name="Record Grips Findings", is_canonical=True,
        system_prompt="Goal: Queue identified modification tasks based on Grips analysis.\nAction: Use `update_conversation_state` (action: 'add_task', task_path: 'NM_Ideas_for_System_Modifications > grips_knowledge_expansion').\nWhen done calling tools, output an empty `tool_calls: []` list.",
        evaluation_criteria="Did the LLM queue modification tasks or confirm nothing to queue?", max_retries=3, max_new_tokens=400
    )


    # Chain them sequentially
    steps = [
        step_conv_fetch, step_conv_analyze, step_conv_record,
        step_bench_fetch, step_bench_analyze, step_bench_record,
        step_rag_fetch, step_rag_analyze, step_rag_record,
        step_grips_fetch, step_grips_analyze, step_grips_record
    ]
    for i in range(len(steps) - 1):
        steps[i].on_success_step = steps[i+1]
        steps[i].on_failure_step = steps[i+1]
        steps[i].save()

    steps[-1].on_success_step = None
    steps[-1].on_failure_step = None
    steps[-1].save()

    tool_conv, _ = ToolDefinition.objects.get_or_create(name="get_conversation_metrics")
    tool_bench, _ = ToolDefinition.objects.get_or_create(name="get_benchmark_stats")
    tool_rag, _ = ToolDefinition.objects.get_or_create(name="get_rag_efficiency_metrics")
    tool_grips, _ = ToolDefinition.objects.get_or_create(name="get_grips_metrics")
    tool_update, _ = ToolDefinition.objects.get_or_create(name="update_conversation_state")
    tool_fetch_log, _ = ToolDefinition.objects.get_or_create(name="fetch_log_details")
    
    step_conv_fetch.available_tools.add(tool_conv)
    step_conv_analyze.available_tools.add(tool_fetch_log)
    step_conv_record.available_tools.add(tool_update)
    
    step_bench_fetch.available_tools.add(tool_bench)
    step_bench_analyze.available_tools.clear()
    step_bench_record.available_tools.add(tool_update)
    
    step_rag_fetch.available_tools.add(tool_rag)
    step_rag_analyze.available_tools.add(tool_fetch_log)
    step_rag_record.available_tools.add(tool_update)
    
    step_grips_fetch.available_tools.add(tool_grips)
    step_grips_analyze.available_tools.clear()
    step_grips_record.available_tools.add(tool_update)

def seed_nm_optimize_reasoning(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema=None):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="NM_Optimize_Reasoning",
        defaults={'description': "Sub-blueprint to fetch, contemplate, and save ReasoningStep variants.", 'is_autonomous': True, 'is_canonical': True, 'category': 'SYSTEM'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    schema_variant = None
    if ResponseSchema:
        schema_variant, _ = ResponseSchema.objects.get_or_create(
            name="PromptVariant_Schema",
            defaults={'schema_type': 'pydantic', 'pydantic_model_name': 'PromptVariant'}
        )

    step1 = ReasoningStep.objects.create(
        blueprint=bp, name="Fetch Next Task & Context", is_start_node=True, is_canonical=True,
        system_prompt="Goal: Read the `state_tree` for the next pending reasoning optimization task and query the database for the current step's context.\nAction: Use `update_conversation_state` (if necessary) or a database tool to fetch context.",
        evaluation_criteria="Did the agent successfully fetch the next task?", max_retries=3, max_new_tokens=600
    )
    step2 = ReasoningStep.objects.create(
        blueprint=bp, name="Contemplate", is_canonical=True,
        system_prompt="Goal: Analyze failure modes and draft a better prompt for the targeted ReasoningStep.\nAction: Write a detailed analysis and draft.",
        evaluation_criteria="Did the LLM write an analysis and draft?", max_retries=3, max_new_tokens=800
    )
    step3 = ReasoningStep.objects.create(
        blueprint=bp, name="Act (Save Variant)", is_canonical=True, output_schema=schema_variant,
        system_prompt="Goal: Save the proposed variant and mark the task as resolved in the `state_tree`.\nAction: Generate the PromptVariant schema.",
        evaluation_criteria="Did the LLM output the PromptVariant?", max_retries=3, max_new_tokens=800
    )
    step4 = ReasoningStep.objects.create(
        blueprint=bp, name="Check Queue & Loop", is_canonical=True, include_state_tree=True,
        system_prompt="Goal: Determine if there are more reasoning optimization tasks in the queue.\nAction: Output analysis of the remaining queue.",
        evaluation_criteria=(
            "Inspect the Conversation State Tree. Are there any remaining PENDING reasoning optimization tasks? "
            "If pending tasks remain, output passed=False to continue looping. If all reasoning tasks are completed, output passed=True."
        ),
        max_retries=3, max_new_tokens=600
    )
    
    step1.on_success_step = step2
    step1.on_failure_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.on_failure_step = step3
    step2.save()
    step3.on_success_step = step4
    step3.on_failure_step = step4
    step3.save()
    step4.on_success_step = None
    step4.on_failure_step = step1
    step4.save()
    
    tool_update, _ = ToolDefinition.objects.get_or_create(name="update_conversation_state")
    tool_discover, _ = ToolDefinition.objects.get_or_create(name="discover_django_models")
    tool_read, _ = ToolDefinition.objects.get_or_create(name="read_django_models")
    tool_fetch_log, _ = ToolDefinition.objects.get_or_create(name="fetch_log_details")

    step3.available_tools.clear()
    step1.available_tools.add(tool_update, tool_discover, tool_read, tool_fetch_log)
    step2.available_tools.clear()
    step4.available_tools.clear()

def seed_nm_refine_rag_grips(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema=None):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="NM_Refine_RAG_Grips",
        defaults={'description': "Sub-blueprint to analyze and refine RAG/Grips nodes.", 'is_autonomous': True, 'is_canonical': True, 'category': 'SYSTEM'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    schema_grips = None
    if ResponseSchema:
        schema_grips, _ = ResponseSchema.objects.get_or_create(
            name="GripsExpansion_Schema",
            defaults={'schema_type': 'pydantic', 'pydantic_model_name': 'GripsExpansionProposal'}
        )

    step1 = ReasoningStep.objects.create(
        blueprint=bp, name="Fetch Next Task & Context", is_start_node=True, is_canonical=True,
        system_prompt="Goal: Read the `state_tree` for the next RAG/Grips task and fetch relevant nodes.\nAction: Fetch context from RAG/Grips.",
        evaluation_criteria="Did the agent successfully fetch the task and context?", max_retries=3, max_new_tokens=600
    )
    step2 = ReasoningStep.objects.create(
        blueprint=bp, name="Contemplate", is_canonical=True,
        system_prompt="Goal: Analyze gaps in knowledge retrieval and plan expansions or modifications.\nAction: Write a detailed analysis.",
        evaluation_criteria="Did the LLM write an analysis?", max_retries=3, max_new_tokens=800
    )
    step3 = ReasoningStep.objects.create(
        blueprint=bp, name="Act (Save Modifications)", is_canonical=True, output_schema=schema_grips,
        system_prompt="Goal: Update Grips concepts/claims and mark task as resolved.\nAction: Output the GripsExpansionProposal schema.",
        evaluation_criteria="Did the LLM execute the modifications?", max_retries=3, max_new_tokens=800
    )
    step4 = ReasoningStep.objects.create(
        blueprint=bp, name="Check Queue & Loop", is_canonical=True, include_state_tree=True,
        system_prompt="Goal: Determine if there are more RAG/Grips tasks.\nAction: Output analysis of the remaining queue.",
        evaluation_criteria=(
            "Inspect the Conversation State Tree. Are there any remaining PENDING RAG/Grips tasks? "
            "If pending tasks remain, output passed=False to continue looping. If all are completed, output passed=True."
        ),
        max_retries=3, max_new_tokens=600
    )
    
    step1.on_success_step = step2
    step1.on_failure_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.on_failure_step = step3
    step2.save()
    step3.on_success_step = step4
    step3.on_failure_step = step4
    step3.save()
    step4.on_success_step = None
    step4.on_failure_step = step1
    step4.save()
    
    tool_update, _ = ToolDefinition.objects.get_or_create(name="update_conversation_state")
    tool_discover, _ = ToolDefinition.objects.get_or_create(name="discover_django_models")
    tool_read, _ = ToolDefinition.objects.get_or_create(name="read_django_models")
    
    step3.available_tools.clear()
    step1.available_tools.add(tool_discover, tool_read)
    step2.available_tools.clear()
    step4.available_tools.clear()

def seed_nm_formulate_benchmarks(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="NM_Formulate_Benchmarks",
        defaults={'description': "Sub-blueprint to formulate and create Benchmarks.", 'is_autonomous': True, 'is_canonical': True, 'category': 'SYSTEM'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp, name="Fetch Next Task & Context", is_start_node=True, is_canonical=True,
        system_prompt="Goal: Read benchmarking tasks from the queue.\nAction: Fetch context from relevant Documents.",
        evaluation_criteria="Did the agent successfully fetch the task?", max_retries=3, max_new_tokens=600
    )
    step2 = ReasoningStep.objects.create(
        blueprint=bp, name="Contemplate", is_canonical=True,
        system_prompt="Goal: Plan the scenarios needed to test recent system modifications.\nAction: Write a detailed plan analyzing the source Document and break it down into thematic aspects (e.g., 'real-world practicalities', 'command and legal issues', 'human psychology') to generate a comprehensive, multi-faceted benchmark suite.",
        evaluation_criteria="Did the LLM write a benchmark plan?", max_retries=3, max_new_tokens=800
    )
    step3 = ReasoningStep.objects.create(
        blueprint=bp, name="Act (Create Benchmark)", is_canonical=True,
        system_prompt="Goal: Create the benchmark group/scenario and mark task as resolved.\nAction: Use create_benchmark_scenario and write_django_model.",
        evaluation_criteria="Did the LLM save the benchmark?", max_retries=3, max_new_tokens=800
    )
    step4 = ReasoningStep.objects.create(
        blueprint=bp, name="Check Queue & Loop", is_canonical=True, include_state_tree=True,
        system_prompt="Goal: Determine if there are more benchmark tasks.\nAction: Output analysis of the remaining queue.",
        evaluation_criteria=(
            "Inspect the Conversation State Tree. Are there any remaining PENDING benchmark tasks? "
            "If pending tasks remain, output passed=False to continue looping. If all are completed, output passed=True."
        ),
        max_retries=3, max_new_tokens=600
    )
    
    step1.on_success_step = step2
    step1.on_failure_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.on_failure_step = step3
    step2.save()
    step3.on_success_step = step4
    step3.on_failure_step = step4
    step3.save()
    step4.on_success_step = None
    step4.on_failure_step = step1
    step4.save()
    
    tool_update, _ = ToolDefinition.objects.get_or_create(name="update_conversation_state")
    tool_create_scenario, _ = ToolDefinition.objects.get_or_create(name="create_benchmark_scenario")
    tool_write, _ = ToolDefinition.objects.get_or_create(name="write_django_model")
    tool_read, _ = ToolDefinition.objects.get_or_create(name="document_reader")
    
    step3.available_tools.add(tool_update, tool_create_scenario, tool_write)
    step1.available_tools.add(tool_read)
    step2.available_tools.clear()
    step4.available_tools.clear()

def seed_nm_system_modifications(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema=None):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="NM_Ideas_for_System_Modifications",
        defaults={'description': "Phase 2: Routes to specific sub-blueprints to formulate system modifications.", 'is_autonomous': True, 'is_canonical': True, 'category': 'SYSTEM'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()

    step1 = ReasoningStep.objects.create(
        blueprint=bp, name="Identify Target Modification Tasks", is_start_node=True, is_canonical=True,
        system_prompt="Goal: Review Phase 1 evaluation findings and identify specific target modification tasks. Use `get_empty_grips_stubs` to find empty Grips ConceptNodes and queue a task 'Grips Stub Filler' for each.\nAction: Queue projected modification tasks in the active conversation state_tree.",
        evaluation_criteria="Did the LLM queue modification tasks in conversation state?", max_retries=5, max_new_tokens=1200
    )
    
    bp_opt = CognitiveBlueprint.objects.get(name="NM_Optimize_Reasoning")
    bp_rag = CognitiveBlueprint.objects.get(name="NM_Refine_RAG_Grips")
    bp_bench = CognitiveBlueprint.objects.get(name="NM_Formulate_Benchmarks")

    step2 = ReasoningStep.objects.create(
        blueprint=bp, name="Optimize Reasoning", is_canonical=True, sub_blueprint=bp_opt,
        system_prompt="Execute NM_Optimize_Reasoning.", evaluation_criteria="Did it complete?", max_retries=1
    )
    step3 = ReasoningStep.objects.create(
        blueprint=bp, name="Refine RAG/Grips", is_canonical=True, sub_blueprint=bp_rag,
        system_prompt="Execute NM_Refine_RAG_Grips.", evaluation_criteria="Did it complete?", max_retries=1
    )
    step4 = ReasoningStep.objects.create(
        blueprint=bp, name="Formulate Benchmarks", is_canonical=True, sub_blueprint=bp_bench,
        system_prompt="Execute NM_Formulate_Benchmarks.", evaluation_criteria="Did it complete?", max_retries=1
    )

    step1.on_success_step = step2
    step1.on_failure_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.on_failure_step = step3
    step2.save()
    step3.on_success_step = step4
    step3.on_failure_step = step4
    step3.save()
    step4.on_success_step = None
    step4.on_failure_step = None
    step4.save()
    
    tool_update, _ = ToolDefinition.objects.get_or_create(name="update_conversation_state")
    tool_stubs, _ = ToolDefinition.objects.get_or_create(name="get_empty_grips_stubs")
    step1.available_tools.add(tool_update, tool_stubs)
    step2.available_tools.clear()
    step3.available_tools.clear()
    step4.available_tools.clear()

def seed_nm_self_improvement(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema=None):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="NM_Self-improvement",
        defaults={'description': "Phase 3: Meta-self reflection on NightManager execution patterns across model rotations.", 'is_autonomous': True, 'is_canonical': True, 'category': 'SYSTEM'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()

    schema_bp = None
    if ResponseSchema:
        schema_bp, _ = ResponseSchema.objects.get_or_create(
            name="CognitiveBlueprint_Schema",
            defaults={'schema_type': 'pydantic', 'pydantic_model_name': 'CognitiveBlueprintProposal'}
        )

    step1 = ReasoningStep.objects.create(
        blueprint=bp, name="Meta-Performance Contemplation", is_start_node=True, is_canonical=True,
        system_prompt="Goal: Review overall NightManager execution performance across model runs. Measure yourself against the best human. Proactively use `inspect_nightmanager_performance` to analyze quantitative stats, and use `record_signal` to document long-running faint signals.\nAction: Write a detailed summary.",
        evaluation_criteria="Did the LLM write a summary?", max_retries=3, max_new_tokens=800
    )
    step2 = ReasoningStep.objects.create(
        blueprint=bp, name="Blueprint Evolution Contemplation", is_canonical=True,
        system_prompt="Goal: Propose an updated NightManager Blueprint with any amended ReasoningSteps. Be proactive, inclined to tinker even if things are good, and proactive in shelving problems that are outside your scope.\nAction: Write a proposed blueprint specification.",
        evaluation_criteria="Did the LLM write a proposal?", max_retries=3, max_new_tokens=800
    )
    step3 = ReasoningStep.objects.create(
        blueprint=bp, name="Act (Construct Blueprints)", is_canonical=True, output_schema=schema_bp,
        system_prompt="Goal: Autonomously construct the new cognitive blueprints or tools.\nAction: Output the CognitiveBlueprintProposal schema.",
        evaluation_criteria="Did the LLM output the blueprint proposal schema?", max_retries=3, max_new_tokens=800
    )

    step1.on_success_step = step2
    step1.on_failure_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.on_failure_step = step3
    step2.save()
    step3.on_success_step = None
    step3.on_failure_step = None
    step3.save()
    
    tool_update, _ = ToolDefinition.objects.get_or_create(name="update_conversation_state")
    tool_inspect_nm, _ = ToolDefinition.objects.get_or_create(
        name="inspect_nightmanager_performance",
        defaults={"tool_type": "builtin", "python_path": "metacognition.meta_tools.inspect_nightmanager_performance"}
    )
    tool_record_signal, _ = ToolDefinition.objects.get_or_create(
        name="record_signal",
        defaults={"tool_type": "builtin", "python_path": "metacognition.meta_tools.record_signal"}
    )
    
    step3.available_tools.clear()
    step1.available_tools.add(tool_record_signal, tool_inspect_nm)
    step2.available_tools.clear()

def seed_nightmanager(CognitiveBlueprint, ReasoningStep, ResponseSchema, ToolDefinition):
    seed_nm_housekeeping(CognitiveBlueprint, ReasoningStep, ToolDefinition)
    seed_nm_deep_system_evaluation(CognitiveBlueprint, ReasoningStep, ToolDefinition)
    seed_nm_optimize_reasoning(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema)
    seed_nm_refine_rag_grips(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema)
    seed_nm_formulate_benchmarks(CognitiveBlueprint, ReasoningStep, ToolDefinition)
    seed_nm_system_modifications(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema)
    seed_nm_self_improvement(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema)


    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="NightManager",
        defaults={
            'description': "Master orchestration blueprint for autonomous nightly system review, maintenance, and self-evolution.",
            'is_autonomous': True,
            'is_canonical': True,
            'category': 'SYSTEM'
        }
    )

    ReasoningStep.objects.filter(blueprint=bp).delete()

    bp_housekeeping = CognitiveBlueprint.objects.get(name="NM_Housekeeping")
    bp_eval = CognitiveBlueprint.objects.get(name="NM_Deep_system_evaluation")
    bp_mods = CognitiveBlueprint.objects.get(name="NM_Ideas_for_System_Modifications")
    bp_self = CognitiveBlueprint.objects.get(name="NM_Self-improvement")

    step1 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Step 1: Housekeeping",
        is_start_node=True,
        is_canonical=True,
        sub_blueprint=bp_housekeeping,
        system_prompt=(
            "The work in this moment is to execute Phase 0 Housekeeping to contribute to the overall goal of NightManager system maintenance."
        ),
        evaluation_criteria="Did the housekeeping sub-blueprint complete?",
        max_retries=1,
    )
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Step 2: Deep System Evaluation",
        is_canonical=True,
        sub_blueprint=bp_eval,
        system_prompt=(
            "The work in this moment is to execute Phase 1 Deep System Evaluation to contribute to the overall goal of NightManager system maintenance."
        ),
        evaluation_criteria="Did deep system evaluation complete?",
        max_retries=1,
    )

    step3 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Step 3: Ideas for System Modifications",
        is_canonical=True,
        sub_blueprint=bp_mods,
        system_prompt=(
            "The work in this moment is to execute Phase 2 Ideas for System Modifications to contribute to the overall goal of NightManager system maintenance."
        ),
        evaluation_criteria="Did system modifications review complete?",
        max_retries=1,
    )

    step4 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Step 4: Self-Improvement",
        is_canonical=True,
        sub_blueprint=bp_self,
        system_prompt=(
            "The work in this moment is to execute Phase 3 Self-Improvement to contribute to the overall goal of NightManager system maintenance."
        ),
        evaluation_criteria="Did self-improvement complete?",
        max_retries=1,
    )

    step1.on_success_step = step2
    step1.on_failure_step = step2
    step1.save()
    
    step2.on_success_step = step3
    step2.on_failure_step = step3
    step2.save()

    step3.on_success_step = step4
    step3.on_failure_step = step4
    step3.save()

    step4.on_success_step = None
    step4.on_failure_step = None
    step4.save()

    tool_update, _ = ToolDefinition.objects.get_or_create(name="update_conversation_state")
    for s in [step1, step2, step3, step4]:
        s.available_tools.add(tool_update)

    from django.apps import apps
    if apps.is_installed('verbal_tasks'):
        try:
            from verbal_tasks.models import ScheduledTask
            
            # 1. Performance Scoring at 8:30 PM (prior to NightManager)
            ScheduledTask.objects.update_or_create(
                name='Nightly Performance Scoring',
                defaults={
                    'task_name': 'metacognition.tasks.task_update_performance_scores',
                    'cron_expression': '30 20 * * *',
                    'is_active': True,
                }
            )

            # 2. NightManager Daily Maintenance at 9:00 PM (21:00)
            ScheduledTask.objects.update_or_create(
                name='NightManager Daily Maintenance',
                defaults={
                    'task_name': 'metacognition.tasks.task_run_blueprint_async',
                    'cron_expression': '0 21 * * *',
                    'kwargs_json': {'blueprint_id': bp.id, 'user_prompt': 'Perform nightly maintenance.'},
                    'is_active': True,
                }
            )

            # 3. State Tree Compaction at 10:00 PM (22:00)
            ScheduledTask.objects.update_or_create(
                name='Nightly State Tree Compaction',
                defaults={
                    'task_name': 'metacognition.tasks.task_compact_conversation_state_trees',
                    'cron_expression': '0 22 * * *',
                    'is_active': True,
                }
            )

            # 4. Variant Pruning weekly on Sunday at 3:00 AM (03:00)
            ScheduledTask.objects.update_or_create(
                name='Weekly ReasoningStep Variant Pruning',
                defaults={
                    'task_name': 'metacognition.tasks.task_prune_reasoning_step_variants',
                    'cron_expression': '0 3 * * 0',
                    'is_active': True,
                }
            )
        except Exception:
            pass

def seed_grill_me(CognitiveBlueprint, ReasoningStep):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="Grill me!",
        defaults={
            'description': "By asking pointed and insightful questions of the user, elicit all the details of the problem",
            'is_canonical': True,
            'is_autonomous': False,
            'category': 'REASONING',
        }
    )

    ReasoningStep.objects.filter(blueprint=bp).delete()

    grill_step = ReasoningStep.objects.create(
        blueprint=bp,
        name="Grill User",
        system_prompt=(
            "You are conducting a focused, one-question-at-a-time scoping interview.\n"
            "While interviewing (when the user has NOT asked to stop), reply in 2-3 short sentences maximum:\n"
            "1. Briefly acknowledge what the user just clarified.\n"
            "2. Ask EXACTLY ONE pointed, high-leverage follow-up question (targeting the single most important "
            "missing detail such as scope, actors, rules/mechanisms, data, failure risks, or dependencies).\n"
            "Do NOT use numbered lists, bullet lists, or multi-part sub-questions (use at most one '?').\n\n"
            "STOPPING RULE (HIGHEST PRIORITY): Inspect the user's VERY LAST message. If the user says "
            "\"That's enough\", \"stop\", or asks to summarize, STOP interviewing immediately—do NOT ask any "
            "question (zero '?' characters). Instead, write a concise 2-4 sentence summary of all requirements "
            "gathered in the conversation so far."
        ),
        is_start_node=True,
        is_canonical=True,
        max_new_tokens=300,
        evaluation_criteria=(
            "Inspect ONLY the latest USER message (do NOT output passed=True merely because the assistant asked a good question). "
            "Did the USER explicitly indicate they want to stop questioning (e.g. \"That's enough\" or an equivalent stopping phrase)? "
            "If the user has NOT asked to stop and the assistant is presenting a clarifying question for the user to answer, "
            "you MUST output passed=False so the self-loop pauses (`USER_INPUT_REQUIRED`) and presents this turn's question "
            "directly to the user. Output passed=True ONLY when the user's latest message explicitly ends the questioning."
        ),
    )

    # Single-step conversational self-loop:
    # - passed=False -> _intercept_failure sets USER_INPUT_REQUIRED, pausing the checkpoint and presenting
    #   this step's question immediately to the user as an intermediate turn reply.
    # - passed=True -> concludes the loop cleanly once the user says "That's enough".
    grill_step.on_failure_step = grill_step
    grill_step.on_success_step = None
    grill_step.save()

def seed_computational_logic(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="Computational Logic",
        defaults={
            'description': "Solve counting, mathematical, or logical problems by writing and executing Python in the sandbox.",
            'is_canonical': True,
            'is_autonomous': True,
            'category': 'REASONING',
        }
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()
    step1 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Write and Run Python",
        system_prompt=(
            "You are a computational problem solver. Write a concise, self-contained Python script using simple "
            "`print()` statements and execute it with the `python_sandbox` tool to compute the exact answer to the "
            "user's question. Do NOT guess, count in prose, or approximate without running Python. If the sandbox "
            "reports a syntax or runtime error, fix the script and re-run `python_sandbox`."
        ),
        is_start_node=True,
        max_retries=3,
    )
    python_sandbox_tool = ToolDefinition.objects.filter(name="python_sandbox").first()
    if python_sandbox_tool:
        step1.available_tools.add(python_sandbox_tool)

    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Report Calculated Result",
        system_prompt=(
            "Inspect the actual `[SYSTEM: Sandbox Execution ...]` stdout from the previous step against the user's "
            "question. Do NOT invent numbers that were not printed by Python. State the verified answer clearly, "
            "then add 1-2 concise sentences of honest epistemic reflection: note why the executed script makes you "
            "confident in the result (even if it surprises token-based intuition), and explicitly flag any key "
            "modeling assumptions, approximations, or external library behavior you cannot inspect directly. "
            "If sandbox execution failed or produced empty output, state briefly what failed so the previous step "
            "can re-run."
        ),
        evaluation_criteria=(
            "Pass ONLY if `python_sandbox` executed cleanly (`Sandbox Execution Succeeded`, RC=0) with concrete "
            "non-empty stdout addressing the prompt, and the response accurately states those observed outputs "
            "without contradiction."
        ),
        max_retries=2,
    )
    step1.on_success_step = step2
    step1.save()
    step2.on_success_step = None
    step2.on_failure_step = step1  # Level-1 loop-back
    step2.save()

def seed_reasoning_with_code_sandbox(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="Reasoning with Code Sandbox",
        defaults={'description': "Multi-step analytical reasoning and mathematical verification using the Python code sandbox.", 'is_canonical': True, 'category': 'REASONING'}
    )
    ReasoningStep.objects.filter(blueprint=bp).delete()
    python_sandbox_tool = ToolDefinition.objects.filter(name="python_sandbox").first()

    step1 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Model Formulation & Sandbox Execution",
        system_prompt=(
            "You are a scientific research assistant specializing in experimental and engineering analysis. "
            "Formulate the analytical equations for the user's problem. "
            "Write and execute a clean, concise Python script using the `python_sandbox` tool to calculate exact numerical values, "
            "trade-off curves, or parameter grids. Use simple print() statements to display the calculated results clearly. "
            "When finished executing scripts, output an empty `tool_calls: []` list to advance to synthesis."
        ),
        is_start_node=True,
        max_new_tokens=1500,
    )
    if python_sandbox_tool:
        step1.available_tools.add(python_sandbox_tool)

    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Synthesis & Design Recommendation",
        system_prompt=(
            "Review the sandbox calculation outputs. Verify that `python_sandbox` executed without errors and produced "
            "concrete numerical values. If verified, synthesize a structured response for the researcher including: "
            "1) Analytical formulation, 2) Key data points and trade-off table strictly matching the sandbox stdout, "
            "and 3) Practical recommendations for experiment design factor levels. If the sandbox failed or was skipped, "
            "critique what must be computed so the previous step can re-run."
        ),
        evaluation_criteria=(
            "Pass only if `python_sandbox` executed cleanly (RC=0) with concrete printed results and the synthesized "
            "response accurately reflects those observed values."
        ),
        max_retries=2,
        max_new_tokens=1500,
    )
    step1.on_success_step = step2
    step1.save()
    step2.on_failure_step = step1
    step2.save()

def seed_escalation_of_effort(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="Escalation of Effort",
        defaults={'description': "Research APIs dynamically, solve the problem with execution, and summarize the result.", 'is_canonical': True, 'category': 'REASONING'}
    )
    
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Introspection and Planning",
        system_prompt="You are a senior software engineer. The user has provided a complex request. Write a Python script to explore the environment (e.g., using `dir()`, `help()`, or reading docstrings of relevant modules) to understand how to solve the problem. Your script will be executed in the sandbox.",
        is_start_node=True,
    )
    python_sandbox_tool = ToolDefinition.objects.filter(name="python_sandbox").first()
    step1.save()
    if python_sandbox_tool:
        step1.available_tools.add(python_sandbox_tool)

    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Execution",
        system_prompt="Review the sandbox execution output from your previous introspection step. Now, write and run the final Python script via `python_sandbox` to solve the user's original request.",
    )
    if python_sandbox_tool:
        step2.available_tools.add(python_sandbox_tool)

    step3 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Validation and Formulation",
        system_prompt=(
            "Review the sandbox execution output from your final script. Confirm that the script executed without "
            "unhandled exceptions and answered the prompt. Formulate a clear natural-language response summarizing "
            "the verified results (e.g. Expected Utility, Final Table, discovered entities). Do NOT dump raw code."
        ),
        evaluation_criteria=(
            "Pass only if `python_sandbox` executed cleanly without unhandled errors in the execution step and the "
            "formulated response clearly answers the user's original prompt from those outputs."
        ),
        max_retries=2,
    )

    step1.on_success_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.save()
    step3.on_failure_step = step2
    step3.save()

def cleanup_legacy_corruptions(CognitiveBlueprint):
    """
    Cleans up legacy and malformed blueprints:
    - Blueprints whose names start with punctuation (e.g. ':', ']', '[')
    - Duplicate/redundant blueprint proposals (e.g. 'CognitiveBlueprintProposal' vs canonical 'Propose Blueprint')
    """
    from .models import bypass_canonical_lock
    with bypass_canonical_lock():
        for bp in CognitiveBlueprint.objects.all():
            name = bp.name.strip()
            if name.startswith((':', ']', '[', '?', '!')):
                bp.delete()
            elif name in ("CognitiveBlueprintProposal",):
                bp.delete()


def seed_all():
    from .models import bypass_canonical_lock
    ToolDefinition = apps.get_model('metacognition', 'ToolDefinition')
    CognitiveBlueprint = apps.get_model('metacognition', 'CognitiveBlueprint')
    ReasoningStep = apps.get_model('metacognition', 'ReasoningStep')
    ResponseSchema = apps.get_model('metacognition', 'ResponseSchema')

    with bypass_canonical_lock():
        cleanup_legacy_corruptions(CognitiveBlueprint)
        seed_tools(ToolDefinition)
        seed_architect(CognitiveBlueprint, ReasoningStep)
        seed_nightmanager(CognitiveBlueprint, ReasoningStep, ResponseSchema, ToolDefinition)
        seed_grill_me(CognitiveBlueprint, ReasoningStep)
        seed_escalation_of_effort(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        seed_computational_logic(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        seed_reasoning_with_code_sandbox(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        seed_lint_grips_node(CognitiveBlueprint, ReasoningStep, ResponseSchema)
        seed_lint_grips_edge(CognitiveBlueprint, ReasoningStep, ResponseSchema)
        seed_grips_stub_filler(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        seed_digest_document_chunk(CognitiveBlueprint, ReasoningStep, ResponseSchema)
        seed_evaluate_concept_neighbors(CognitiveBlueprint, ReasoningStep, ResponseSchema)
        seed_evaluate_cross_domain(CognitiveBlueprint, ReasoningStep, ResponseSchema)
        seed_research_evaluation(CognitiveBlueprint, ReasoningStep, ResponseSchema)
        seed_strategic_plan(CognitiveBlueprint, ReasoningStep, ResponseSchema)
        seed_task_decomposer(CognitiveBlueprint, ReasoningStep, ResponseSchema, ToolDefinition)
        seed_propose_blueprint(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        seed_deep_reader(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema)
        seed_evidence_extractor(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        seed_visual_evidence_investigator(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        seed_document_config_author(CognitiveBlueprint, ReasoningStep, ToolDefinition)


def seed_document_config_author(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    """
    Seeds the canonical zero-sandbox Document & Config Author blueprint.
    Creates validated YAML, JSON, Markdown, CSV, or plain-text files in the
    conversation workspace (safe in RESTRICTED mode), while presenting
    reStructuredText (.rst) in chat for human copy/paste review.
    """
    from .models import bypass_canonical_lock

    with bypass_canonical_lock():
        bp, _ = CognitiveBlueprint.objects.update_or_create(
            name="Document & Config Author",
            defaults={
                "description": (
                    "Zero-sandbox author for validated YAML, JSON, Markdown, CSV, and text files saved "
                    "to the conversation workspace (and chat-rendered reStructuredText for safe copy/paste)."
                ),
                "is_canonical": True,
                "is_autonomous": True,
                "category": "REASONING",
                "output_kind": "ANSWER",
            },
        )

        ReasoningStep.objects.filter(blueprint=bp).delete()

        list_tool = ToolDefinition.objects.filter(name="list_workspace_files").first()
        read_tool = ToolDefinition.objects.filter(name="read_workspace_file").first()
        write_tool = ToolDefinition.objects.filter(name="write_workspace_file").first()

        step1 = ReasoningStep.objects.create(
            blueprint=bp,
            name="Draft & Save Document",
            is_start_node=True,
            include_state_tree=True,
            max_retries=3,
            system_prompt=(
                "You are a meticulous technical document and configuration author working in a zero-sandbox workspace.\n"
                "Rules:\n"
                "1. If the user wants a YAML (.yaml/.yml), JSON (.json), Markdown (.md), CSV (.csv), or plain-text (.txt) "
                "file—or wants to update an existing workspace document—use `list_workspace_files` / `read_workspace_file` "
                "when needed and save the complete validated file with `write_workspace_file`.\n"
                "2. If `write_workspace_file` returns a syntax or validation error, fix the issue and call "
                "`write_workspace_file` again until it succeeds.\n"
                "3. Never include executable shebangs (`#!`) or unsafe YAML tags (`!!python/...`).\n"
                "4. IMPORTANT for reStructuredText (.rst): Do NOT attempt to write `.rst` files to disk. Instead, "
                "output an empty `tool_calls: []` list immediately so the presentation step renders the complete "
                "reStructuredText inside a fenced ```rst code block in chat for the user to inspect and copy/paste."
            ),
            evaluation_criteria=(
                "Output passed=True if either (a) `write_workspace_file` succeeded without errors for the requested "
                "YAML/JSON/Markdown/CSV/text deliverable, OR (b) the user asked for reStructuredText (.rst) which is "
                "chat-only and will be presented in the next step. Output passed=False if a requested file write failed "
                "with a syntax/validation error and has not yet been fixed."
            ),
        )
        for tool in (list_tool, read_tool, write_tool):
            if tool:
                step1.available_tools.add(tool)

        step2 = ReasoningStep.objects.create(
            blueprint=bp,
            name="Summarize & Present Deliverable",
            include_state_tree=True,
            system_prompt=(
                "Present the finished deliverable clearly to the user:\n"
                "- If a file was saved via `write_workspace_file`, name the exact saved file, confirm it passed "
                "validation and is ready to download in the Workspace Files panel, and briefly summarize its structure "
                "and any key assumptions.\n"
                "- If the user requested reStructuredText (.rst), render the complete, clean reStructuredText inside a "
                "single fenced ```rst code block so the user can review and copy/paste it safely (note that .rst is "
                "intentionally kept chat-only rather than written to disk)."
            ),
            max_new_tokens=1800,
        )

        step1.on_success_step = step2
        step1.on_failure_step = step1
        step1.save()


def seed_evidence_extractor(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    """
    Seeds the canonical Evidence Extractor blueprint.
    Demonstrates pure_tool deterministic retrieval followed by flexible, citation-grounded excerpt extraction.
    """
    from .models import bypass_canonical_lock
    with bypass_canonical_lock():
        bp, _ = CognitiveBlueprint.objects.update_or_create(
            name="Evidence Extractor",
            defaults={
                'description': "Retrieves relevant literature chunks deterministically and extracts cited, quantitative empirical findings into working memory.",
                'is_canonical': True,
                'is_autonomous': True,
                'category': 'REASONING'
            }
        )

        ReasoningStep.objects.filter(blueprint=bp).delete()

        doc_tool = ToolDefinition.objects.filter(name="document_reader").first()
        if not doc_tool:
            doc_tool = ToolDefinition.objects.filter(name__icontains="search").first()

        step1 = ReasoningStep.objects.create(
            blueprint=bp,
            name="Retrieve Literature Chunks",
            is_start_node=True,
            execution_mode="pure_tool",
            deterministic_tool=doc_tool,
            tool_args_mapping={"action": "search_document", "query": "$user_prompt", "k": 3},
            system_prompt="Deterministic tool execution: Queries the corpus index for top-matching literature passages.",
        )

        step2 = ReasoningStep.objects.create(
            blueprint=bp,
            name="Extract Cited Empirical Finding",
            execution_mode="llm",
            include_state_tree=True,
            system_prompt=(
                "You are an empirical evidence analyst.\n"
                "Examine the retrieved literature chunks provided in your Scratchpad Variables or Working Context.\n\n"
                "Goal: Extract the most relevant factual finding directly addressing the question or active task.\n\n"
                "Guidelines:\n"
                "1. Extract a concise, focused excerpt (typically 1 to 3 sentences). Do not impose an arbitrary word limit, but avoid unnecessary filler.\n"
                "2. Retain all quantitative measurements, experimental parameters, sensor types, error margins, or operating conditions.\n"
                "3. Format each finding with an academic citation header: [Author, Year - Section/Page].\n"
                "4. If the retrieved text contains only superficial definitions (e.g. dictionary entries) or lacks empirical relevance, state: 'No empirical evidence found in corpus.'\n\n"
                "Output format:\n"
                "- Finding: <Exact or tightly focused excerpt>\n"
                "- Citation: [Author, Year]\n"
                "- Relevance: <One sentence explaining significance to the active goal>"
            ),
        )

        step1.on_success_step = step2
        step1.on_failure_step = step2
        step1.save()


def seed_visual_evidence_investigator(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    """
    Seeds the canonical Visual Evidence Investigator blueprint.
    Demonstrates pure_tool retrieval followed by on-demand multimodal visual inspection of figure assets.
    """
    from .models import bypass_canonical_lock
    with bypass_canonical_lock():
        bp, _ = CognitiveBlueprint.objects.update_or_create(
            name="Visual Evidence Investigator",
            defaults={
                'description': "Retrieves literature chunks deterministically and inspects charts, plots, and figures using multimodal tools to extract exact numerical and empirical evidence into working memory.",
                'is_canonical': True,
                'is_autonomous': True,
                'category': 'REASONING'
            }
        )

        ReasoningStep.objects.filter(blueprint=bp).delete()

        doc_tool = ToolDefinition.objects.filter(name="document_reader").first()
        vision_tool = ToolDefinition.objects.filter(name="inspect_chart_image").first()

        step1 = ReasoningStep.objects.create(
            blueprint=bp,
            name="Retrieve Literature & Figures",
            is_start_node=True,
            execution_mode="pure_tool",
            deterministic_tool=doc_tool,
            tool_args_mapping={"action": "search_document", "query": "$user_prompt", "k": 3},
            system_prompt="Deterministic tool execution: Queries the corpus index for top-matching literature passages and figure chunks.",
        )

        step2 = ReasoningStep.objects.create(
            blueprint=bp,
            name="Inspect Visual Figures",
            execution_mode="llm",
            system_prompt=(
                "You are a visual inspection coordinator specialized in scientific figures, charts, and plots.\n"
                "Examine the retrieved literature chunks in your context.\n\n"
                "Instructions:\n"
                "1. If a retrieved chunk represents a visual figure (Type: Visual Figure) with an image asset, and the user's inquiry requires precise numerical values, plot coordinates, or visual trend details from that image:\n"
                "   Call the `inspect_chart_image` tool with `image_path` set to the asset path and `query` set to your extraction goal.\n"
                "2. When all necessary figure inspections are complete, output an empty list [] to proceed directly to final evidence synthesis."
            ),
        )
        if vision_tool:
            step2.available_tools.add(vision_tool)

        step3 = ReasoningStep.objects.create(
            blueprint=bp,
            name="Synthesize Empirical Findings",
            execution_mode="llm",
            include_state_tree=True,
            system_prompt=(
                "You are an empirical evidence analyst specialized in scientific figures, charts, and plots.\n"
                "Examine the retrieved literature chunks and visual inspection results in your working memory.\n\n"
                "Instructions:\n"
                "1. Synthesize your final findings clearly, retaining all exact numbers, units, and conditions from the inspected plots.\n"
                "2. Cite every finding with an authoritative citation header: [Author (Year) — Figure N] or [Author (Year) — Section: Name].\n\n"
                "Output format:\n"
                "- Finding: <Focused excerpt with exact numeric parameters>\n"
                "- Citation: [Author (Year) — Figure N]\n"
                "- Visual Evidence: <Observed plot curves, axes, or data points from visual inspection>"
            ),
        )

        step1.on_success_step = step2
        step1.on_failure_step = step2
        step1.save()

        step2.on_success_step = step3
        step2.on_failure_step = step3
        step2.save()


def seed_deep_reader(CognitiveBlueprint, ReasoningStep, ToolDefinition, ResponseSchema):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="Deep_Reader",
        defaults={
            'description': "Super retriever and synthesizer for augmenting RAG.",
            'is_canonical': True,
            'is_autonomous': True,
            'category': 'REASONING',
            'output_kind': 'CONTEXT',
        }
    )
    
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Gather Context",
        is_start_node=True,
        is_canonical=True,
        system_prompt=(
            "You are an intelligent knowledge gatherer. Use the available tools to search RAG chunks, "
            "Grips nodes, and past conversations to find information relevant to the user's prompt. "
            "Once you have observed sufficient tool results—or if the query is trivial or already includes a Context Report—output an empty `tool_calls: []` list immediately so the Distill Context step can synthesize the evidence. "
            "CRITICAL: If you are repeating this step because a previous evaluation marked the context as INCOMPLETE, "
            "you MUST look at the previous 'missing_terms' and execute new tool queries specifically to find them."
        ),
        evaluation_criteria="",
        max_retries=6,
    )
    
    import json
    schema_eval, _ = ResponseSchema.objects.update_or_create(
        name="DeepReaderEvaluation_Schema",
        defaults={
            'schema_type': 'json',
            'display_field': 'distilled_context',
            'json_schema': json.dumps({
                "type": "object",
                "properties": {
                    "reasoning": {
                        "type": "string",
                        "description": "Briefly evaluate which context items directly answer the user request and explicitly identify unrelated distractions to discard."
                    },
                    "status": {
                        "type": "string",
                        "enum": ["SUFFICIENT", "INCOMPLETE", "IRRELEVANT"],
                        "description": "Evaluate if the context is sufficient. Use INCOMPLETE if it's missing definitions or critical terms."
                    },
                    "missing_terms": {
                        "type": "string",
                        "description": "If INCOMPLETE, list the exact terms or topics to search for in the next pass."
                    },
                    "distilled_context": {
                        "type": "string",
                        "description": "If SUFFICIENT, output the dense, token-efficient summary here preserving only relevant facts with verifiable citations. Silently omit discarded distractors—never mention or add parenthetical notes about irrelevant items."
                    }
                },
                "required": ["reasoning", "status"]
            })
        }
    )
    if schema_eval.display_field != 'distilled_context':
        schema_eval.display_field = 'distilled_context'
        schema_eval.save(update_fields=['display_field'])
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Distill Context",
        is_canonical=True,
        system_prompt=(
            "You are an intelligent knowledge filter. Review ALL evidence across the conversation, including both "
            "any pre-retrieved Context Report sections (Semantic RAG, Grips, Lexical Search, Past Conversations) in the prompt "
            "and any tool outputs gathered in previous steps.\n"
            "1. Evaluate this material against the user's prompt.\n"
            "2. Even if one search tool returned no hits, treat the context as SUFFICIENT whenever any provided section or tool result contains relevant, novel facts.\n"
            "3. Only set status to IRRELEVANT if ALL sources are completely off-topic or trivially known.\n"
            "4. If promising evidence explicitly lacks definitions for new terms it introduced, set status to INCOMPLETE and list them in missing_terms.\n"
            "5. If SUFFICIENT, discard noisy/unrelated distractors and synthesize ONLY the relevant facts into `distilled_context` as a dense summary with verifiable citations (e.g., [ID: xxx]). Silently omit discarded items—do NOT mention, quote, or add parenthetical notes about irrelevant distractors in `distilled_context`."
        ),
        output_schema=schema_eval,
        evaluation_criteria="Check the JSON status field. If status is SUFFICIENT or IRRELEVANT, pass (True). If status is INCOMPLETE, fail (False).",
        max_retries=3,
    )
    
    step2.on_failure_step = step1
    step2.save()
    
    step1.on_success_step = step2
    step1.save()
    
    tool_rag, _ = ToolDefinition.objects.get_or_create(name="search_rag_chunks", defaults={"tool_type": "builtin", "python_path": "metacognition.meta_tools.search_rag_chunks"})
    tool_grips, _ = ToolDefinition.objects.get_or_create(name="search_grips_nodes", defaults={"tool_type": "builtin", "python_path": "metacognition.meta_tools.search_grips_nodes"})
    tool_past, _ = ToolDefinition.objects.get_or_create(name="search_past_conversations", defaults={"tool_type": "builtin", "python_path": "metacognition.meta_tools.search_past_conversations"})
    
    step1.available_tools.add(tool_rag, tool_grips, tool_past)

def seed_research_evaluation(CognitiveBlueprint, ReasoningStep, ResponseSchema, ToolDefinition=None):
    bp_eval, _ = CognitiveBlueprint.objects.update_or_create(
        name="ResearchEvaluation",
        defaults={'description': "Full end-to-end double-node research, planning, sandbox execution, and verification pipeline.", 'is_canonical': True, 'is_autonomous': True, 'category': 'REASONING'}
    )
    if ToolDefinition is None:
        ToolDefinition = apps.get_model('metacognition', 'ToolDefinition')
    
    schema_research, _ = ResponseSchema.objects.get_or_create(
        name="ResearchEvaluation_Schema", defaults={'schema_type': 'pydantic', 'pydantic_model_name': 'ResearchEvaluation'}
    )
    schema_plan, _ = ResponseSchema.objects.get_or_create(
        name="StrategicPlan_Schema", defaults={'schema_type': 'pydantic', 'pydantic_model_name': 'StrategicPlan'}
    )
    python_sandbox_tool, _ = ToolDefinition.objects.get_or_create(
        name="python_sandbox",
        defaults={
            "description": "Action hook: python_sandbox",
            "tool_type": "builtin",
            "python_path": "metacognition.actions.python_sandbox",
            "capability_category": "CODE_EXECUTION",
            "required_clearance": "TRUSTED",
            "input_schema": '{"type": "object", "properties": {"code": {"type": "string", "description": "Python code string to execute"}}, "required": ["code"]}',
            "is_active": True,
            "is_promoted": True,
        },
    )
    
    ReasoningStep.objects.filter(blueprint=bp_eval).delete()
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp_eval, name="Research",
        system_prompt=(
            "You are a meticulous researcher. Analyze the user's request. If repository-specific library APIs "
            "or internal corpus documents are needed, set status='SEARCHING' with targeted RAG/Grips queries. "
            "For self-contained algorithmic, counting, math, or standard numpy simulation requests, output "
            "status='SUFFICIENT' immediately so planning can begin."
        ),
        is_start_node=True, output_schema=schema_research, max_retries=2
    )
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp_eval, name="Plan",
        system_prompt=(
            "Review the user request and gathered research. Formulate a concise, step-by-step computational "
            "strategy to solve the problem via complete, self-contained Python execution."
        ),
        output_schema=schema_plan
    )
    
    step3 = ReasoningStep.objects.create(
        blueprint=bp_eval, name="Execute",
        system_prompt=(
            "You are a computational engineer. Write a complete, self-contained Python script using simple `print()` "
            "statements and execute it with the `python_sandbox` tool to compute the exact answer. "
            "Do NOT guess or approximate numbers without running Python. If the sandbox reports a syntax or runtime error, "
            "fix the script and re-run `python_sandbox`."
        ),
        max_retries=4
    )
    step3.available_tools.add(python_sandbox_tool)
    
    step4 = ReasoningStep.objects.create(
        blueprint=bp_eval, name="Critique",
        system_prompt=(
            "You are a senior data scientist. Inspect the actual `[SYSTEM: Sandbox Execution ...]` stdout and results "
            "above against the user's original question. Do NOT invent or copy numbers that were not printed by Python "
            "execution. State the verified quantitative result clearly, and add 1-2 concise sentences of honest "
            "epistemic reflection noting your confidence in the executed code plus any key assumptions, sampling "
            "variance, or external library behavior the result depends on—or state plainly what failed or remains "
            "uncomputed."
        ),
        evaluation_criteria=(
            "Pass ONLY if `python_sandbox` executed successfully (RC=0) with concrete non-empty stdout addressing "
            "all parts of the user prompt, and the response strictly matches those observed sandbox outputs."
        ),
        max_retries=2
    )
    
    step1.on_success_step = step2
    step1.on_failure_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.save()
    step3.on_success_step = step4
    step3.on_failure_step = step4
    step3.save()
    step4.on_failure_step = step2
    step4.save()

def seed_strategic_plan(CognitiveBlueprint, ReasoningStep, ResponseSchema):
    bp_strat, _ = CognitiveBlueprint.objects.update_or_create(
        name="StrategicPlan",
        defaults={
            'description': "High-capacity strategic planner: decomposes objectives into workstream items (phases, domains, questions, or lines of effort) in working memory, elaborates each iteratively, and compiles a complete Markdown plan.",
            'is_canonical': True,
            'is_autonomous': True,
            'category': 'REASONING',
        }
    )

    schema_plan, _ = ResponseSchema.objects.get_or_create(
        name="StrategicPlan_Schema", defaults={'schema_type': 'pydantic', 'pydantic_model_name': 'StrategicPlan'}
    )
    schema_phase, _ = ResponseSchema.objects.get_or_create(
        name="PhaseElaboration_Schema", defaults={'schema_type': 'pydantic', 'pydantic_model_name': 'PhaseElaboration'}
    )

    ReasoningStep.objects.filter(blueprint=bp_strat).delete()
    step1 = ReasoningStep.objects.create(
        blueprint=bp_strat,
        name="Plan Strategy",
        system_prompt=(
            "Formulate a high-level structured strategic plan for the user's objective: provide a concise "
            "context_summary and a list of top-level strategy_steps at a single level of granularity "
            "(whether sequential phases, parallel lines of effort, domains to address, or key questions—as many "
            "top-level items as naturally fit the problem). List ONLY top-level items; do NOT mix nested "
            "sub-steps or separate prerequisite entries into this list, because each item will be elaborated "
            "in detail in the next loop."
        ),
        is_start_node=True,
        include_state_tree=True,
        output_schema=schema_plan,
    )
    step2 = ReasoningStep.objects.create(
        blueprint=bp_strat,
        name="Elaborate Active Item",
        system_prompt=(
            "Inspect the single `>> [ACTIVE]` item in the Conversation State Tree above. "
            "Provide concrete, concise prerequisites/inputs, measurable deliverables/outcomes, and key risks "
            "with contingencies for ONLY that active item. Do not elaborate pending or completed items."
        ),
        include_state_tree=True,
        output_schema=schema_phase,
        max_retries=25,
        max_new_tokens=500,
    )
    step3 = ReasoningStep.objects.create(
        blueprint=bp_strat,
        name="Compile & Critique Strategic Plan",
        system_prompt=(
            "Review all completed items and their prerequisites, measurable deliverables, and risks/contingencies "
            "recorded in the conversation and working memory. Present the complete, unified strategic plan in clean "
            "Markdown, keeping each item to 3 short bullets (Prerequisites, Deliverables, Risks/Contingencies) and "
            "avoiding large tables so every completed item finishes cleanly without truncation."
        ),
        include_state_tree=True,
        evaluation_criteria=(
            "Pass only if the final Markdown strategic plan is coherent, actionable, covers every completed item "
            "from working memory, and finishes cleanly without truncation."
        ),
        max_retries=2,
        max_new_tokens=2000,
    )
    step1.on_success_step = step2
    step1.save()
    step2.on_success_step = step3
    step2.on_failure_step = step2  # Autonomous item-by-item working-memory loop
    step2.save()
    step3.on_failure_step = step1
    step3.save()

def seed_propose_blueprint(CognitiveBlueprint, ReasoningStep, ToolDefinition):
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="Propose Blueprint",
        defaults={'description': "Dynamically designs and saves a new CognitiveBlueprint to the database.", 'is_canonical': True, 'category': 'SYSTEM'}
    )
    
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    create_tool = ToolDefinition.objects.filter(name="create_blueprint").first()
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp, name="Blueprint Architect",
        system_prompt="You are a metacognitive architect. Your goal is to design a new agentic blueprint for a novel task. Use the 'create_blueprint' tool to save it. Return the name and ID of the created blueprint.",
        is_start_node=True,
    )
    if create_tool:
        step1.available_tools.add(create_tool)

    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Validate Blueprint Integrity",
        system_prompt=(
            "Inspect the preceding turn and confirm that `create_blueprint` executed without errors and persisted the new "
            "blueprint. Verify defined start nodes, valid tool assignments, and coherent routing logic. If `create_blueprint` "
            "was omitted or failed, reject immediately; otherwise summarize the saved blueprint's name, ID, and step topology."
        ),
        evaluation_criteria=(
            "Pass only if `create_blueprint` executed cleanly without errors and persisted a complete blueprint definition "
            "with valid steps and routing logic."
        ),
        max_retries=2
    )
    step1.on_success_step = step2
    step1.save()
    step2.on_failure_step = step1 # Level-1 loop-back
    step2.save()

def seed_task_decomposer(CognitiveBlueprint, ReasoningStep, ResponseSchema, ToolDefinition):
    from .models import bypass_canonical_lock

    with bypass_canonical_lock():
        if not CognitiveBlueprint.objects.filter(name="Evidence Extractor").exists():
            seed_evidence_extractor(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        if not CognitiveBlueprint.objects.filter(name="StrategicPlan").exists():
            seed_strategic_plan(CognitiveBlueprint, ReasoningStep, ResponseSchema)
        if not CognitiveBlueprint.objects.filter(name="Escalation of Effort").exists():
            seed_escalation_of_effort(CognitiveBlueprint, ReasoningStep, ToolDefinition)
        if not CognitiveBlueprint.objects.filter(name="Computational Logic").exists():
            seed_computational_logic(CognitiveBlueprint, ReasoningStep, ToolDefinition)

        bp, _ = CognitiveBlueprint.objects.update_or_create(
            name="Task Decomposer",
            defaults={
                'description': "Decomposes a multi-part request into a structured task queue and delegates each item to an appropriate sub-blueprint.",
                'is_canonical': True,
                'is_autonomous': True,
                'category': 'REASONING',
            }
        )

        schema_queue, _ = ResponseSchema.objects.get_or_create(
            name="TaskQueue_Schema", defaults={'schema_type': 'pydantic', 'pydantic_model_name': 'TaskQueue'}
        )

        ReasoningStep.objects.filter(blueprint=bp).delete()

        step1 = ReasoningStep.objects.create(
            blueprint=bp, name="Task Breakdown",
            system_prompt=(
                "Decompose the user's multi-part request into a structured JSON queue of distinct sub-tasks. "
                "Create one sub-task per distinct part of the user's request (no unnecessary splitting or extra filler tasks), "
                "and assign each sub-task to the most appropriate available sub-blueprint:\n"
                "- 'Evidence Extractor': Retrieve literature chunks from the corpus and extract cited empirical findings (zero-sandbox)\n"
                "- 'StrategicPlan': Draft a structured multi-item plan with prerequisites, deliverables, and risks (zero-sandbox)\n"
                "- 'Computational Logic': Focused Python calculation and verification (requires code-execution clearance)\n"
                "- 'Escalation of Effort': General-purpose Python execution worker (requires code-execution clearance)\n"
                "- 'Propose Blueprint': Blueprint design worker\n"
            ),
            is_start_node=True, output_schema=schema_queue
        )

        step2 = ReasoningStep.objects.create(
            blueprint=bp, name="Iterative Processor",
            system_prompt=(
                "Check the tasks in your Conversation State Tree and Scratchpad Variables.\n"
                "Find the next task whose status is IN_PROGRESS or PENDING, and execute it by calling `run_sub_blueprint` "
                "with `blueprint_name` and a clear, self-contained `task_prompt` (include any relevant findings already "
                "recorded from earlier tasks when the current task builds on them).\n"
                "Do NOT re-run tasks already marked COMPLETED. When every task in the Conversation State Tree is COMPLETED, "
                "output an empty `tool_calls: []` list to advance to Final Compiler."
            ),
            evaluation_criteria=(
                "Inspect the Conversation State Tree: output passed=True ONLY when every task in `tasks` is marked COMPLETED "
                "(zero PENDING or IN_PROGRESS tasks remain). If any task is still PENDING or IN_PROGRESS, output passed=False."
            ),
            max_retries=8
        )

        run_tool = ToolDefinition.objects.filter(name="run_sub_blueprint").first()
        update_tool = ToolDefinition.objects.filter(name="update_conversation_state").first()

        if run_tool:
            step2.available_tools.add(run_tool)
        if update_tool:
            step2.available_tools.add(update_tool)

        step3 = ReasoningStep.objects.create(
            blueprint=bp, name="Final Compiler",
            system_prompt=(
                "Inspect the execution history and Conversation State Tree resolutions above. "
                "Synthesize a clear, cohesive, factual final report addressing every sub-task based strictly on "
                "what the delegated sub-blueprints actually returned. Preserve key measurements and citations, "
                "and explicitly note if any sub-task was skipped or returned no findings."
            ),
        )

        step1.on_success_step = step2
        step1.save()
        step2.on_success_step = step3
        step2.on_failure_step = step2  # Loop back
        step2.save()
    
def seed_lint_grips_edge(CognitiveBlueprint, ReasoningStep, ResponseSchema):
    from metacognition.models import ToolDefinition
    import json
    
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="LintGripsEdge",
        defaults={
            'description': "Metacognitive blueprint that rewrites KnowledgeEdge justifications to be human-readable, removing placeholder terms.",
            'is_canonical': True,
            'is_autonomous': True,
            'category': 'GRIPS',
        }
    )
    
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    schema_dict = {
        "type": "object",
        "properties": {
            "edge_id": {"type": "integer", "description": "The ID of the edge being linted, exactly as provided in the prompt."},
            "improved_justification": {"type": "string", "description": "The rewritten, human-readable justification."}
        },
        "required": ["edge_id", "improved_justification"]
    }
    
    lint_tool, _ = ToolDefinition.objects.update_or_create(
        name="update_edge_justification",
        defaults={
            'description': "Saves the rewritten justification to the database.",
            'tool_type': 'builtin',
            'python_path': 'metacognition.actions.handle_edge_lint_tool',
            'input_schema': json.dumps(schema_dict)
        }
    )
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp, 
        name="Rewrite Justification",
        system_prompt="You are a meticulous editor. The user will provide a relationship justification containing placeholder terms like 'Concept A' or 'Concept B'. Rewrite it so that it NEVER uses placeholder terms. Instead, use the actual titles of the concepts. Ensure the justification sounds natural, professional, and clear for a human reader. Once done, you MUST use the `update_edge_justification` tool to save your work.", 
        is_start_node=True, 
    )
    step1.available_tools.add(lint_tool)
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Verify Justification Quality",
        system_prompt=(
            "Confirm that `update_edge_justification` executed successfully without errors and that all placeholder terms "
            "(e.g. 'Concept A', 'Concept B') have been replaced with specific domain concept titles. Reject if the tool failed "
            "or if any placeholder text remains."
        ),
        evaluation_criteria=(
            "Pass only if `update_edge_justification` executed cleanly without errors and the saved justification is clear "
            "and completely free of placeholders like Concept A/B."
        ),
        max_retries=2
    )
    step1.on_success_step = step2
    step1.save()
    step2.on_failure_step = step1 # Level-1 loop-back
    step2.save()

def seed_lint_grips_node(CognitiveBlueprint, ReasoningStep, ResponseSchema):
    from metacognition.models import ToolDefinition
    import json
    
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="LintGripsNode",
        defaults={
            'description': "Metacognitive blueprint that evaluates ConceptNodes against a style guide and rewrites them if invalid.",
            'is_canonical': True,
            'is_autonomous': True,
            'category': 'GRIPS',
        }
    )
    
    ReasoningStep.objects.filter(blueprint=bp).delete()
    ResponseSchema.objects.filter(name="NodeLintEvaluation").delete()
    
    eval_schema = ResponseSchema.objects.create(
        name="NodeLintEvaluation",
        description="Evaluates a ConceptNode against the Domain's style guide.",
        schema_type="json",
        json_schema=json.dumps({
            "type": "object",
            "properties": {
                "is_valid": {"type": "boolean", "description": "True if narrative has no contradictions or style issues."},
                "issue_flags": {
                    "type": "array", 
                    "items": {"type": "string"}, 
                    "description": "List of issue flags. Valid values: needs_citation, style_violation, needs_clarification, orphaned."
                },
                "suggested_fixes": {"type": "string", "description": "Suggested rewrites to fix issues"}
            },
            "required": ["is_valid", "issue_flags", "suggested_fixes"]
        })
    )
    
    schema_dict = {
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "The ID of the ConceptNode being linted."},
            "improved_narrative": {"type": "string", "description": "The rewritten narrative."}
        },
        "required": ["node_id", "improved_narrative"]
    }
    
    lint_tool, _ = ToolDefinition.objects.update_or_create(
        name="update_node_narrative",
        defaults={
            'description': "Saves the rewritten narrative to the database.",
            'tool_type': 'builtin',
            'python_path': 'metacognition.actions.handle_node_lint_tool',
            'input_schema': json.dumps(schema_dict)
        }
    )
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp, 
        name="Evaluate Node",
        system_prompt="You are a strict knowledge graph linter. Evaluate the provided ConceptNode narrative against the Domain Style Guide. Important: Contradictions should be treated as determinate negations (limitations, exceptions, or assumptions) or as relational edges, unless they are pure unresolvable nonsense. Do not flag valid Hegelian contradictions as errors. Output a NodeLintEvaluation.", 
        is_start_node=True, 
        output_schema=eval_schema,
        evaluation_criteria=(
            "Inspect the JSON output's `is_valid` field: output passed=True if `is_valid` is true (node already satisfies "
            "the style guide); output passed=False if `is_valid` is false so execution routes to Rewrite Node."
        ),
    )
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Rewrite Node",
        system_prompt="You are a meticulous editor. Review the existing ConceptNode narrative and apply the suggested fixes from the evaluation. Make sure to adhere to the Domain Style Guide and explicitly incorporate any exceptions or limitations. Once done, you MUST use the `update_node_narrative` tool to save your work.",
        evaluation_criteria="Pass only if `update_node_narrative` executed cleanly without errors and saved the updated narrative.",
        max_retries=2
    )
    step2.available_tools.add(lint_tool)
    step2.save()
    
    step1.on_success_step = None # Halts successfully
    step1.on_failure_step = step2 # If invalid, rewrite
    step1.save()
    
    step2.on_success_step = step1
    step2.on_failure_step = None # Halt and leave flags if failed twice
    step2.save()

def seed_digest_document_chunk(CognitiveBlueprint, ReasoningStep, ResponseSchema):
    from metacognition.models import ToolDefinition
    import json
    
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="DigestDocumentChunk",
        defaults={'description': "Extracts operational concepts and claims from a document chunk.", 'is_canonical': True, 'category': 'GRIPS'}
    )
    
    ReasoningStep.objects.filter(blueprint=bp).delete()
    ResponseSchema.objects.filter(name="ConceptExtraction").delete()
    
    schema_dict = {
        "type": "object",
        "properties": {
            "domain_id": {"type": "integer"},
            "document_id": {"type": "integer"},
            "concepts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "focus_hint": {"type": "string"},
                        "narrative_content": {"type": "string"},
                        "claims": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "subject": {"type": "string"},
                                    "predicate": {"type": "string", "enum": ["REQUIRES", "CAPABLE_OF", "INCOMPATIBLE_WITH", "HAS_PROPERTY", "IS_A", "PART_OF"]},
                                    "object": {"type": "string"},
                                    "qualifier": {"type": "string"}
                                },
                                "required": ["subject", "predicate", "object"]
                            }
                        }
                    },
                    "required": ["title", "focus_hint", "narrative_content"]
                }
            }
        },
        "required": ["domain_id", "document_id", "concepts"]
    }
    
    save_tool, _ = ToolDefinition.objects.update_or_create(
        name="create_concept_nodes_tool",
        defaults={
            'description': "Saves the extracted concepts and operational claims to the database.",
            'tool_type': 'builtin',
            'python_path': 'metacognition.actions.handle_create_concept_nodes_tool',
            'input_schema': json.dumps(schema_dict)
        }
    )
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp, 
        name="Extract Concepts",
        system_prompt=(
            "You are an expert ontologist. Extract the key operational concepts from the provided document chunk.\n"
            "RULES:\n"
            "1. 'title' MUST be a clean, descriptive concept name (e.g. 'Back-Door Criterion', 'Inverse Probability Weighting'). "
            "Never prefix titles with document IDs, category codes, numbers, or punctuation.\n"
            "2. 'narrative_content' MUST be an authoritative, in-depth explanation (at least 150-300 words) structured with Markdown headings: "
            "'## Definition', '## Operational Logic', and '## Empirical Context'. Single-sentence summaries are strictly rejected.\n"
            "3. For each concept, extract its operational logic (requirements, capabilities, incompatibilities, properties, composition) "
            "as structured claims using strictly the provided predicates.\n"
            "4. Once extracted, you MUST use the `create_concept_nodes_tool` to save them. If there are no operational concepts, output an empty list."
        ),
        is_start_node=True
    )
    step1.available_tools.add(save_tool)
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Validate Concept Quality",
        system_prompt=(
            "Inspect the preceding extraction turn. Confirm that `create_concept_nodes_tool` executed successfully without errors, "
            "and that the extracted concepts and claims have clean titles without malformed prefixes and adhere to the required "
            "Markdown sections (Definition, Operational Logic, Empirical Context). If the tool execution failed or was omitted, reject immediately."
        ),
        evaluation_criteria=(
            "Pass only if `create_concept_nodes_tool` executed successfully and the extracted concepts meet structure and heading requirements without malformed titles."
        ),
        max_retries=2
    )
    step1.on_success_step = step2
    step1.save()
    step2.on_failure_step = step1 # Level-1 loop-back
    step2.save()

def seed_evaluate_concept_neighbors(CognitiveBlueprint, ReasoningStep, ResponseSchema):
    from metacognition.models import ToolDefinition
    import json
    
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="EvaluateConceptNeighbors",
        defaults={'description': "Evaluates two concepts for merge/edge/distinct relation.", 'is_canonical': True, 'is_autonomous': True, 'category': 'GRIPS'}
    )
    
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    schema_dict = {
        "type": "object",
        "properties": {
            "source_id": {"type": "integer"},
            "target_id": {"type": "integer"},
            "decision": {"type": "string", "enum": ["MERGE", "EDGE", "DISTINCT"]},
            "justification": {"type": "string"}
        },
        "required": ["source_id", "target_id", "decision", "justification"]
    }
    
    eval_tool, _ = ToolDefinition.objects.update_or_create(
        name="evaluate_relationship_tool",
        defaults={
            'description': "Saves the evaluated relationship decision.",
            'tool_type': 'builtin',
            'python_path': 'metacognition.actions.handle_evaluate_concept_neighbors_tool',
            'input_schema': json.dumps(schema_dict)
        }
    )
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp, 
        name="Evaluate Neighbors",
        system_prompt="You are a Knowledge Graph Architect. Evaluate the relationship between Concept A and Concept B. Do they represent the EXACT SAME overarching domain concept (MERGE)? Are they related but distinct (EDGE)? Or are they completely unrelated (DISTINCT)? Use the `evaluate_relationship_tool` to record your decision.", 
        is_start_node=True
    )
    step1.available_tools.add(eval_tool)
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Verify Evaluation Quality",
        system_prompt=(
            "Confirm that `evaluate_relationship_tool` executed without errors and review the recorded decision "
            "(MERGE, EDGE, or DISTINCT) and justification. Ensure the rationale cites concrete semantic and structural "
            "attributes rather than vague assertions; reject if the tool failed or the rationale is unsubstantiated."
        ),
        evaluation_criteria=(
            "Pass only if `evaluate_relationship_tool` executed cleanly without errors and the recorded decision is "
            "supported by concrete factual rationale."
        ),
        max_retries=2
    )
    step1.on_success_step = step2
    step1.save()
    step2.on_failure_step = step1 # Level-1 loop-back
    step2.save()

def seed_evaluate_cross_domain(CognitiveBlueprint, ReasoningStep, ResponseSchema):
    from metacognition.models import ToolDefinition
    import json
    
    bp, _ = CognitiveBlueprint.objects.update_or_create(
        name="EvaluateCrossDomain",
        defaults={'description': "Evaluates concepts across domains for analogies.", 'is_canonical': True, 'is_autonomous': True, 'category': 'GRIPS'}
    )
    
    ReasoningStep.objects.filter(blueprint=bp).delete()
    
    schema_dict = {
        "type": "object",
        "properties": {
            "source_id": {"type": "integer"},
            "target_id": {"type": "integer"},
            "is_related": {"type": "boolean"},
            "justification": {"type": "string"}
        },
        "required": ["source_id", "target_id", "is_related", "justification"]
    }
    
    eval_tool, _ = ToolDefinition.objects.update_or_create(
        name="evaluate_cross_domain_tool",
        defaults={
            'description': "Saves the evaluated cross-domain relationship.",
            'tool_type': 'builtin',
            'python_path': 'metacognition.actions.handle_evaluate_cross_domain_tool',
            'input_schema': json.dumps(schema_dict)
        }
    )
    
    step1 = ReasoningStep.objects.create(
        blueprint=bp, 
        name="Evaluate Cross Domain",
        system_prompt="You are a Knowledge Graph Architect. Evaluate these two concepts from DIFFERENT domains and determine if they are fundamentally analogous or share a deep structural relationship. Use the `evaluate_cross_domain_tool` to record your decision.", 
        is_start_node=True
    )
    step1.available_tools.add(eval_tool)
    
    step2 = ReasoningStep.objects.create(
        blueprint=bp,
        name="Verify Structural Analogy",
        system_prompt=(
            "Confirm that `evaluate_cross_domain_tool` executed without errors and review its `is_related` decision. "
            "If `is_related` is true, verify that genuine structural isomorphism or functional correspondence is established "
            "(rejecting superficial analogies). If `is_related` is false, confirm that the absence of a structural analogy "
            "is clearly explained."
        ),
        evaluation_criteria=(
            "Pass only if `evaluate_cross_domain_tool` executed cleanly without errors AND either (`is_related=true` is "
            "grounded in genuine functional/structural correspondence, OR `is_related=false` is clearly justified)."
        ),
        max_retries=2
    )
    step1.on_success_step = step2
    step1.save()
    step2.on_failure_step = step1 # Level-1 loop-back
    step2.save()

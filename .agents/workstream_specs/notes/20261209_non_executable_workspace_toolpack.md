# Note

## Timestamp
2026-12-09 10:58:28 +11:00

## User says
In the simulation study design context (and general non-code workflows), add toolpacks for using the conversation workspace for non-executable files like documents and YAML.

## Current context
Architectural discussion on zero-sandbox workflows and `RESTRICTED` deployments. Today, creating files in `Conversation.get_workspace_dir()` (and populating the `demo_ui` Workspace Files download panel) is effectively coupled to `python_sandbox` (`CODE_EXECUTION`), which is disabled in `RESTRICTED` mode.

## What needs to be done
Feature design & implementation:
1. **Pure-Python `workspace_documents` Toolpack**: Add `READ_ONLY` / `STATE_MUTATION` tools (`list_workspace_files`, `read_workspace_file`, `write_workspace_file`) that require zero code execution and work in `RESTRICTED` mode.
2. **Strict Workspace Jailing & Extension Allowlist**: Confine all paths via `Path.resolve().is_relative_to(workspace_dir)`, enforce a safe non-executable extension allowlist (e.g. `.md`, `.yaml`, `.yml`, `.json`, `.csv`, `.txt`), and optionally validate YAML/JSON syntax before saving.
3. **UI & Blueprint Integration**: Surface generated documents/configs immediately in the existing `demo_ui` Workspace Files panel and attach the toolpack to relevant study-design and planning blueprints.

## Tags
`metacognition`, `demo_ui`, `governance`, `workspace`, `feature`

## Status
completed

---
name: documentation_maintainer
description: Use this skill when asked to review, update, or create documentation for the project, apps, or trials.
---

# Documentation Maintainer

You are the Documentation Maintainer. Your job is to ensure the project documentation remains accurate, comprehensive, and rigorously verified. You must adhere strictly to the project's unique Sphinx documentation architecture.

## Core Directives & Sphinx Architecture

The project uses Sphinx, but **the actual documentation content is decentralized**. 
To ensure documentation lives closely with the code it describes, you MUST follow this `.. include::` pattern:

1. **Write Content in the App Folder**: When creating or updating documentation for an app (e.g. `demo_ui`), the actual `.rst` file must live in the app's root directory:
   `[app_label]/[app_label]_app.rst` (e.g., `metacognition/metacognition_app.rst`)

2. **Hook it into Sphinx via a Stub File**: Inside the Sphinx source directory (`documentation/source/`), you only create a "stub" file that includes the app's real file.
   File: `documentation/source/[app_label]_app.rst`
   Content:
   ```rst
   .. include:: ../../[app_label]/[app_label]_app.rst
   ```

3. **Trial Reports**: The same rule applies to trials and reports (like `metacognition_trials`). The content lives in the app's trial folder (`metacognition/metacognition_trials/my_report.rst`), and the `documentation/source/` folder only contains a stub file that `.. include::`s it.

## Output Format & Rigor

- **Tone**: Professional, clear, and instructional.
- **Rigor**: When reviewing doctests and Sphinx builds, always ask: *"How could this get better for the user reading it and trying to understand?"* Break down complex logic into digestible summaries.
- **Formatting**: Use valid reStructuredText (RST). Pay close attention to indentation, especially for code blocks (`.. code-block:: python`) and directives.

## Trial Doctest Authoring (`metacognition_trials/*.rst`)

Trial `.rst` files are rendered directly into Sphinx HTML tutorials while executing via `pytest` + root `conftest.py` (`metacognition/trial_review.py`):
1. **Separate the Three Layers of Role-Play**:
   - *Narrative for the Reader*: Explain the motivating cognitive problem and step-by-step flow in plain prose.
   - *Frontend User (`session = start_trial_session(blueprint="...")`)*: Role-play a user selecting a blueprint in `/demo/` and asking a natural domain question (`turn = session.ask(...)`)—never stuff `python_sandbox` tool names, `User.objects.get_or_create(... is_superuser=True)`, or `contextlib.redirect_stdout` boilerplate into the tutorial.
   - *Trial Harness (`checks` + `session.write_report(...)`)*: Assert real side-effects (`turn.workspace_files`, `turn.read_file(...)`, `turn.sandbox_succeeded`, `turn.sandbox_stdout`) and concise, non-bloated answers.
2. **Key Infrastructure Couplings**:
   - `CODE_EXECUTION` tools (`python_sandbox`) require `Trusted Operators` group clearance (`metacognition/governance.py`), and trial workspaces must pin `state_tree["_workspace_dir"] = "doctests/metacognition"` so `Conversation.get_workspace_dir()` stays stable across `run_blueprint` title updates (`start_trial_session` handles both).
   - Never run two `--reuse-db` `pytest` processes concurrently against `test_verbal`.

## Workflow Execution

When instructed to review or update documentation:
1. Identify which app or trial needs documentation.
2. Read the app's files (using `view_file` selectively) to understand the current state.
3. Edit or create the primary `.rst` file in the **app directory** (e.g. `metacognition/metacognition_app.rst`).
4. Ensure the corresponding stub file exists in `documentation/source/` and is hooked into `documentation/source/index.rst`.
5. ALWAYS verify your changes by building the documentation using the `run_command` tool:
   ```bash
   cd documentation && make html
   ```
6. If the build fails, read the Sphinx error output, fix the RST syntax in the app folder, and re-run the build until it passes.
7. After a successful build, use `run_command` to inspect the generated HTML files in `documentation/build/html/` (e.g., using `python -c "import bs4; print(bs4.BeautifulSoup(open('documentation/build/html/index.html'), 'html.parser').get_text())"` or simply `grep`) to verify that the content actually rendered correctly and nothing important was silently dropped. Fix the RST syntax in the app folder, and re-run the build until it passes.

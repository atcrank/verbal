import logging
logger = logging.getLogger(__name__)

import pytest
import sys
import requests
import os
import datetime
import json
from django.core.management import call_command

from llm_api.models import Conversation


from django.core.signals import request_finished
from django.db import close_old_connections

@pytest.fixture(scope="session", autouse=True)
def isolate_pytest_media_and_runtime_flags():
    """
    Isolates MEDIA_ROOT for pytest/doctest runs so fixture uploads do not leak
    into media/documents/, and sets explicit runtime sync flags instead of sys.argv checks.
    """
    import shutil
    import tempfile
    from pathlib import Path
    from django.test.utils import override_settings

    temp_media = tempfile.mkdtemp(prefix="verbal_pytest_media_")
    temp_backups = tempfile.mkdtemp(prefix="verbal_pytest_backups_")
    ovr = override_settings(
        MEDIA_ROOT=Path(temp_media),
        BACKUP_DIR=Path(temp_backups),
        ENABLE_HOSTING_BACKEND_SYNC=False,
        ENABLE_LIVE_BACKEND_PING=False,
        ENABLE_GRIPS_AUTO_SYNC=False,
    )
    ovr.enable()
    try:
        yield
    finally:
        ovr.disable()
        shutil.rmtree(temp_media, ignore_errors=True)
        shutil.rmtree(temp_backups, ignore_errors=True)


@pytest.fixture(autouse=True)
def enable_db_access_for_doctests(transactional_db, request):
    """
    pytest-django strictly blocks database access by default.
    Using transactional_db allows real database commits across requests,
    test Client calls, and headless Playwright browser rendering.
    """
    from llm_api.models import LocalAIModel, SystemConfiguration
    from metacognition.models import CognitiveBlueprint
    from metacognition.seed import seed_all

    model_obj, _ = LocalAIModel.objects.get_or_create(
        hf_model_id="google/gemma-4-E2B-it",
        defaults={
            "name": "Gemma4-2B",
            "quantization_mode": LocalAIModel.QuantizationMode.NF4,
            "context_window": 60000,
        },
    )
    cfg = SystemConfiguration.get_solo()
    if not cfg.active_ollama_model_id or not cfg.active_local_model_id:
        cfg.hosting_backend = SystemConfiguration.HostingBackend.OLLAMA
        cfg.active_local_model = model_obj
        cfg.active_ollama_model = model_obj
        cfg.active_vllm_model = model_obj
        cfg.system_tokenizer = model_obj
        cfg.save()

    is_rst_doctest = bool(
        getattr(request.node, "fspath", None) and str(request.node.fspath).endswith(".rst")
    )
    if is_rst_doctest and not CognitiveBlueprint.objects.filter(name="Computational Logic").exists():
        seed_all()

@pytest.fixture(scope='session')
def django_db_setup(django_db_setup, django_db_blocker):
    """Loads the database fixture once per test session."""
    with django_db_blocker.unblock():
        try:
            call_command('loaddata', 'test_data.json')
            from background_resources.models import RAGChunk
            RAGChunk.objects.all().update(in_vector_index=False)
        except Exception as e:
            logger.info(f'\n⚠️ Could not load test_data.json fixture: {e}')
        try:
            from metacognition.seed import seed_all
            seed_all()
        except Exception as e:
            logger.info(f'\n⚠️ Could not run seed_all() during django_db_setup: {e}')

@pytest.fixture(scope='session', autouse=True)
def force_test_db_disconnect(django_db_setup, django_db_blocker):
    """
    Session-scoped fixture that yields during tests and forcefully severs
    all active Postgres connections to the test database right before teardown.
    Because it depends on django_db_setup, its teardown (post-yield) runs 
    strictly BEFORE pytest-django attempts to drop the database.
    """
    yield
    with django_db_blocker.unblock():
        from django.db import connection
        try:
            with connection.cursor() as cursor:
                cursor.execute('''
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND pid <> pg_backend_pid();
                ''')
        except Exception as e:
            pass


@pytest.fixture(autouse=True)
def clean_doctest_workspace(request):
    """Ensures stale files from prior trials never leak via the shared doctest workspace."""
    if getattr(request.node, "fspath", None) and str(request.node.fspath).endswith(".rst"):
        import shutil
        from django.conf import settings
        ws_dir = os.path.join(settings.BASE_DIR, "workspaces", "doctests", "metacognition")
        if os.path.exists(ws_dir):
            for item in os.listdir(ws_dir):
                if item == ".git":
                    continue
                item_path = os.path.join(ws_dir, item)
                try:
                    if os.path.isdir(item_path):
                        shutil.rmtree(item_path)
                    else:
                        os.remove(item_path)
                except Exception as exc:
                    logger.warning("Failed to clear stale doctest workspace item %s: %s", item_path, exc)


@pytest.fixture(autouse=True)
def force_proxy_for_tests():
    """
    Forces the AIService to act as a proxy client ('web' role) during testing.
    This prevents the test suite from attempting to load heavy LLMs into VRAM,
    and instead routes requests to the already-running local inference server.
    """
    from llm_api.ai_service import AIService
    original_role = AIService.role
    AIService.role = "web"
    yield
    AIService.role = original_role

def pytest_sessionstart(session):
    """Verify the inference server is reachable before running tests, and enforce web proxy role."""
    import os
    os.environ["VERBAL_ROLE"] = "web"
    try:
        from llm_api.ai_service import AIService
        AIService.role = "web"
    except Exception:
        pass

    from django.conf import settings
    inf_url = getattr(settings, "INFERENCE_URL", "http://127.0.0.1:8001/api/llm")
    ping_url = f"{inf_url.rstrip('/')}/internal/ping/"
    fallback_url = "http://127.0.0.1:8000/api/llm/internal/ping/"
    
    server_found = False
    ping_503_detail = None
    for url in [ping_url, fallback_url]:
        try:
            resp = requests.get(url, timeout=2)
            if resp.status_code in [200, 400, 404, 405]:
                server_found = True
                break
            if resp.status_code == 503:
                try:
                    payload = resp.json()
                    ping_503_detail = payload.get("error") or resp.text
                except Exception:
                    ping_503_detail = resp.text
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            continue

    if not server_found:
        if ping_503_detail:
            msg = f"\n❌ CRITICAL: Inference server at {inf_url} responded HTTP 503: {ping_503_detail}\n"
        else:
            msg = f"\n❌ CRITICAL: The local inference server is NOT running at {inf_url}. Please start it via start_inference.sh\n"
        logger.error(msg)
        print(msg, file=sys.stderr)
        sys.exit(1)

def _report_doctest_run(
    test_name,
    prompt,
    result,
    expected_outcome: str = "",
    checks=None,
    is_mocked: bool = False,
):
    """Helper function to document the agent's run and compare expected vs observed results."""
    from metacognition.trial_review import collect_runtime_facts, run_post_trial_comparison

    os.makedirs("doctest_reports", exist_ok=True)
    filename = f"metacognition/metacognition_trials/{test_name}_report.rst"

    prompts = prompt if isinstance(prompt, list) else [prompt]
    monologue = result.get("internal_monologue", [])
    cid = result.get("conversation_id")

    workspace_dir = None
    if cid:
        try:
            current_conv = Conversation.objects.get(id=cid)
            superseded = Conversation.objects.filter(
                user=current_conv.user,
                title=current_conv.title
            ).exclude(id=cid)
            if superseded.exists():
                superseded.delete()
            workspace_dir = current_conv.get_workspace_dir()
        except Exception as e:
            logger.error(f"Failed to resolve/clean conversation workspace: {e}")
            workspace_dir = os.path.join("workspaces", "conversations", str(cid))

    facts = collect_runtime_facts(result=result, workspace_dir=workspace_dir, checks=checks)

    with open(filename, "w", encoding="utf-8") as f:
        report_title = f"Doctest Report: {test_name}\n"
        f.write(f"{"=" * len(report_title)}\n")
        f.write(report_title)
        f.write(f"{"=" * len(report_title)}\n\n")
        f.write(f"Date: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
        f.write(f"Model Task Outcome: {facts['model_outcome']}\n\n")
        if is_mocked:
            f.write("Execution Mode: MOCKED (deterministic fixture verification)\n\n")
        
        f.write("Conversation Prompts\n--------------------\n\n::\n\n")
        for i, p in enumerate(prompts):
            f.write(f"    [Turn {i+1}]:\n")
            for line in p.splitlines():
                f.write(f"    {line}\n")
            f.write("\n")

        # 1. Print captured stdout from sandbox and actions
        stdout = result.get("stdout", "")
        if stdout:
            f.write("Standard Output (Prints & Logs)\n-------------------------------\n\n::\n\n")
            for line in stdout.splitlines():
                f.write(f"    {line}\n")
            f.write("\n")

        # 2. Reconstruct the execution trace cleanly from LangGraph's state
        f.write("Execution Trace\n---------------\n\n")

        def write_steps(f, steps, prefix_str="Step", indent=""):
            for i, step_entry in enumerate(steps):
                step_num = f"{prefix_str} {i+1}"
                f.write(f"{indent}**{step_num}: {step_entry.get('step_name', 'Unknown')}**\n\n")
                
                model_name = step_entry.get("model_name")
                if model_name:
                    f.write(f"{indent}*(Generated by: {model_name})*\n\n")

                if "system_prompt" in step_entry and step_entry["system_prompt"]:
                    f.write(f"{indent}*System*::\n\n")
                    for line in str(step_entry["system_prompt"]).splitlines():
                        f.write(f"{indent}  {line}\n")
                    f.write("\n")

                if "user_prompt" in step_entry and step_entry["user_prompt"] and str(step_entry["user_prompt"]).strip() != "[]":
                    f.write(f"{indent}*User*::\n\n")
                    for line in str(step_entry["user_prompt"]).splitlines():
                        f.write(f"{indent}  {line}\n")
                    f.write("\n")

                if "output" in step_entry and step_entry["output"]:
                    assistant_text = str(step_entry["output"])
                    tool_res_text = str(step_entry.get("tool_result") or "")
                    if tool_res_text and assistant_text.endswith(f"\n{tool_res_text}"):
                        assistant_text = assistant_text[: -(len(tool_res_text) + 1)].rstrip()
                    f.write(f"{indent}*Assistant*::\n\n")
                    for line in assistant_text.splitlines():
                        f.write(f"{indent}  {line}\n")
                    f.write("\n")

                if "tool_result" in step_entry and step_entry["tool_result"]:
                    f.write(f"{indent}*Tool Output*::\n\n")
                    for line in str(step_entry["tool_result"]).splitlines():
                        f.write(f"{indent}  {line}\n")
                    f.write("\n")

                if "state_tree" in step_entry and step_entry["state_tree"]:
                    try:
                        from llm_api.state_tree import format_focal_state_tree
                        st_rendered = format_focal_state_tree(step_entry["state_tree"])
                        if st_rendered:
                            f.write(f"{indent}*Working Memory Map*::\n\n")
                            for line in st_rendered.splitlines():
                                f.write(f"{indent}  {line}\n")
                            f.write("\n")
                    except Exception as e:
                        logger.warning(f"Failed to render state_tree in step report: {e}")

                if "sub_monologue" in step_entry and step_entry["sub_monologue"]:
                    f.write(f"{indent}  --- Sub-Blueprint Trace ---\n\n")
                    write_steps(f, step_entry["sub_monologue"], prefix_str=f"{step_num}.", indent=indent + "  ")
                    f.write(f"{indent}  ---------------------------\n\n")

        if monologue:
            write_steps(f, monologue)
        else:
            f.write("No granular steps recorded in result.\n\n")

        turn_responses = result.get("turn_responses")
        if turn_responses and isinstance(turn_responses, list):
            observed_for_review = "\n\n".join(
                f"[Turn {idx+1}]:\n{resp}" for idx, resp in enumerate(turn_responses)
            )
            f.write("Final Response\n--------------\n\n::\n\n")
            for line in observed_for_review.splitlines():
                f.write(f"    {line}\n")
            f.write("\n")
        else:
            observed_for_review = str(result.get("final_response", ""))
            f.write("Final Response\n--------------\n\n::\n\n")
            for line in observed_for_review.splitlines():
                f.write(f"    {line}\n")
            f.write("\n")

        # Render Final Conversation State Tree
        if cid:
            try:
                conv = Conversation.objects.filter(id=cid).first()
                if conv and conv.state_tree:
                    visible_tree = {
                        k: v for k, v in conv.state_tree.items() if not str(k).startswith("_")
                    }
                    f.write("Conversation State Tree\n-----------------------\n\n::\n\n")
                    for line in json.dumps(visible_tree, indent=2).splitlines():
                        f.write(f"    {line}\n")
                    f.write("\n\n")
            except Exception as e:
                logger.warning(f"Failed to write conversation state tree: {e}")

        f.write("Generated Workspace Files\n-------------------------\n\n")
        if workspace_dir and os.path.exists(workspace_dir):
            for root, dirs, files in os.walk(workspace_dir):
                if ".git" in root: continue
                for file in files:
                    file_path = os.path.join(root, file)
                    rel_path = os.path.relpath(file_path, workspace_dir)
                    file_heading = f"File: {rel_path}"
                    f.write(f"{file_heading}\n{'^' * len(file_heading)}\n\n::\n\n")
                    try:
                        with open(file_path, 'r', encoding='utf-8') as code_file:
                            for c_line in code_file.read().splitlines():
                                f.write(f"    {c_line}\n")
                    except Exception as e:
                        f.write(f"    [Error reading file: {e}]\n")
                    f.write("\n")

        # 3. Independent Expected-vs-Observed Review in a Separate Conversation
        comparison_text = run_post_trial_comparison(
            trial_name=test_name,
            prompts=[str(p) for p in prompts],
            expected_outcome=expected_outcome,
            observed_response=observed_for_review,
            facts=facts,
            is_mocked=is_mocked,
        )
        heading = "Expected vs. Observed Comparison (Independent Review)"
        f.write(f"{heading}\n{'-' * len(heading)}\n\n")
        for line in comparison_text.splitlines():
            f.write(f"{line}\n")
        f.write("\n")

    return None


@pytest.fixture(autouse=True)
def inject_helpers_into_doctests(doctest_namespace):
    """Injects utility functions directly into the doctest global namespace."""
    from functools import partial
    from metacognition.trial_review import start_trial_session

    doctest_namespace["report_doctest_run"] = _report_doctest_run
    doctest_namespace["start_trial_session"] = partial(
        start_trial_session,
        report_writer=_report_doctest_run,
    )
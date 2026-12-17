import os
import shutil
import json
from pathlib import Path
from django.test import TestCase, Client, override_settings, tag
from django.contrib.auth.models import User
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile

from llm_api.apps import service_registry
from llm_api.models import PromptResponseLog, Conversation
from background_resources.models import Document, ReadingStrategy

# Define test paths (Isolated from production)
TEST_BASE_DIR = Path(settings.BASE_DIR) / "test_data_llm_api"
TEST_VECTOR_STORE = TEST_BASE_DIR / "vector_store"
TEST_CHUNK_STORE = TEST_BASE_DIR / "chunk_store"
TEST_FILES_DIR = TEST_BASE_DIR / "files"

class LlmApiIntegrationTests(TestCase):
    """
    Full Integration Tests for the LLM API.
    Uses REAL services (AI, RAG, NLP) with no mocks.
    """

    @classmethod
    def setUpClass(cls):
        # 1. Override Settings to use test directories
        cls.settings_override = override_settings(
            VECTOR_STORE=TEST_VECTOR_STORE,
            CHUNK_STORE=TEST_CHUNK_STORE,
            FILES=TEST_FILES_DIR,
            MEDIA_ROOT=TEST_FILES_DIR,
        )
        cls.settings_override.enable()
        super().setUpClass()

        # 2. Create Test Directories
        os.makedirs(TEST_VECTOR_STORE, exist_ok=True)
        os.makedirs(TEST_CHUNK_STORE, exist_ok=True)
        os.makedirs(TEST_FILES_DIR, exist_ok=True)

        # 3. Initialize Real Services (defer heavy model load until setUp configures SystemConfiguration)
        print("\n>>> 🚀 INITIALIZING REAL SERVICES FOR API TEST <<<")
        cls.ai_service = service_registry['ai_service']
        cls.rag_service = service_registry['rag_service']
            
        # 4. Ingest Test Data for RAG
        # We create a document so the RAG service has something to find.
        content = "The capital of France is Paris. It is known for the Eiffel Tower and the Louvre Museum."
        file_path = TEST_FILES_DIR / "france.txt"
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(content)
            
        with open(file_path, 'rb') as f:
            django_file = SimpleUploadedFile(
                name="france.txt",
                content=f.read(),
                content_type='text/plain'
            )
        
        doc = Document.objects.create(
            title="France Info", 
            file=django_file,
            chunk_size=500,
            chunk_overlap=50
        )
        strategy = ReadingStrategy.objects.create(document=doc, strategy_description="Default")
        strategy.read_document(cls.rag_service)

    @classmethod
    def tearDownClass(cls):
        # Cleanup test data
        if os.path.exists(TEST_BASE_DIR):
            shutil.rmtree(TEST_BASE_DIR)
            # Sever SQLAlchemy connection pools
        if hasattr(cls, 'rag_service'):
            cls.rag_service.disconnect()

        # CRITICAL: Free PyTorch VRAM to prevent OOM across test suites
        if hasattr(cls, 'ai_service'):
            cls.ai_service.model = None
            cls.ai_service.tokenizer = None
            if hasattr(cls.ai_service, '_generator_cache'):
                cls.ai_service._generator_cache.clear()
            import gc
            import torch
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        super().tearDownClass()
        cls.settings_override.disable()

    def setUp(self):
        from llm_api.models import SystemConfiguration, LocalAIModel
        from django.core.management import call_command
        self.client = Client()
        self.user = User.objects.create_user(username='testuser', password='password123')
        self.client.login(username='testuser', password='password123')
        
        config = SystemConfiguration.get_solo()
        config.hosting_backend = 'pytorch'
        model, _ = LocalAIModel.objects.get_or_create(
            hf_model_id="google/gemma-4-E2B-it", 
            defaults={"name": "Gemma 4 E2B"}
        )
        config.active_local_model = model
        config.save()
        
        # Ensure blueprints are available for the /generate_response/ endpoint which uses Deep_Reader
        from metacognition.seed import seed_all
        seed_all()

    @tag('e2e')
    def test_generate_response_with_real_rag(self):
        """
        Test the /generate_response/ endpoint with the full stack.
        Verifies that RAG retrieves the ingested document and the LLM generates a response.
        """
        payload = {
            "system_prompt": "You are a helpful assistant. Use the provided context to answer the question.",
            "user_prompt": "Search the knowledge base for the internal company France document and state its capital.",
            "max_new_tokens": 50
        }

        response = self.client.post("/api/llm/generate_response/", data=payload, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        
        # 1. Verify Response Structure
        self.assertIn("cleaned_response", data)
        self.assertIn("conversation_id", data)
        
        ai_response = data["cleaned_response"]
        print(f"\n🤖 Real AI Response: {ai_response}")
        self.assertTrue(len(ai_response) > 0)

        # 2. Verify RAG Usage via Logs
        # PromptResponseLog defaults to ['-created_at'], so filter by the endpoint's conversation TURN log.
        log = (
            PromptResponseLog.objects.filter(
                conversation_id=data["conversation_id"],
                log_kind=PromptResponseLog.LogKind.TURN,
            )
            .order_by("-created_at")
            .first()
        )
        self.assertIsNotNone(log)
        self.assertEqual(log.user, self.user)
        
        # The log should contain the text from our ingested file
        print(f"📄 RAG Context Used: {log.rag_selections}...")
        rag_str = str(log.rag_selections)
        self.assertIn("France", rag_str)
        self.assertIn("Paris", rag_str)


class ConversationBranchAndReplayTests(TestCase):
    """
    Task 8 Tests:
    - Eliminates system prompt multiplication in Conversation.as_messages()
    - Traces true DAG branch paths via leaf_log_id
    - Universal state_tree_snapshot capturing on PromptResponseLog
    """

    def setUp(self):
        from llm_api.models import Conversation
        self.user = User.objects.create_user(username='branch_user', password='password123')
        self.conv = Conversation.objects.create(user=self.user, title="Branching Experiment")

    def test_as_messages_no_system_prompt_multiplication(self):
        """Verifies that multiple step turns never stack intermediate system prompts."""
        log_0 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            system_prompt="Root System Persona: You are an experiment designer.",
            user_prompt="Let's start experiment 1.",
            generated_response="Starting experiment 1."
        )
        log_1 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=log_0,
            system_prompt="Step 1 Internal Prompt: Analyze chunk outliers.",
            user_prompt="Here is chunk data.",
            generated_response="Outlier detected in chunk 4."
        )
        log_2 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=log_1,
            system_prompt="Step 2 Internal Prompt: Synthesize final conclusion.",
            user_prompt="Synthesize results.",
            generated_response="Experiment complete."
        )

        messages = self.conv.as_messages(leaf_log_id=log_2.id)

        # 1. Exactly ONE system prompt at index 0
        system_msgs = [m for m in messages if m.get("role") == "system"]
        self.assertEqual(len(system_msgs), 1, "Must have exactly 1 system message at index 0")
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[0]["content"], "Root System Persona: You are an experiment designer.")

        # 2. Intermediate step system prompts must NOT appear in the chat history
        for m in messages[1:]:
            self.assertNotEqual(m.get("role"), "system")
            self.assertNotIn("Step 1 Internal Prompt", m.get("content", ""))
            self.assertNotIn("Step 2 Internal Prompt", m.get("content", ""))

        # 3. Turns are in correct chronological sequence
        self.assertEqual(messages[1]["role"], "user")
        self.assertEqual(messages[1]["content"], "Let's start experiment 1.")
        self.assertEqual(messages[2]["role"], "assistant")
        self.assertEqual(messages[3]["role"], "user")
        self.assertEqual(messages[4]["role"], "assistant")
        self.assertEqual(messages[5]["role"], "user")
        self.assertEqual(messages[6]["role"], "assistant")
        self.assertEqual(len(messages), 7)

    def test_as_messages_dag_branching_path(self):
        """Verifies that as_messages(leaf_log_id) traces only the selected branch path back to root."""
        # Root turn
        log_root = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            system_prompt="Root System",
            user_prompt="Root Prompt",
            generated_response="Root Response"
        )

        # Branch A: Root -> A1 -> A2
        log_A1 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=log_root,
            system_prompt="Branch A1 Prompt",
            user_prompt="Branch A1 User",
            generated_response="Branch A1 Assistant"
        )
        log_A2 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=log_A1,
            system_prompt="Branch A2 Prompt",
            user_prompt="Branch A2 User",
            generated_response="Branch A2 Assistant"
        )

        # Branch B: Root -> B1 -> B2
        log_B1 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=log_root,
            system_prompt="Branch B1 Prompt",
            user_prompt="Branch B1 User",
            generated_response="Branch B1 Assistant"
        )
        log_B2 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=log_B1,
            system_prompt="Branch B2 Prompt",
            user_prompt="Branch B2 User",
            generated_response="Branch B2 Assistant"
        )

        # Trace Branch A
        msgs_A = self.conv.as_messages(leaf_log_id=log_A2.id)
        user_contents_A = [m["content"] for m in msgs_A if m.get("role") == "user"]
        self.assertEqual(user_contents_A, ["Root Prompt", "Branch A1 User", "Branch A2 User"])
        self.assertNotIn("Branch B1 User", user_contents_A)
        self.assertNotIn("Branch B2 User", user_contents_A)

        # Trace Branch B
        msgs_B = self.conv.as_messages(leaf_log_id=log_B2.id)
        user_contents_B = [m["content"] for m in msgs_B if m.get("role") == "user"]
        self.assertEqual(user_contents_B, ["Root Prompt", "Branch B1 User", "Branch B2 User"])
        self.assertNotIn("Branch A1 User", user_contents_B)
        self.assertNotIn("Branch A2 User", user_contents_B)

    def test_prompt_response_log_state_tree_snapshot(self):
        """Verifies that logging automatically captures an immutable copy of Conversation.state_tree."""
        from llm_api.ai_service import AIService

        initial_tree = {
            "macro_objective": "Test Snapshotting",
            "active_task": "task_1",
            "tasks": {
                "task_1": {"title": "Parse equations", "status": "IN_PROGRESS"}
            }
        }
        self.conv.state_tree = initial_tree
        self.conv.save()

        # Simulate generation logging
        from llm_api.ai_service import AIService
        service = AIService()
        log_kwargs = {
            "user_id": self.user.id,
            "conversation_id": str(self.conv.id),
            "log_ids": []
        }
        service._log_generation(
            messages=[
                {"role": "system", "content": "Step prompt"},
                {"role": "user", "content": "User input"}
            ],
            generated_texts=["Assistant output"],
            log_kwargs=log_kwargs
        )

        self.assertTrue(len(log_kwargs["log_ids"]) > 0)
        log = PromptResponseLog.objects.get(id=log_kwargs["log_ids"][0])
        self.assertEqual(log.state_tree_snapshot, initial_tree)

        # Mutate Conversation.state_tree afterwards; snapshot must remain immutable
        self.conv.state_tree["active_task"] = "task_2"
        self.conv.save()

        log.refresh_from_db()
        self.assertEqual(log.state_tree_snapshot["active_task"], "task_1", "Snapshot must be immutable")

    def test_tokenizer_chat_template_fallback(self):
        """Verifies that format_chat_prompt and count_conversation_tokens gracefully handle tokenizers without a chat_template."""
        from unittest.mock import MagicMock
        from llm_api.ai_service import AIService, DEFAULT_CHAT_TEMPLATE

        service = AIService()
        mock_tokenizer = MagicMock()
        mock_tokenizer.chat_template = None

        def mock_apply(msgs, tokenize=False, add_generation_prompt=True):
            if mock_tokenizer.chat_template is None:
                raise ValueError("tokenizer.chat_template is not set and no template argument was passed")
            return "Formatted with fallback template"

        mock_tokenizer.apply_chat_template.side_effect = mock_apply
        service.tokenizer = mock_tokenizer

        messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Hello!"}
        ]

        # 1. Test format_chat_prompt injects DEFAULT_CHAT_TEMPLATE and formats successfully
        prompt = service.format_chat_prompt(messages)
        self.assertEqual(prompt, "Formatted with fallback template")
        self.assertEqual(mock_tokenizer.chat_template, DEFAULT_CHAT_TEMPLATE)

        # 2. Test plain-text fallback when apply_chat_template raises an unhandled error
        mock_tokenizer.apply_chat_template.side_effect = RuntimeError("Broken template engine")
        fallback_prompt = service.format_chat_prompt(messages, add_generation_prompt=True)
        self.assertIn("System: You are a helpful assistant.", fallback_prompt)
        self.assertIn("User: Hello!", fallback_prompt)
        self.assertIn("Assistant:", fallback_prompt)

        # 3. Test count_conversation_tokens fallback
        mock_tokenizer.encode.return_value = [1, 2, 3]
        token_count = service.count_conversation_tokens(messages)
        self.assertEqual(token_count, 6)


class HardwareAdvisorTests(TestCase):
    """Tests for hardware inspection, CPU fallback, and backend recommendations."""

    def test_live_hardware_profile(self):
        from llm_api.hardware import get_hardware_profile, get_backend_recommendations
        profile = get_hardware_profile()
        self.assertIsNotNone(profile)
        self.assertTrue(profile.host_cpu.physical_cores >= 1)
        self.assertTrue(profile.host_cpu.total_ram_mb > 0)
        
        rec = get_backend_recommendations(profile)
        self.assertIn(rec.vllm_dtype, ["float16", "auto", "float32"])
        self.assertTrue(0.1 <= rec.vllm_gpu_memory_utilization <= 1.0)
        self.assertTrue(rec.vllm_max_model_len >= 1024)

    def test_mock_turing_6gb_gpu(self):
        from llm_api.hardware import GPUDeviceInfo, HostCPUInfo, HardwareProfile, get_backend_recommendations
        gpu = GPUDeviceInfo(
            index=0,
            name="GeForce GTX 1660 Ti",
            total_vram_mb=6144.0,
            free_vram_mb=5000.0,
            used_vram_mb=1144.0,
            compute_capability=(7, 5),
            supports_bf16=False,
            supports_fp16=True,
            supports_flash_attention=False
        )
        cpu = HostCPUInfo(physical_cores=6, total_threads=12, total_ram_mb=16384.0, available_ram_mb=8192.0)
        profile = HardwareProfile(cuda_available=True, devices=[gpu], primary_device=gpu, host_cpu=cpu)
        
        rec = get_backend_recommendations(profile, model_param_size_b=3.0, requested_context=4096)
        self.assertEqual(rec.vllm_dtype, "float16")
        self.assertTrue(0.70 <= rec.vllm_gpu_memory_utilization <= 0.76)
        self.assertEqual(rec.recommended_quantization, "nf4")
        self.assertEqual(rec.vllm_max_model_len, 4096)

    def test_mock_ampere_24gb_gpu(self):
        from llm_api.hardware import GPUDeviceInfo, HostCPUInfo, HardwareProfile, get_backend_recommendations
        gpu = GPUDeviceInfo(
            index=0,
            name="RTX 4090",
            total_vram_mb=24576.0,
            free_vram_mb=23000.0,
            used_vram_mb=1576.0,
            compute_capability=(8, 9),
            supports_bf16=True,
            supports_fp16=True,
            supports_flash_attention=True
        )
        cpu = HostCPUInfo(physical_cores=16, total_threads=32, total_ram_mb=65536.0, available_ram_mb=48000.0)
        profile = HardwareProfile(cuda_available=True, devices=[gpu], primary_device=gpu, host_cpu=cpu)
        
        rec = get_backend_recommendations(profile, model_param_size_b=7.0, requested_context=8192)
        self.assertEqual(rec.vllm_dtype, "auto")
        self.assertEqual(rec.recommended_quantization, "none")
        self.assertEqual(rec.vllm_max_model_len, 8192)
        self.assertEqual(rec.vllm_gpu_memory_utilization, 0.90)

    def test_mock_cpu_only_fallback(self):
        from llm_api.hardware import HostCPUInfo, HardwareProfile, get_backend_recommendations
        cpu = HostCPUInfo(physical_cores=8, total_threads=16, total_ram_mb=32768.0, available_ram_mb=24000.0)
        profile = HardwareProfile(cuda_available=False, devices=[], primary_device=None, host_cpu=cpu)
        
        rec = get_backend_recommendations(profile)
        self.assertEqual(rec.vllm_dtype, "float32")
        self.assertEqual(rec.vllm_gpu_memory_utilization, 0.50)
        self.assertTrue(any("No CUDA GPU detected" in note for note in rec.advisory_notes))


class ModelQuantizationTests(TestCase):
    """Tests for expanded quantization modes, validation, and admin schema cleanliness."""

    def test_legacy_load_in_4bit_field_is_removed_from_model_and_admin(self):
        from llm_api.admin import LocalAIModelAdmin
        from llm_api.models import LocalAIModel

        model_field_names = {f.name for f in LocalAIModel._meta.get_fields()}
        self.assertNotIn("load_in_4bit", model_field_names)

        admin_fields = [
            f
            for _, opts in LocalAIModelAdmin.fieldsets
            for f in opts.get("fields", ())
        ]
        self.assertNotIn("load_in_4bit", admin_fields)
        self.assertIn("quantization_mode", admin_fields)
        self.assertIn("compute_dtype", admin_fields)

    def test_various_quantization_modes(self):
        from llm_api.models import LocalAIModel
        
        for mode in [
            LocalAIModel.QuantizationMode.NF4,
            LocalAIModel.QuantizationMode.INT8,
            LocalAIModel.QuantizationMode.FP4,
            LocalAIModel.QuantizationMode.AWQ,
            LocalAIModel.QuantizationMode.GPTQ,
            LocalAIModel.QuantizationMode.NONE
        ]:
            m = LocalAIModel.objects.create(
                name=f"Model {mode}",
                hf_model_id=f"test/model-{mode}",
                quantization_mode=mode,
                compute_dtype="float16",
                vllm_gpu_memory_utilization=0.72,
                vllm_max_model_len=2048,
            )
            self.assertEqual(m.quantization_mode, mode)
            self.assertEqual(m.vllm_gpu_memory_utilization, 0.72)
            self.assertEqual(m.vllm_max_model_len, 2048)


class BackendLifecycleTests(TestCase):
    """Tests for pre_save tracking, post_save container management, and vLLM client argument generation."""

    def test_system_config_tracks_old_vllm_model(self):
        from llm_api.models import SystemConfiguration, LocalAIModel
        m1 = LocalAIModel.objects.create(name="M1", hf_model_id="org/m1")
        m2 = LocalAIModel.objects.create(name="M2", hf_model_id="org/m2")
        
        cfg = SystemConfiguration.get_solo()
        cfg.active_vllm_model = m1
        cfg.hosting_backend = 'vllm'
        cfg.save()
        
        cfg.active_vllm_model = m2
        from llm_api.models import track_backend_model_changes
        track_backend_model_changes(SystemConfiguration, cfg)
        self.assertEqual(cfg._old_vllm_model, m1)

    def test_vllm_client_start_container_invokes_compose(self):
        from unittest.mock import patch
        from llm_api.models import LocalAIModel
        from llm_api import vllm_client
        
        model = LocalAIModel.objects.create(
            name="Gemma 4 E2B",
            hf_model_id="google/gemma-4-E2B-it",
            quantization_mode=LocalAIModel.QuantizationMode.NF4,
            vllm_gpu_memory_utilization=0.68,
            vllm_max_model_len=2048,
            compute_dtype="float16"
        )
        
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            vllm_client.start_container(model)
            
            self.assertTrue(mock_run.called)
            cmd = mock_run.call_args[0][0]
            env = mock_run.call_args[1].get("env", {})
            self.assertIn("docker", cmd)
            self.assertIn("vllm", cmd)
            self.assertEqual(env.get("VLLM_MODEL"), "google/gemma-4-E2B-it")
            self.assertEqual(env.get("VLLM_GPU_MEMORY_UTILIZATION"), "0.68")
            self.assertEqual(env.get("VLLM_MAX_MODEL_LEN"), "2048")
            self.assertEqual(env.get("VLLM_DTYPE"), "float16")


class ApiHardwareEndpointTests(TestCase):
    """Tests for the /api/llm/hardware/ and /api/llm/internal/unload-vram/ endpoints."""

    def setUp(self):
        self.client = Client()

    def test_hardware_endpoint(self):
        resp = self.client.get("/api/llm/hardware/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("summary", data)
        self.assertIn("host_cpu", data)
        self.assertIn("recommendations", data)
        rec = data["recommendations"]
        self.assertIn("vllm_gpu_memory_utilization", rec)
        self.assertIn("vllm_dtype", rec)

    def test_unload_vram_endpoint(self):
        from unittest.mock import patch
        with patch("llm_api.api.service_registry") as mock_registry:
            mock_service = mock_registry.ai_service
            resp = self.client.post("/api/llm/internal/unload-vram/")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["status"], "ok")
            self.assertTrue(mock_service.unload_models.called)

    def test_reload_model_endpoint(self):
        from unittest.mock import patch
        with patch("llm_api.api.service_registry") as mock_registry:
            mock_service = mock_registry.ai_service
            resp = self.client.post("/api/llm/internal/reload-model/")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["status"], "ok")
            self.assertTrue(mock_service.unload_models.called)


class SystemConfigurationAdminTests(TestCase):
    """Tests for the Django Admin interface of SystemConfiguration and LoRAAdapter."""

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            username="admin_test", email="admin@example.com", password="password123"
        )
        self.client.login(username="admin_test", password="password123")

    def test_system_configuration_change_page_renders_without_type_error(self):
        from llm_api.models import SystemConfiguration
        config = SystemConfiguration.get_solo()
        resp = self.client.get(f"/admin/llm_api/systemconfiguration/{config.id}/change/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Host Hardware &amp; VRAM Diagnostics")

    def test_lora_adapter_changelist_renders(self):
        resp = self.client.get("/admin/llm_api/loraadapter/")
        self.assertEqual(resp.status_code, 200)


class ApiGenerateResponseAsyncTests(TestCase):
    """Ticket 2.1: Unit tests for async_mode in /api/llm/generate_response/."""

    def setUp(self):
        self.user = User.objects.create_user(username="api_user", password="password123")
        self.client = Client()
        self.client.login(username="api_user", password="password123")

    def test_generate_response_async_mode_returns_task_id(self):
        from unittest.mock import patch, MagicMock

        with patch("llm_api.api.task_generate_response") as mock_task, \
             patch("llm_api.api.service_registry.ai_service.count_conversation_tokens", return_value=12):
            mock_task.enqueue.return_value = MagicMock(id="mock-gen-task-123")

            payload = {
                "user_prompt": "Suggest experimental factors for testing water quality.",
                "async_mode": True,
                "max_new_tokens": 800
            }
            resp = self.client.post(
                "/api/llm/generate_response/",
                data=json.dumps(payload),
                content_type="application/json"
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data.get("status"), "enqueued")
            self.assertEqual(data.get("task_id"), "mock-gen-task-123")
            self.assertIsNotNone(data.get("run_id"))
            self.assertIsNotNone(data.get("conversation_id"))
            self.assertIn("/demo/stream_generation/?run_id=", data.get("stream_url"))

            # Verify PromptResponseLog was created
            log_id = data.get("log_id")
            log = PromptResponseLog.objects.get(id=log_id)
            self.assertEqual(log.user_prompt, payload["user_prompt"])
            self.assertEqual(log.user_id, self.user.id)
            self.assertEqual(mock_task.enqueue.call_count, 1)


class StateTreeWorkingMemoryTests(TestCase):
    """
    Tests for Ticket 2.2: Agent Working Memory, Dynamic Focal Projections, and State Tree Compaction.
    """

    def setUp(self):
        self.user = User.objects.create_user(username="st_user", password="password123")
        self.conv = Conversation.objects.create(
            user=self.user,
            title="State Tree Working Memory Test",
            state_tree={
                "macro_objective": "Validate Wildfire Robotics Simulation",
                "active_task": "task_path_planning",
                "established_facts": ["PostgreSQL 18 on port 5433", "No Redis"],
                "tasks": {
                    "task_physics": {
                        "title": "Simulation Physics",
                        "status": "COMPLETED",
                        "subtasks": ["Rigid body", "Fluid dynamics"]
                    },
                    "task_path_planning": {
                        "title": "Path Planning",
                        "status": "IN_PROGRESS",
                        "retry_note": "Use standard library math",
                        "subtasks": ["Grid decomposition", "A* search"]
                    },
                    "task_reporting": {
                        "title": "Reporting & Metrics",
                        "status": "PENDING"
                    }
                },
                "working_hypotheses": ["Focal trees reduce prompt distraction for small models"],
                "open_questions": ["What is the maximum allowed replanning cycle?"]
            }
        )

    def test_format_focal_state_tree_projection(self):
        """Verifies active branch is expanded with '>> [ACTIVE]' while inactive branches are collapsed stubs."""
        from llm_api.state_tree import format_focal_state_tree

        rendered = format_focal_state_tree(self.conv.state_tree)
        self.assertIn("### Conversation State Tree (Working Memory Map):", rendered)
        self.assertIn("- **Objective:** Validate Wildfire Robotics Simulation", rendered)
        self.assertIn("- **Invariants & Established Facts:**", rendered)
        self.assertIn("PostgreSQL 18 on port 5433", rendered)
        self.assertIn("No Redis", rendered)

        # Active branch expanded
        self.assertIn(">> [ACTIVE] Path Planning", rendered)
        self.assertIn("Retry Note: Use standard library math", rendered)
        self.assertIn("Grid decomposition", rendered)

        # Completed branch collapsed stub
        self.assertIn("[COMPLETED] Simulation Physics (subtasks omitted)", rendered)
        self.assertNotIn("Rigid body", rendered)  # Details omitted

        # Pending branch stub
        self.assertIn("[PENDING] Reporting & Metrics", rendered)

    def test_fast_compact_state_tree_settled_milestones_and_sanitization(self):
        """Verifies fast inline compaction rolls completed tasks, preserves facts, and clamps strings."""
        from llm_api.state_tree import fast_compact_state_tree

        bloated_tree = {
            "macro_objective": "A" * 500,  # Oversized string
            "established_facts": ["Keep this fact safe", "Keep this invariant safe"],
            "tasks": {
                f"task_{i}": {"title": f"Subtask {i}", "status": "COMPLETED"}
                for i in range(10)
            },
            "working_hypotheses": [f"Hypothesis {i}" for i in range(8)],
            "open_questions": [f"Question {i}" for i in range(8)]
        }

        compacted = fast_compact_state_tree(bloated_tree, max_active_tasks=4, max_str_len=100)

        # 1. String clamped
        self.assertTrue(compacted["macro_objective"].endswith("... [truncated]"))
        self.assertLessEqual(len(compacted["macro_objective"]), 125)

        # 2. Invariants strictly preserved
        self.assertEqual(compacted["established_facts"], ["Keep this fact safe", "Keep this invariant safe"])

        # 3. Settled milestones created for older completed tasks
        self.assertIn("settled_milestones", compacted)
        self.assertGreater(len(compacted["settled_milestones"]), 0)
        self.assertLessEqual(len(compacted["tasks"]), 4)

        # 4. Lists capped to recent items
        self.assertEqual(len(compacted["working_hypotheses"]), 5)
        self.assertEqual(len(compacted["open_questions"]), 5)

    def test_intelligent_compact_state_tree_ancient_discussions(self):
        """Verifies intelligent compaction converts settled milestones into ancient_discussions breadcrumbs."""
        from llm_api.state_tree import intelligent_compact_state_tree

        tree = {
            "settled_milestones": {
                "m1": {"title": "Legacy Redis Cleanup", "status": "COMPLETED"},
                "m2": {"title": "Docker Sandbox Port Isolation", "status": "COMPLETED"}
            },
            "tasks": {
                "active_task": {"title": "Postgres SSE Streaming", "status": "IN_PROGRESS"}
            }
        }

        compacted = intelligent_compact_state_tree(tree)
        self.assertIn("ancient_discussions", compacted)
        breadcrumbs = compacted["ancient_discussions"]
        self.assertEqual(len(breadcrumbs), 1)
        self.assertIn("Legacy Redis Cleanup", breadcrumbs[0]["topic"])
        self.assertIn("start me off again", breadcrumbs[0]["prompt_anchor"])
        # Milestones emptied
        self.assertEqual(compacted["settled_milestones"], {})

    def test_as_messages_with_focal_state_tree_anchor(self):
        """Verifies as_messages embeds the focal state tree in the condensation note when turns are omitted."""
        log_0 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            system_prompt="You are Reason.",
            user_prompt="Step 0",
            generated_response="Response 0",
            state_tree_snapshot=self.conv.state_tree
        )
        log_1 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=log_0,
            system_prompt="You are Reason.",
            user_prompt="Step 1",
            generated_response="Response 1",
            state_tree_snapshot=self.conv.state_tree
        )
        log_2 = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=log_1,
            system_prompt="You are Reason.",
            user_prompt="Step 2",
            generated_response="Response 2",
            state_tree_snapshot=self.conv.state_tree
        )

        # Request window of 1 turn -> 2 turns omitted
        messages = self.conv.as_messages(leaf_log_id=log_2.id, max_logs=1, include_state_tree=True)

        # Must have: System prompt, condensation note assistant, user prompt, assistant response
        self.assertEqual(len(messages), 4)
        self.assertEqual(messages[0]["role"], "system")
        condensation_msg = messages[1]
        self.assertEqual(condensation_msg["role"], "assistant")
        self.assertIn("2 earlier conversation turns were omitted", condensation_msg["content"])
        self.assertIn("The active working memory map is preserved below:", condensation_msg["content"])
        self.assertIn(">> [ACTIVE] Path Planning", condensation_msg["content"])

    def test_as_messages_dag_branch_isolation_snapshot(self):
        """Verifies branching conversations read the branch's specific leaf snapshot, preventing cross-branch bleed."""
        tree_A = {"macro_objective": "Branch A Objective", "active_task": "task_A", "tasks": {"task_A": {"title": "Task A", "status": "IN_PROGRESS"}}}
        tree_B = {"macro_objective": "Branch B Objective", "active_task": "task_B", "tasks": {"task_B": {"title": "Task B", "status": "IN_PROGRESS"}}}

        root_log = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            system_prompt="Root prompt",
            user_prompt="Root user",
            generated_response="Root response"
        )
        log_A = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=root_log,
            system_prompt="Branch A",
            user_prompt="User A",
            generated_response="Response A",
            state_tree_snapshot=tree_A
        )
        log_B = PromptResponseLog.objects.create(
            conversation=self.conv,
            user=self.user,
            parent_log=root_log,
            system_prompt="Branch B",
            user_prompt="User B",
            generated_response="Response B",
            state_tree_snapshot=tree_B
        )

        msgs_A = self.conv.as_messages(leaf_log_id=log_A.id, max_logs=1)
        self.assertIn("Branch A Objective", msgs_A[1]["content"])
        self.assertNotIn("Branch B Objective", msgs_A[1]["content"])

        msgs_B = self.conv.as_messages(leaf_log_id=log_B.id, max_logs=1)
        self.assertIn("Branch B Objective", msgs_B[1]["content"])
        self.assertNotIn("Branch A Objective", msgs_B[1]["content"])


class ConversationWorkspaceTests(TestCase):
    """
    Tests workspace resolution hierarchy, namespaces, and cleanup protection.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='regular_user', password='password123')
        self.test_user = User.objects.create_user(username='test_user', password='password123')
        self.rag_test_user = User.objects.create_user(username='rag_test_user', password='password123')

    def test_default_conversation_workspace_path(self):
        conv = Conversation.objects.create(user=self.user, title="My Chat")
        expected = os.path.join(settings.BASE_DIR, 'workspaces', 'conversations', str(conv.id))
        self.assertEqual(conv.get_workspace_dir(), expected)

    def test_test_users_resolve_to_doctests_namespace(self):
        conv1 = Conversation.objects.create(user=self.test_user, title="Doctest Trial")
        conv2 = Conversation.objects.create(user=self.rag_test_user, title="RAG Trial")
        expected = os.path.join(settings.BASE_DIR, 'workspaces', 'doctests', 'metacognition')
        self.assertEqual(conv1.get_workspace_dir(), expected)
        self.assertEqual(conv2.get_workspace_dir(), expected)

    def test_trial_title_resolves_to_doctests_namespace(self):
        conv = Conversation.objects.create(user=self.user, title="Trial: ResearchEvaluation")
        expected = os.path.join(settings.BASE_DIR, 'workspaces', 'doctests', 'metacognition')
        self.assertEqual(conv.get_workspace_dir(), expected)

    def test_in_memory_override(self):
        conv = Conversation.objects.create(user=self.user, title="Override Test")
        custom_path = "/tmp/custom_workspace"
        conv._workspace_dir_override = custom_path
        self.assertEqual(conv.get_workspace_dir(), custom_path)

    def test_state_tree_metadata_override(self):
        conv = Conversation.objects.create(
            user=self.user,
            title="State Tree Override",
            state_tree={"_workspace_dir": "tests/custom_test_ws"}
        )
        expected = os.path.join(settings.BASE_DIR, 'workspaces', 'tests', 'custom_test_ws')
        self.assertEqual(conv.get_workspace_dir(), expected)

    def test_delete_conversation_workspace_cleans_conversation_dir(self):
        conv = Conversation.objects.create(user=self.user, title="To Delete")
        ws_dir = conv.get_workspace_dir()
        os.makedirs(ws_dir, exist_ok=True)
        test_file = os.path.join(ws_dir, "test.txt")
        with open(test_file, "w") as f:
            f.write("hello")

        self.assertTrue(os.path.exists(ws_dir))
        conv.delete()
        self.assertFalse(os.path.exists(ws_dir))

    def test_delete_conversation_workspace_protects_shared_namespace(self):
        conv = Conversation.objects.create(user=self.test_user, title="Trial: Protected")
        ws_dir = conv.get_workspace_dir()
        os.makedirs(ws_dir, exist_ok=True)
        canary = os.path.join(ws_dir, "canary.txt")
        with open(canary, "w") as f:
            f.write("do not delete")

        self.assertTrue(os.path.exists(canary))
        conv.delete()
        # The shared doctests folder and its contents must NOT be deleted
        self.assertTrue(os.path.exists(ws_dir))
        self.assertTrue(os.path.exists(canary))
        # Cleanup canary
        if os.path.exists(canary):
            os.remove(canary)


class ModalityDetectorTests(TestCase):
    """
    Verifies zero-VRAM model introspection and modality detection
    for HuggingFace, Ollama, and external endpoints.
    """
    def test_introspect_hf_modality(self):
        from llm_api.modality_detector import introspect_hf_modality
        # Text-only model
        self.assertFalse(introspect_hf_modality("Qwen/Qwen3-0.6B"))
        # Multimodal models (introspects config.json without loading weights)
        self.assertTrue(introspect_hf_modality("google/gemma-4-E2B-it"))
        self.assertTrue(introspect_hf_modality("Qwen/Qwen2-VL-2B-Instruct"))
        self.assertTrue(introspect_hf_modality("google/paligemma-3b-pt-224"))
        # Invalid / empty
        self.assertFalse(introspect_hf_modality(""))
        self.assertFalse(introspect_hf_modality("nonexistent/model_that_does_not_exist_12345"))

    def test_introspect_external_modality(self):
        from llm_api.modality_detector import introspect_external_modality
        self.assertTrue(introspect_external_modality("gpt-4o"))
        self.assertTrue(introspect_external_modality("gpt-4o-mini"))
        self.assertTrue(introspect_external_modality("claude-3-5-sonnet"))
        self.assertTrue(introspect_external_modality("gemini-1.5-pro"))
        self.assertFalse(introspect_external_modality("gpt-3.5-turbo"))
        self.assertFalse(introspect_external_modality("text-davinci-003"))
        self.assertFalse(introspect_external_modality(""))

    def test_introspect_ollama_modality_heuristics(self):
        from unittest.mock import MagicMock, patch
        from llm_api.modality_detector import introspect_ollama_modality
        self.assertTrue(introspect_ollama_modality("moondream:1.8b"))
        self.assertTrue(introspect_ollama_modality("qwen2-vl:2b"))
        self.assertTrue(introspect_ollama_modality("llava:7b"))
        self.assertTrue(introspect_ollama_modality("google/gemma-4-E2B-it"))
        self.assertFalse(introspect_ollama_modality("llama3.2:3b"))
        self.assertFalse(introspect_ollama_modality(""))

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"capabilities": ["completion", "vision"]}
        with patch("requests.post", return_value=mock_resp):
            self.assertTrue(introspect_ollama_modality("custom-multimodal:latest"))

    def test_local_ai_model_auto_detects_modality_on_save(self):
        from llm_api.models import LocalAIModel
        # Text model
        text_model = LocalAIModel.objects.create(
            name="Qwen 3 0.6B",
            hf_model_id="Qwen/Qwen3-0.6B"
        )
        self.assertFalse(text_model.is_multimodal)
        self.assertNotIn("[Vision]", str(text_model))

        # Vision model (Qwen2-VL)
        vision_model = LocalAIModel.objects.create(
            name="Qwen2-VL",
            hf_model_id="Qwen/Qwen2-VL-2B-Instruct"
        )
        self.assertTrue(vision_model.is_multimodal)
        self.assertIn("[Vision]", str(vision_model))

        # Vision model (Gemma 4 E2B natively multimodal)
        gemma4_model = LocalAIModel.objects.create(
            name="Gemma 4 E2B",
            hf_model_id="google/gemma-4-E2B-it"
        )
        self.assertTrue(gemma4_model.is_multimodal)
        self.assertIn("[Vision]", str(gemma4_model))

    def test_external_ai_model_auto_detects_modality_on_save(self):
        from llm_api.models import ExternalAIModel
        m1 = ExternalAIModel.objects.create(name="OpenAI Vision", api_model_name="gpt-4o")
        self.assertTrue(m1.is_multimodal)
        self.assertIn("[Vision]", str(m1))

        m2 = ExternalAIModel.objects.create(name="OpenAI Legacy", api_model_name="gpt-3.5-turbo")
        self.assertFalse(m2.is_multimodal)
        self.assertNotIn("[Vision]", str(m2))

    def test_get_active_modality_status(self):
        from llm_api.models import SystemConfiguration, LocalAIModel
        from llm_api.modality_detector import get_active_modality_status

        model = LocalAIModel.objects.create(name="Qwen 3 0.6B", hf_model_id="Qwen/Qwen3-0.6B")
        config = SystemConfiguration.get_solo()
        config.hosting_backend = "pytorch"
        config.active_local_model = model
        config.save()

        status = get_active_modality_status()
        self.assertFalse(status["is_multimodal"])
        self.assertEqual(status["modality"], "text_only")
        self.assertEqual(status["backend"], "pytorch")


class LlamaCppInferenceTests(TestCase):
    """
    Tests for WS21: llama.cpp CPU-first inference support, GGUF models,
    client health probes, and hardware telemetry.
    """

    def setUp(self):
        from unittest.mock import patch
        from llm_api.models import LocalAIModel, SystemConfiguration
        self.LocalAIModel = LocalAIModel
        self.SystemConfiguration = SystemConfiguration
        self.user = User.objects.create_user(username="cpu_tester", password="password123")
        with patch("llm_api.modality_detector.introspect_hf_modality", return_value=False):
            self.gguf_model = LocalAIModel.objects.create(
                name="Gemma 4 E4B GGUF",
                hf_model_id="mock/cpu-gguf-model",
                quantization_mode=LocalAIModel.QuantizationMode.GGUF_Q4_K_M,
                gguf_file_path="/srv/reason/models/gemma-4-E4B-it-Q4_K_M.gguf",
                context_window=8192
            )

    def test_system_configuration_llamacpp_backend_and_active_model(self):
        config = self.SystemConfiguration.get_solo()
        self.assertIn("llamacpp", dict(self.SystemConfiguration.HostingBackend.choices))

        config.hosting_backend = self.SystemConfiguration.HostingBackend.LLAMACPP
        config.active_llamacpp_model = self.gguf_model
        config.save()

        refreshed = self.SystemConfiguration.get_solo()
        self.assertEqual(refreshed.hosting_backend, "llamacpp")
        self.assertEqual(refreshed.active_llamacpp_model, self.gguf_model)

    def test_local_ai_model_gguf_quantization_and_path(self):
        self.assertEqual(self.gguf_model.quantization_mode, "gguf_q4_k_m")
        self.assertEqual(self.gguf_model.gguf_file_path, "/srv/reason/models/gemma-4-E4B-it-Q4_K_M.gguf")
        self.assertIn("GGUF 4-bit", str(self.gguf_model))

    def test_llamacpp_client_availability(self):
        from unittest.mock import patch, MagicMock
        from llm_api.llamacpp_client import is_llamacpp_available, get_available_llamacpp_models, get_llamacpp_server_props

        # 1. Healthy server
        mock_resp_health = MagicMock()
        mock_resp_health.status_code = 200

        mock_resp_models = MagicMock()
        mock_resp_models.status_code = 200
        mock_resp_models.json.return_value = {
            "data": [{"id": "gemma-4-E4B-it-Q4_K_M.gguf"}, {"id": "llama-3-8b.gguf"}]
        }

        mock_resp_props = MagicMock()
        mock_resp_props.status_code = 200
        mock_resp_props.json.return_value = {"default_generation_settings": {"n_ctx": 8192}}

        with patch("requests.get") as mock_get:
            mock_get.return_value = mock_resp_health
            self.assertTrue(is_llamacpp_available())

            mock_get.return_value = mock_resp_models
            models = get_available_llamacpp_models()
            self.assertEqual(models, ["gemma-4-E4B-it-Q4_K_M.gguf", "llama-3-8b.gguf"])

            mock_get.return_value = mock_resp_props
            props = get_llamacpp_server_props()
            self.assertEqual(props["default_generation_settings"]["n_ctx"], 8192)

        # 2. Offline / unreachable server
        import requests
        with patch("requests.get", side_effect=requests.exceptions.ConnectionError("Connection refused")):
            self.assertFalse(is_llamacpp_available())
            self.assertEqual(get_available_llamacpp_models(), [])
            self.assertEqual(get_llamacpp_server_props(), {})

    def test_ai_service_routes_to_llamacpp(self):
        from unittest.mock import patch, MagicMock
        from llm_api.ai_service import AIService

        config = self.SystemConfiguration.get_solo()
        config.hosting_backend = self.SystemConfiguration.HostingBackend.LLAMACPP
        config.active_llamacpp_model = self.gguf_model
        config.save()

        mock_openai_response = MagicMock()
        mock_openai_response.status_code = 200
        mock_openai_response.json.return_value = {
            "id": "chatcmpl-test",
            "choices": [{"message": {"role": "assistant", "content": "Hello from CPU llama-server!"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18}
        }

        service = AIService()
        service.role = "web"

        with patch("requests.post", return_value=mock_openai_response) as mock_post:
            response = service.generate_response2(
                messages=[{"role": "user", "content": "Say hello"}],
                user=self.user,
                log_kwargs={"skip_log": True}
            )
            self.assertEqual(response, ["Hello from CPU llama-server!"])
            self.assertTrue(mock_post.called)
            called_url = mock_post.call_args[0][0]
            called_payload = mock_post.call_args[1]["json"]
            self.assertTrue(called_url.endswith("/v1/chat/completions"))
            self.assertEqual(called_payload["model"], "/srv/reason/models/gemma-4-E4B-it-Q4_K_M.gguf")

    def test_hardware_cpu_vector_instructions_and_advisor(self):
        from llm_api.hardware import HostCPUInfo, HardwareProfile, get_backend_recommendations

        cpu = HostCPUInfo(
            physical_cores=8,
            total_threads=16,
            total_ram_mb=32768.0,
            available_ram_mb=24000.0,
            has_avx=True,
            has_avx2=True,
            has_avx512=False
        )
        self.assertEqual(cpu.recommended_llamacpp_threads, 7)
        self.assertEqual(cpu.vector_instructions_str, "AVX2")

        profile = HardwareProfile(cuda_available=False, devices=[], primary_device=None, host_cpu=cpu)
        self.assertIn("AVX2", profile.summary)

        rec = get_backend_recommendations(profile=profile, requested_context=8192)
        self.assertEqual(rec.llamacpp_threads, 7)
        self.assertEqual(rec.llamacpp_max_context, 8192)
        self.assertEqual(rec.llamacpp_recommended_quant, "gguf_q8_0")
        self.assertEqual(rec.recommended_quantization, "gguf_q4_k_m")
        self.assertTrue(any("llama.cpp" in note for note in rec.advisory_notes))


class CPUMiniModelAndResilienceTests(TestCase):
    """
    Tests for WS26:
    1. Dedicated MiniModel class, GGUF directory discovery, and Admin dropdown selector.
    2. Non-blocking Conversation Title maintenance and fast tokenization with fail-safe
       resilience when llama.cpp is offline or shut down.
    3. Independent 'Local:' and 'Mini:' header-bar indicators.
    """

    def setUp(self):
        import tempfile
        from llm_api.llamacpp_client import clear_llamacpp_health_cache
        clear_llamacpp_health_cache()
        self.user = User.objects.create_user(username="mini_tester", password="password123")
        self.temp_models_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        from llm_api.llamacpp_client import clear_llamacpp_health_cache
        clear_llamacpp_health_cache()
        self.temp_models_dir.cleanup()

    def test_discover_gguf_files_and_minimodel_form_dropdown(self):
        from django.test import override_settings
        from django import forms
        from llm_api.models import MiniModel, discover_gguf_files
        from llm_api.admin import MiniModelForm

        models_path = self.temp_models_dir.name
        # Initially empty directory -> TextInput fallback
        with override_settings(REASON_MODELS_DIR=models_path):
            self.assertEqual(discover_gguf_files(), [])
            empty_form = MiniModelForm()
            self.assertNotIsInstance(empty_form.fields["gguf_filename"].widget, forms.Select)

            # Place two .gguf files and one non-gguf file in REASON_MODELS_DIR
            for fname in ["Gemma-4-e4B-it-Q5_K_M.gguf", "SmolLM2-1.7B-Instruct-Q4_K_M.gguf", "readme.txt"]:
                with open(os.path.join(models_path, fname), "wb") as fh:
                    fh.write(b"GGUF")

            discovered = discover_gguf_files()
            self.assertEqual(
                discovered,
                ["Gemma-4-e4B-it-Q5_K_M.gguf", "SmolLM2-1.7B-Instruct-Q4_K_M.gguf"],
            )

            # Form now renders a Select dropdown populated with the discovered .gguf files
            populated_form = MiniModelForm()
            self.assertIsInstance(populated_form.fields["gguf_filename"].widget, forms.Select)
            choice_values = [c[0] for c in populated_form.fields["gguf_filename"].widget.choices]
            self.assertIn("Gemma-4-e4B-it-Q5_K_M.gguf", choice_values)
            self.assertIn("SmolLM2-1.7B-Instruct-Q4_K_M.gguf", choice_values)

            # Saving MiniModel without explicit name auto-derives friendly name from filename
            mini = MiniModel.objects.create(gguf_filename="Gemma-4-e4B-it-Q5_K_M.gguf")
            self.assertEqual(mini.name, "Gemma-4-e4B-it-Q5_K_M")
            self.assertEqual(mini.gguf_path, os.path.join(models_path, "Gemma-4-e4B-it-Q5_K_M.gguf"))
            self.assertTrue(mini.file_exists)

    def test_system_configuration_syncs_active_minimodel_marker_file(self):
        from django.test import override_settings
        from llm_api.models import MiniModel, SystemConfiguration

        models_path = self.temp_models_dir.name
        with override_settings(REASON_MODELS_DIR=models_path):
            mini = MiniModel.objects.create(
                name="Gemma 4 E4B",
                gguf_filename="Gemma-4-e4B-it-Q5_K_M.gguf",
            )
            config = SystemConfiguration.get_solo()
            config.active_mini_model = mini
            config.save()

            marker_file = os.path.join(models_path, ".active_minimodel")
            self.assertTrue(os.path.isfile(marker_file))
            with open(marker_file, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), mini.gguf_path)

    def test_non_blocking_resilience_when_llamacpp_is_offline(self):
        """
        Ensures that when llama-server is shut down or unreachable, token counting
        and conversation title generation fail open instantaneously without raising
        or blocking the process.
        """
        import requests
        from unittest.mock import patch
        from llm_api.models import MiniModel, SystemConfiguration, Conversation
        from llm_api.llamacpp_client import (
            tokenize_with_llamacpp,
            generate_title_with_minimodel,
            maybe_refine_conversation_title,
            fallback_conversation_title,
            clear_llamacpp_health_cache,
        )
        from llm_api.ai_service import AIService

        mini = MiniModel.objects.create(
            name="Gemma 4 E4B",
            gguf_filename="Gemma-4-e4B-it-Q5_K_M.gguf",
        )
        config = SystemConfiguration.get_solo()
        config.active_mini_model = mini
        config.use_mini_model_for_utilities = True
        config.save()

        conv = Conversation.objects.create(
            user=self.user,
            title=fallback_conversation_title("Design a factorial study on autonomous drone wind resistance. Include 3 wind speeds."),
        )
        self.assertEqual(conv.title, "Design a factorial study on autonomous drone wind resistance.")

        with patch("requests.get", side_effect=requests.exceptions.ConnectionError("Connection refused")), \
             patch("requests.post", side_effect=requests.exceptions.ConnectionError("Connection refused")):
            clear_llamacpp_health_cache()
            # 1. Tokenize returns None gracefully
            self.assertIsNone(tokenize_with_llamacpp("Test prompt when server is down"))
            # 2. Title generator returns None gracefully and keeps fallback title intact
            self.assertIsNone(generate_title_with_minimodel("Test prompt"))
            self.assertIsNone(maybe_refine_conversation_title(str(conv.id), "Test prompt"))
            conv.refresh_from_db()
            self.assertEqual(conv.title, "Design a factorial study on autonomous drone wind resistance.")

            # 3. AIService.count_conversation_tokens falls back cleanly when both llama.cpp and HF tokenizer are unavailable
            service = AIService()
            service.tokenizer = None
            with patch.object(service, "load_models", return_value=None):
                tokens = service.count_conversation_tokens([{"role": "user", "content": "Hello world from CPU fallback!"}])
                self.assertGreater(tokens, 0)

    def test_online_minimodel_title_refinement_and_token_counting(self):
        from unittest.mock import patch, MagicMock
        from llm_api.models import MiniModel, SystemConfiguration, Conversation
        from llm_api.llamacpp_client import (
            tokenize_with_llamacpp,
            maybe_refine_conversation_title,
            clear_llamacpp_health_cache,
        )

        mini = MiniModel.objects.create(
            name="Gemma 4 E4B",
            gguf_filename="Gemma-4-e4B-it-Q5_K_M.gguf",
        )
        config = SystemConfiguration.get_solo()
        config.active_mini_model = mini
        config.use_mini_model_for_utilities = True
        config.save()

        conv = Conversation.objects.create(user=self.user, title="Initial Fallback Title")

        mock_health = MagicMock(status_code=200)
        mock_tokenize = MagicMock(status_code=200)
        mock_tokenize.json.return_value = {"tokens": [101, 202, 303, 404, 505]}

        mock_chat = MagicMock(status_code=200)
        mock_chat.json.return_value = {
            "choices": [{"message": {"content": "\"Drone Wind Resistance Study\""}}]
        }

        clear_llamacpp_health_cache()
        with patch("requests.get", return_value=mock_health), \
             patch("requests.post", side_effect=[mock_tokenize, mock_chat]):
            tok_count = tokenize_with_llamacpp("Five tokens in this sentence")
            self.assertEqual(tok_count, 5)

            new_title = maybe_refine_conversation_title(
                str(conv.id),
                "We need a factorial experiment testing drone stability in high wind conditions.",
            )
            self.assertEqual(new_title, "Drone Wind Resistance Study")
            conv.refresh_from_db()
            self.assertEqual(conv.title, "Drone Wind Resistance Study")

    def test_header_bar_shows_local_and_mini_independently(self):
        from unittest.mock import patch
        from django.test import RequestFactory
        from django.template.loader import render_to_string
        from llm_api.models import LocalAIModel, MiniModel, SystemConfiguration
        from metacognition.context_processors import active_model_context

        rf = RequestFactory()
        request = rf.get("/demo/")
        request.user = self.user

        config = SystemConfiguration.get_solo()
        config.hosting_backend = "pytorch"
        config.active_local_model = None
        config.active_mini_model = None
        config.save()

        # 1. Both unconfigured -> Local: None and Mini: None
        ctx = active_model_context(request)
        self.assertEqual(ctx["active_model_info"]["badge_label"], "Local: None")
        self.assertEqual(ctx["mini_model_info"]["badge_label"], "Mini: None")
        rendered = render_to_string("includes/active_model_pill.html", ctx)
        self.assertIn("Local: None", rendered)
        self.assertIn("Mini: None", rendered)

        # 2. Mini configured while Local is None -> Local: None and Mini: Gemma 4 E4B
        mini = MiniModel.objects.create(
            name="Gemma 4 E4B",
            gguf_filename="Gemma-4-e4B-it-Q5_K_M.gguf",
        )
        config.active_mini_model = mini
        config.save()

        with patch("llm_api.llamacpp_client.is_llamacpp_available_cached", return_value=True):
            ctx = active_model_context(request)
            self.assertEqual(ctx["active_model_info"]["badge_label"], "Local: None")
            self.assertEqual(ctx["mini_model_info"]["badge_label"], "Mini: Gemma 4 E4B")
            self.assertEqual(ctx["mini_model_info"]["badge_icon"], "🟢")
            rendered = render_to_string("includes/active_model_pill.html", ctx)
            self.assertIn("Local: None", rendered)
            self.assertIn("Mini: Gemma 4 E4B", rendered)

        # 3. Both Local and Mini configured -> shown independently
        with patch("llm_api.modality_detector.introspect_hf_modality", return_value=False):
            local_mod = LocalAIModel.objects.create(name="Mistral NeMo 12B", hf_model_id="mistralai/Mistral-Nemo-Instruct-2407")
        config.active_local_model = local_mod
        config.save()

        with patch("llm_api.llamacpp_client.is_llamacpp_available_cached", return_value=False):
            ctx = active_model_context(request)
            self.assertEqual(ctx["active_model_info"]["badge_label"], "Local: Mistral NeMo 12B")
            self.assertEqual(ctx["mini_model_info"]["badge_label"], "Mini: Gemma 4 E4B")
            self.assertEqual(ctx["mini_model_info"]["badge_icon"], "🟡")
            rendered = render_to_string("includes/active_model_pill.html", ctx)
            self.assertIn("Local: Mistral NeMo 12B", rendered)
            self.assertIn("Mini: Gemma 4 E4B", rendered)

    def test_minimodel_admin_file_status_formatting(self):
        from unittest.mock import MagicMock
        from llm_api.admin import MiniModelAdmin
        from llm_api.models import MiniModel

        admin = MiniModelAdmin(MiniModel, MagicMock())

        # When file exists -> returns mark_safe Found badge without format_html error
        obj_found = MagicMock(file_exists=True)
        html_found = admin.file_status(obj_found)
        self.assertIn("✓ Found", str(html_found))
        self.assertIn("#16a34a", str(html_found))

        # When file is missing -> returns formatted Missing badge with path
        obj_missing = MagicMock(file_exists=False, gguf_path="/srv/reason/models/missing.gguf")
        html_missing = admin.file_status(obj_missing)
        self.assertIn("⚠ Missing (/srv/reason/models/missing.gguf)", str(html_missing))
        self.assertIn("#d97706", str(html_missing))

    def test_torch_compatibility_shims_quarantine_torchao_without_fake_fp8_polyfills(self):
        import sys
        import torch
        import torch.nn.functional as F
        from llm_api.torch_compat import apply_torch_compatibility_shims

        apply_torch_compatibility_shims()

        # torchao is quarantined rather than monkey-patching fake PyTorch 2.9+ FP8 attributes onto torch < 2.9
        self.assertIsNone(sys.modules.get("torchao"))
        if tuple(int(p) for p in torch.__version__.split("+")[0].split(".")[:2]) < (2, 9):
            self.assertFalse(hasattr(F, "_ScalingType"))

    def test_load_models_prioritizes_local_files_only(self):
        from unittest.mock import patch, MagicMock
        from llm_api.ai_service import AIService
        from llm_api.models import SystemConfiguration, LocalAIModel

        local_mod = LocalAIModel.objects.create(name="Gemma 4B Test", hf_model_id="google/gemma-4-E2B-it")
        config = SystemConfiguration.get_solo()
        config.hosting_backend = "pytorch"
        config.active_local_model = local_mod
        config.save()

        service = AIService()
        service.role = "inference"

        mock_model = MagicMock()
        mock_model.config.eos_token_id = 1
        mock_model.config.pad_token_id = 1

        with patch("transformers.AutoModelForCausalLM.from_pretrained", return_value=mock_model) as mock_from_pretrained, \
             patch("outlines.models.transformers.Transformers", return_value=MagicMock()):
            service.load_models()

            # Ensure from_pretrained was called with local_files_only=True
            self.assertTrue(mock_from_pretrained.called)
            first_call_kwargs = mock_from_pretrained.call_args[1]
            self.assertTrue(first_call_kwargs.get("local_files_only"))
            self.assertIsNone(service.load_error)
            self.assertIsNotNone(service.model)
            # Verify Gemma turn terminator <turn|> (token 106) was registered in terminators
            self.assertIn(106, service.terminators)

    def test_load_models_records_load_error_on_failure(self):
        from unittest.mock import patch
        from llm_api.ai_service import AIService
        from llm_api.models import SystemConfiguration, LocalAIModel

        local_mod = LocalAIModel.objects.create(name="Failing Model", hf_model_id="nonexistent/fail-model")
        config = SystemConfiguration.get_solo()
        config.hosting_backend = "pytorch"
        config.active_local_model = local_mod
        config.save()

        service = AIService()
        service.role = "inference"

        with patch("transformers.AutoModelForCausalLM.from_pretrained", side_effect=OSError("Disk read failure or 404")):
            with self.assertRaises(OSError):
                service.load_models()

            self.assertIsNotNone(service.load_error)
            self.assertIn("Disk read failure", service.load_error)
            self.assertIsNone(service.model)

    def test_internal_ping_returns_503_when_pytorch_model_not_loaded(self):
        from unittest.mock import patch, MagicMock
        from django.test import RequestFactory
        from llm_api.api import internal_ping
        from llm_api.models import SystemConfiguration, LocalAIModel

        local_mod = LocalAIModel.objects.create(name="Gemma Test", hf_model_id="google/gemma-test")
        config = SystemConfiguration.get_solo()
        config.hosting_backend = "pytorch"
        config.active_local_model = local_mod
        config.save()

        mock_ai = MagicMock()
        mock_ai.model = None
        mock_ai.load_error = "CUDA out of memory"

        rf = RequestFactory()
        req = rf.get("/api/llm/internal/ping/")

        with patch("llm_api.api.service_registry") as mock_registry:
            mock_registry.ai_service = mock_ai
            response = internal_ping(req)

            self.assertEqual(response.status_code, 503)
            import json
            data = json.loads(response.content.decode("utf-8"))
            self.assertEqual(data["status"], "error")
            self.assertFalse(data["model_loaded"])
            self.assertIn("CUDA out of memory", data["error"])

    def test_internal_ping_returns_200_when_pytorch_model_loaded(self):
        from unittest.mock import patch, MagicMock
        from django.test import RequestFactory
        from llm_api.api import internal_ping
        from llm_api.models import SystemConfiguration, LocalAIModel

        local_mod = LocalAIModel.objects.create(name="Gemma Test", hf_model_id="google/gemma-test")
        config = SystemConfiguration.get_solo()
        config.hosting_backend = "pytorch"
        config.active_local_model = local_mod
        config.save()

        mock_ai = MagicMock()
        mock_ai.model = MagicMock()
        mock_ai.load_error = None

        rf = RequestFactory()
        req = rf.get("/api/llm/internal/ping/")

        with patch("llm_api.api.service_registry") as mock_registry:
            mock_registry.ai_service = mock_ai
            response = internal_ping(req)

            self.assertEqual(response.status_code, 200)
            import json
            data = json.loads(response.content.decode("utf-8"))
            self.assertEqual(data["status"], "ok")
            self.assertTrue(data["model_loaded"])

    def test_openai_chat_completions_returns_500_json_on_unhandled_error(self):
        from unittest.mock import patch
        from django.test import RequestFactory
        from llm_api.api import openai_chat_completions, OpenAIChatCompletionIn, OpenAIChatMessage

        payload = OpenAIChatCompletionIn(
            messages=[OpenAIChatMessage(role="user", content="Hello")],
            max_tokens=50
        )
        rf = RequestFactory()
        req = rf.post("/api/llm/v1/chat/completions")

        with patch("llm_api.api.service_registry.ai_service.generate_response2", side_effect=RuntimeError("Model crashed")):
            response = openai_chat_completions(req, payload)
            self.assertEqual(response.status_code, 500)
            import json
            data = json.loads(response.content.decode("utf-8"))
            self.assertIn("error", data)
            self.assertEqual(data["error"]["type"], "RuntimeError")
            self.assertIn("Model crashed", data["error"]["message"])

    def test_context_processor_surfaces_red_badge_on_load_error(self):
        from unittest.mock import MagicMock
        from django.test import RequestFactory
        from metacognition.context_processors import active_model_context, _PRIMARY_HEALTH_CACHE
        from llm_api.models import SystemConfiguration, LocalAIModel

        local_mod = LocalAIModel.objects.create(name="Gemma Error Model", hf_model_id="google/gemma-err")
        config = SystemConfiguration.get_solo()
        config.hosting_backend = "pytorch"
        config.active_local_model = local_mod
        config.save()

        rf = RequestFactory()
        req = rf.get("/demo/")
        req.user = MagicMock(is_authenticated=False)

        import time
        _PRIMARY_HEALTH_CACHE.clear()
        _PRIMARY_HEALTH_CACHE["pytorch"] = (time.monotonic(), False)
        _PRIMARY_HEALTH_CACHE["pytorch_error"] = (time.monotonic(), "CUDA out of memory")

        ctx = active_model_context(req)
        self.assertEqual(ctx["active_model_info"]["badge_icon"], "🔴")
        self.assertEqual(ctx["active_model_info"]["status_color"], "#ef4444")
        self.assertIn("CUDA out of memory", ctx["active_model_info"]["status_text"])

    def test_system_configuration_admin_backend_status_display_and_fieldsets(self):
        from unittest.mock import MagicMock
        from llm_api.admin import SystemConfigurationAdmin
        from llm_api.models import SystemConfiguration, MiniModel

        admin = SystemConfigurationAdmin(SystemConfiguration, MagicMock())

        # Verify fieldsets: system_tokenizer must not be in Hosting Strategy
        strategy_fieldset = None
        for name, opts in admin.fieldsets:
            if name == "Hosting Strategy":
                strategy_fieldset = opts
                break

        self.assertIsNotNone(strategy_fieldset)
        self.assertNotIn("system_tokenizer", strategy_fieldset["fields"])
        self.assertIn("hosting_backend", strategy_fieldset["fields"])

        # Verify backend_status_display exists and renders HTML
        config = SystemConfiguration.get_solo()
        mini = MiniModel.objects.create(name="Gemma CPU Mini", gguf_filename="gemma_cpu.gguf")
        config.active_mini_model = mini
        config.save()

        html = admin.backend_status_display(config)
        self.assertIn("Active Runtime Backend & Model Health", str(html))
        self.assertIn("Gemma CPU Mini", str(html))


class OfflineRestartResilienceAndDiagnosticsTests(TestCase):
    """Tests for WS30: Zero-update restarts, cache-first HF resolution, and SystemConfig Admin notifications."""

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            username="ws30_admin", email="ws30@example.com", password="password123"
        )
        self.client.login(username="ws30_admin", password="password123")

    def test_vllm_client_uses_pull_never_and_returns_diagnostic_tuple(self):
        import subprocess
        from unittest.mock import patch
        from llm_api.models import LocalAIModel
        from llm_api import vllm_client

        model = LocalAIModel.objects.create(name="Gemma VLLM", hf_model_id="google/gemma-4-E2B-it")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            ok, msg = vllm_client.start_container(model)
            self.assertTrue(ok)
            cmd = mock_run.call_args[0][0]
            self.assertIn("--no-build", cmd)
            self.assertIn("--pull", cmd)
            self.assertIn("never", cmd)

        with patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "docker", stderr="no such image: vllm/vllm-openai:latest"),
        ):
            ok, msg = vllm_client.start_container(model)
            self.assertFalse(ok)
            self.assertIn("vllm/vllm-openai:latest", msg)

    def test_ollama_client_uses_pull_never_and_returns_diagnostic_tuple(self):
        import subprocess
        from unittest.mock import patch
        from llm_api import ollama_client

        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            ok, msg = ollama_client.start_container()
            self.assertTrue(ok)
            cmd = mock_run.call_args[0][0]
            self.assertIn("--no-build", cmd)
            self.assertIn("--pull", cmd)
            self.assertIn("never", cmd)

        with patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "docker", stderr="image missing locally"),
        ):
            ok, msg = ollama_client.start_container()
            self.assertFalse(ok)
            self.assertIn("image missing locally", msg)

    def test_sync_hosting_backend_state_skips_client_roles(self):
        from unittest.mock import patch
        from django.test import override_settings
        from llm_api.apps import LazyServiceRegistry
        from llm_api.models import SystemConfiguration, LocalAIModel

        model = LocalAIModel.objects.create(name="VLLM Target", hf_model_id="google/gemma-4-E2B-it")
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = SystemConfiguration.HostingBackend.VLLM
        cfg.active_vllm_model = model
        cfg.save()

        registry = LazyServiceRegistry()
        for client_role in ("web", "worker", "scheduler"):
            with override_settings(VERBAL_ROLE=client_role, ENABLE_HOSTING_BACKEND_SYNC=True), \
                 patch("llm_api.vllm_client.start_container") as mock_vllm_start, \
                 patch("llm_api.ollama_client.stop_container") as mock_ollama_stop:
                registry._sync_hosting_backend_state()
                mock_vllm_start.assert_not_called()
                mock_ollama_stop.assert_not_called()

    def test_ai_service_web_worker_skips_hf_tokenizer_when_minimodel_active(self):
        from unittest.mock import patch
        from llm_api.ai_service import AIService
        from llm_api.models import MiniModel, SystemConfiguration

        mini = MiniModel.objects.create(name="Local GGUF Mini", gguf_filename="mini.gguf")
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = SystemConfiguration.HostingBackend.PYTORCH
        cfg.active_mini_model = mini
        cfg.use_mini_model_for_utilities = True
        cfg.system_tokenizer = None
        cfg.save()

        service = AIService()
        service.role = "worker"

        with patch("transformers.AutoTokenizer.from_pretrained") as mock_tok, \
             patch("requests.get") as mock_ping:
            mock_ping.return_value.status_code = 200
            service.load_models()
            mock_tok.assert_not_called()
            self.assertIsNone(service.tokenizer)

    def test_ai_service_never_fetches_unconfigured_default_tokenizer_remotely(self):
        from unittest.mock import patch
        from llm_api.ai_service import AIService
        from llm_api.models import SystemConfiguration

        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = SystemConfiguration.HostingBackend.PYTORCH
        cfg.active_local_model = None
        cfg.active_mini_model = None
        cfg.system_tokenizer = None
        cfg.save()

        service = AIService()
        service.role = "web"

        with patch("transformers.AutoTokenizer.from_pretrained", side_effect=OSError("Not cached")) as mock_tok, \
             patch("requests.get") as mock_ping:
            mock_ping.return_value.status_code = 200
            service.load_models()
            mock_tok.assert_called_once()
            self.assertTrue(mock_tok.call_args[1].get("local_files_only"))
            self.assertIsNone(service.tokenizer)

    def test_introspect_hf_modality_is_cache_only_by_default(self):
        from unittest.mock import patch
        from llm_api.modality_detector import introspect_hf_modality, _MODALITY_CACHE
        from llm_api.models import LocalAIModel

        _MODALITY_CACHE.pop("uncached-org/custom-text-model", None)
        with patch("transformers.AutoConfig.from_pretrained", side_effect=OSError("Not cached")) as mock_cfg:
            model = LocalAIModel.objects.create(
                name="Custom Text Model",
                hf_model_id="uncached-org/custom-text-model",
            )
            _ = str(model)
            # Only the local_files_only=True attempt is permitted; never remote HTTP fallback
            mock_cfg.assert_called_once()
            self.assertTrue(mock_cfg.call_args[1].get("local_files_only"))
            self.assertFalse(introspect_hf_modality("uncached-org/custom-text-model"))

    def test_diagnostics_reports_unavailable_vllm_image_and_uncached_hf_model(self):
        from unittest.mock import patch, MagicMock
        from llm_api.diagnostics import (
            DockerDaemonStatus,
            inspect_docker_service_readiness,
            check_hf_model_cached,
        )

        daemon_ok = DockerDaemonStatus(available=True, detail="Docker Engine v26.1.0")
        with patch("llm_api.diagnostics.inspect_docker_image_local", return_value=(False, "No such image")), \
             patch("llm_api.diagnostics.inspect_docker_container", return_value=(False, False, "")):
            vllm_status = inspect_docker_service_readiness(
                "vllm", "DOCKER_VLLM_IMAGE", "vllm/vllm-openai:latest", "verbal_vllm", daemon_status=daemon_ok
            )
            self.assertFalse(vllm_status.image_present)
            self.assertFalse(vllm_status.container_running)
            self.assertIn("Unavailable", vllm_status.detail)
            self.assertIn("vllm/vllm-openai:latest", vllm_status.detail)

        with patch("huggingface_hub.try_to_load_from_cache", return_value=None):
            hf_status = check_hf_model_cached("google/gemma-4-12B-it")
            self.assertFalse(hf_status.cached_on_disk)
            self.assertIn("Not cached", hf_status.detail)

    def test_system_config_admin_shows_inline_availability_and_warns_on_save(self):
        from unittest.mock import patch
        from django.contrib.messages import get_messages
        from llm_api.diagnostics import (
            DockerDaemonStatus,
            DockerServiceReadiness,
            BackendAvailabilitySummary,
            HuggingFaceCacheStatus,
        )
        from llm_api.models import SystemConfiguration, LocalAIModel

        local_mod = LocalAIModel.objects.create(name="Gemma 12B", hf_model_id="google/gemma-4-12B-it")
        config = SystemConfiguration.get_solo()
        config.hosting_backend = SystemConfiguration.HostingBackend.PYTORCH
        config.active_local_model = local_mod
        config.save()

        mock_summary = BackendAvailabilitySummary(
            docker_daemon=DockerDaemonStatus(available=True, detail="Docker Engine v26.1.0"),
            vllm=DockerServiceReadiness(
                service_name="vllm",
                image_name="vllm/vllm-openai:latest",
                container_name="verbal_vllm",
                docker_accessible=True,
                image_present=False,
                container_exists=False,
                container_running=False,
                container_state="missing",
                detail="Unavailable: Docker image 'vllm/vllm-openai:latest' not found locally",
            ),
            ollama=DockerServiceReadiness(
                service_name="ollama",
                image_name="ollama/ollama",
                container_name="verbal_ollama",
                docker_accessible=True,
                image_present=False,
                container_exists=False,
                container_running=False,
                container_state="missing",
                detail="Unavailable: Docker image 'ollama/ollama' not found locally",
            ),
            llamacpp_binary_exists=True,
            llamacpp_binary_path="/srv/reason/bin/llama-server",
            llamacpp_gguf_files=("gemma_cpu.gguf",),
            llamacpp_online=False,
            pytorch_cuda_available=True,
            pytorch_online=True,
            pytorch_error=None,
        )

        with patch("llm_api.diagnostics.get_backend_availability_summary", return_value=mock_summary), \
             patch(
                 "llm_api.diagnostics.check_hf_model_cached",
                 return_value=HuggingFaceCacheStatus(
                     model_id="google/gemma-4-12B-it",
                     cached_on_disk=False,
                     cache_path=None,
                     detail="Not cached in HF_HOME",
                 ),
             ):
            # 1. Admin GET renders inline status badges & dropdown annotations cleanly without a separate matrix section
            resp = self.client.get(f"/admin/llm_api/systemconfiguration/{config.id}/change/")
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Unavailable: Docker image")
            self.assertContains(resp, "vllm/vllm-openai:latest")
            self.assertNotContains(resp, "Backend Infrastructure Readiness Matrix")

            # 2. Admin POST allows validly saving 'vllm' preference in DB while emitting a WARNING notification
            post_data = {
                "hosting_backend": SystemConfiguration.HostingBackend.VLLM,
                "active_local_model": str(local_mod.id),
                "active_vllm_model": "",
                "active_ollama_model": "",
                "active_mini_model": "",
                "use_mini_model_for_utilities": "on",
                "active_llamacpp_model": "",
                "system_tokenizer": "",
            }
            post_resp = self.client.post(f"/admin/llm_api/systemconfiguration/{config.id}/change/", post_data, follow=True)
            self.assertEqual(post_resp.status_code, 200)
            config.refresh_from_db()
            self.assertEqual(config.hosting_backend, SystemConfiguration.HostingBackend.VLLM)

            msgs = [str(m) for m in post_resp.context["messages"]]
            self.assertTrue(
                any("unavailable" in m.lower() and "vllm" in m.lower() for m in msgs),
                f"Expected Admin warning notification for unavailable vLLM backend, got: {msgs}",
            )


class WS31TestIsolationAndProxyModelTests(TestCase):
    """WS31 tests verifying fixture-load container isolation and proxy model reporting."""

    def test_manage_hosting_backend_skips_container_sync_on_raw_load(self):
        from unittest.mock import patch
        from llm_api.models import SystemConfiguration, manage_hosting_backend

        config = SystemConfiguration.get_solo()
        config._old_hosting_backend = "ollama"
        config.hosting_backend = "pytorch"

        with patch("llm_api.ollama_client.stop_container") as mock_stop_ollama, \
             patch("llm_api.vllm_client.stop_container") as mock_stop_vllm:
            manage_hosting_backend(SystemConfiguration, config, created=False, raw=True)

        mock_stop_ollama.assert_not_called()
        mock_stop_vllm.assert_not_called()

    def test_openai_chat_completions_includes_resolved_model(self):
        from unittest.mock import patch
        from django.test import RequestFactory
        from llm_api.api import OpenAIChatCompletionIn, openai_chat_completions
        from llm_api.models import LocalAIModel, SystemConfiguration

        model_obj, _ = LocalAIModel.objects.get_or_create(
            hf_model_id="google/gemma-4-E2B-it",
            defaults={"name": "Gemma 4 E2B"},
        )
        config = SystemConfiguration.get_solo()
        config.hosting_backend = SystemConfiguration.HostingBackend.OLLAMA
        config.active_ollama_model = model_obj
        config.save()

        rf = RequestFactory()
        req = rf.post("/api/llm/v1/chat/completions", data="{}", content_type="application/json")
        payload = OpenAIChatCompletionIn(
            model="local-model",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=16,
        )

        with patch("llm_api.api.service_registry") as mock_reg:
            mock_reg.ai_service.generate_response2.return_value = ["Hi there"]
            resp = openai_chat_completions(req, payload)

        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.content)
        self.assertEqual(body.get("model"), model_obj.name)
        self.assertEqual(body["choices"][0]["message"]["content"], "Hi there")

    def test_sanitize_messages_preserves_mid_conversation_system_observations(self):
        from llm_api.ai_service import _sanitize_messages

        msgs = [
            {"role": "system", "content": "Gather context using tools."},
            {"role": "user", "content": "Search France document."},
            {"role": "assistant", "content": '{"tool_calls": [{"name": "search_rag_chunks"}]}'},
            {"role": "system", "content": "[Tool 'search_rag_chunks' Result]: The capital of France is Paris."},
        ]
        sanitized = _sanitize_messages(msgs)

        self.assertEqual(len(sanitized), 3)
        self.assertEqual(sanitized[0]["role"], "user")
        self.assertIn("Gather context using tools.", sanitized[0]["content"])
        self.assertIn("Search France document.", sanitized[0]["content"])
        self.assertEqual(sanitized[1]["role"], "assistant")
        self.assertEqual(sanitized[2]["role"], "user")
        self.assertIn("The capital of France is Paris.", sanitized[2]["content"])

    def test_outlines_json_schema_forwarded_and_validated_in_proxy_requests(self):
        from unittest.mock import MagicMock, patch
        from outlines.types import JsonSchema
        from llm_api.ai_service import AIService

        svc = AIService()
        raw_schema = {
            "type": "object",
            "properties": {"status": {"type": "string"}},
            "required": ["status"],
        }
        wrapped = JsonSchema(raw_schema)

        extracted = svc._extract_json_schema_dict(wrapped)
        self.assertEqual(extracted, raw_schema)

        validated = svc._get_valid_structured_result(['{"status": "SUFFICIENT"}'], wrapped)
        self.assertEqual(validated, {"status": "SUFFICIENT"})

        with patch("requests.post") as mock_post:
            mock_resp = MagicMock()
            mock_resp.json.return_value = {
                "choices": [{"message": {"content": '{"status": "SUFFICIENT"}'}}],
                "usage": {"completion_tokens": 5},
                "model": "Gemma 4 E2B",
            }
            mock_resp.raise_for_status.return_value = None
            mock_post.return_value = mock_resp

            svc._execute_openai_standard_request(
                [{"role": "user", "content": "Evaluate context"}],
                max_new_tokens=64,
                temperature=0.0,
                num_return_sequences=1,
                response_schema=wrapped,
            )

        sent_payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent_payload["response_format"]["json_schema"]["schema"], raw_schema)

    def test_sanitize_messages_preserves_multimodal_list_content(self):
        from llm_api.ai_service import _sanitize_messages

        msgs = [
            {"role": "system", "content": "Inspect the plot carefully."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Extract radar curve."},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            },
        ]
        sanitized = _sanitize_messages(msgs)

        self.assertEqual(len(sanitized), 1)
        self.assertEqual(sanitized[0]["role"], "user")
        self.assertIsInstance(sanitized[0]["content"], list)
        self.assertEqual(sanitized[0]["content"][0]["text"], "Inspect the plot carefully.")
        self.assertEqual(sanitized[0]["content"][2]["image_url"]["url"], "data:image/png;base64,AAAA")

    def test_ollama_reasoning_effort_and_reasoning_fallback(self):
        from unittest.mock import MagicMock, patch
        from outlines.types import JsonSchema
        from llm_api.ai_service import AIService
        from llm_api.models import LocalAIModel, SystemConfiguration

        model_obj, _ = LocalAIModel.objects.get_or_create(
            hf_model_id="google/gemma-4-E2B-it",
            defaults={"name": "Gemma 4 E2B"},
        )
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = SystemConfiguration.HostingBackend.OLLAMA
        cfg.active_ollama_model = model_obj
        cfg.save()

        svc = AIService()
        wrapped = JsonSchema({"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]})

        with patch("requests.post") as mock_post:
            mock_resp = MagicMock()
            mock_resp.raise_for_status.return_value = None
            mock_resp.json.return_value = {
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"completion_tokens": 4},
                "model": "google/gemma-4-E2B-it",
            }
            mock_post.return_value = mock_resp
            svc._execute_openai_standard_request(
                [{"role": "user", "content": "Check"}],
                max_new_tokens=64,
                temperature=0.0,
                num_return_sequences=1,
                response_schema=wrapped,
            )
            self.assertEqual(mock_post.call_args.kwargs["json"].get("reasoning_effort"), "none")

        with patch("requests.post") as mock_post:
            mock_resp = MagicMock()
            mock_resp.raise_for_status.return_value = None
            mock_resp.json.return_value = {
                "choices": [{"message": {"content": "", "reasoning": "Fallback trace."}}],
                "usage": {"completion_tokens": 600},
                "model": "google/gemma-4-E2B-it",
            }
            mock_post.return_value = mock_resp
            res = svc._execute_openai_standard_request(
                [{"role": "user", "content": "Analyze"}],
                max_new_tokens=800,
                temperature=0.2,
                num_return_sequences=1,
            )
            self.assertNotIn("reasoning_effort", mock_post.call_args.kwargs["json"])
            self.assertEqual(res, "Fallback trace.")

    def test_openai_chat_completion_schema_accepts_multimodal_list(self):
        import json
        from unittest.mock import patch
        from django.test import RequestFactory
        from llm_api.api import OpenAIChatCompletionIn, openai_chat_completions

        payload = OpenAIChatCompletionIn(
            model="google/gemma-4-E2B-it",
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe the chart."},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            }],
            max_tokens=128,
        )
        req = RequestFactory().post("/api/llm/v1/chat/completions", data="{}", content_type="application/json")
        with patch("llm_api.api.service_registry") as mock_reg:
            mock_reg._ai_service = None
            mock_reg.ai_service.generate_response2.return_value = ["Line chart observed."]
            resp = openai_chat_completions(req, payload)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content)["choices"][0]["message"]["content"], "Line chart observed.")


class WS42BackendCoordinationAndTokenizerTests(TestCase):
    """WS42 unit tests for backend switching VRAM release and inference tokenizer resolution."""

    @override_settings(ENABLE_HOSTING_BACKEND_SYNC=True)
    def test_manage_hosting_backend_unloads_vram_when_switching_to_llamacpp(self):
        from unittest.mock import patch
        from llm_api.models import SystemConfiguration, manage_hosting_backend

        config = SystemConfiguration.get_solo()
        config._old_hosting_backend = "pytorch"
        config.hosting_backend = "llamacpp"

        with patch("requests.post") as mock_post, \
             patch("llm_api.ollama_client.stop_container"), \
             patch("llm_api.vllm_client.stop_container"):
            manage_hosting_backend(SystemConfiguration, config)
            mock_post.assert_called_with("http://127.0.0.1:8001/api/llm/internal/unload-vram/", timeout=5)

    @override_settings(ENABLE_HOSTING_BACKEND_SYNC=True)
    def test_manage_hosting_backend_reloads_model_when_switching_to_pytorch(self):
        from unittest.mock import patch
        from llm_api.models import SystemConfiguration, manage_hosting_backend

        config = SystemConfiguration.get_solo()
        config._old_hosting_backend = "llamacpp"
        config.hosting_backend = "pytorch"

        with patch("requests.post") as mock_post, \
             patch("llm_api.ollama_client.stop_container"), \
             patch("llm_api.vllm_client.stop_container"):
            manage_hosting_backend(SystemConfiguration, config)
            mock_post.assert_called_with("http://127.0.0.1:8001/api/llm/internal/reload-model/", timeout=10)

    def test_resolve_tokenizer_source_returns_pytorch_model_in_inference_mode_even_with_mini_model(self):
        from llm_api.ai_service import AIService
        from llm_api.models import SystemConfiguration, LocalAIModel, MiniModel

        service = AIService()
        service.role = "inference"
        local_model = LocalAIModel.objects.create(
            name="Gemma 4 12B",
            hf_model_id="google/gemma-4-12b-it",
            context_window=8192
        )
        mini_model = MiniModel.objects.create(
            name="Tiny Mini",
            gguf_filename="tiny.gguf"
        )
        config = SystemConfiguration.get_solo()
        config.hosting_backend = "pytorch"
        config.active_local_model = local_model
        config.active_mini_model = mini_model
        config.use_mini_model_for_utilities = True
        config.save()

        tok_id, allow_remote = service._resolve_tokenizer_source(config)
        self.assertEqual(tok_id, "google/gemma-4-12b-it")
        self.assertFalse(allow_remote)


class WS43InferenceStateMachineAndResilienceTests(TestCase):
    """
    WS43 tests for lock-free /internal/ping/ under concurrent model loading,
    honest 'loading' vs 'error' Admin status reporting, SystemConfiguration.get_solo()
    DB/FD error propagation, and settings-driven signal testing (no sys.argv hacks).
    """

    def test_internal_ping_non_blocking_during_concurrent_model_load(self):
        import threading
        import time
        from django.test import RequestFactory
        from llm_api.ai_service import AIService
        from llm_api.api import internal_ping
        from llm_api.models import LocalAIModel, SystemConfiguration

        local_model = LocalAIModel.objects.create(
            name="Gemma 4 12B",
            hf_model_id="google/gemma-4-12b-it",
            context_window=8192,
        )
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = "pytorch"
        cfg.active_local_model = local_model
        cfg.save()

        fake_ai = AIService()
        fake_ai.load_state = "loading"
        fake_ai.loading_model_id = local_model.hf_model_id

        # Hold BOTH service_registry._lock and fake_ai._lock in another thread to prove
        # internal_ping is genuinely lock-free and never stalls waiting on model load.
        locks_acquired = threading.Event()
        release_locks = threading.Event()

        def lock_holder():
            with service_registry._lock, fake_ai._lock:
                locks_acquired.set()
                release_locks.wait(timeout=5.0)

        holder = threading.Thread(target=lock_holder, daemon=True)
        holder.start()
        self.assertTrue(locks_acquired.wait(timeout=2.0))

        try:
            with unittest_patch_attr(service_registry, "_initializing_ai_service", fake_ai), \
                 unittest_patch_attr(service_registry, "_ai_service", None):
                rf = RequestFactory()
                results = []

                def fire_ping():
                    from django.db import connections
                    try:
                        t0 = time.monotonic()
                        resp = internal_ping(rf.get("/api/llm/internal/ping/"))
                        elapsed = time.monotonic() - t0
                        results.append((resp.status_code, json.loads(resp.content), elapsed))
                    finally:
                        connections.close_all()

                threads = [threading.Thread(target=fire_ping) for _ in range(12)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=2.0)
                    self.assertFalse(t.is_alive(), "internal_ping blocked on model load lock!")

                self.assertEqual(len(results), 12)
                for status_code, body, elapsed in results:
                    self.assertEqual(status_code, 200)
                    self.assertEqual(body.get("status"), "loading")
                    self.assertTrue(body.get("loading"))
                    self.assertFalse(body.get("model_loaded"))
                    self.assertLess(elapsed, 0.5)
        finally:
            release_locks.set()
            holder.join(timeout=2.0)

    @override_settings(ENABLE_LIVE_BACKEND_PING=True)
    def test_admin_and_diagnostics_distinguish_loading_from_host_unavailable(self):
        from unittest.mock import MagicMock, patch
        from django.contrib import admin
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from llm_api.admin import SystemConfigurationAdmin
        from llm_api.models import LocalAIModel, SystemConfiguration
        from metacognition.context_processors import clear_primary_backend_health_cache

        local_model = LocalAIModel.objects.create(
            name="Gemma 4 12B",
            hf_model_id="google/gemma-4-12b-it",
            context_window=8192,
        )
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = "pytorch"
        cfg.active_local_model = local_model
        cfg.save()

        clear_primary_backend_health_cache()
        loading_resp = MagicMock(status_code=200)
        loading_resp.json.return_value = {
            "status": "loading",
            "loading": True,
            "model_loaded": False,
            "model_name": "Gemma 4 12B",
        }

        sys_admin = SystemConfigurationAdmin(SystemConfiguration, admin.site)
        req = RequestFactory().post("/admin/llm_api/systemconfiguration/1/change/")
        req.user = User.objects.create_superuser("sys_adm", "s@e.com", "pw")
        req.session = "session"
        messages_store = FallbackStorage(req)
        req._messages = messages_store

        with patch("metacognition.context_processors.requests.get", return_value=loading_resp), \
             patch("llm_api.diagnostics.check_docker_daemon") as mock_docker, \
             patch("llm_api.diagnostics.check_hf_model_cached") as mock_hf:
            from llm_api.diagnostics import DockerDaemonStatus, HuggingFaceCacheStatus
            mock_docker.return_value = DockerDaemonStatus(available=True, detail="ok")
            mock_hf.return_value = HuggingFaceCacheStatus(
                model_id=local_model.hf_model_id, cached_on_disk=True, cache_path="/tmp", detail="Cached"
            )
            form_mock = MagicMock()
            sys_admin.save_model(req, cfg, form_mock, change=True)
            banner_html = str(sys_admin.backend_status_display(cfg))

        emitted_msgs = [m.message for m in messages_store]
        self.assertFalse(
            any("unavailable on this host" in m for m in emitted_msgs),
            f"Unexpected false unavailable warning while loading: {emitted_msgs}",
        )
        self.assertNotIn("Active Host Unavailable", banner_html)
        self.assertIn("Loading", banner_html)

        # Now verify a genuine 503 load_error DOES surface 'Active Host Unavailable'
        clear_primary_backend_health_cache()
        if hasattr(cfg, "_cached_availability_summary"):
            delattr(cfg, "_cached_availability_summary")
        err_resp = MagicMock(status_code=503)
        err_resp.json.return_value = {
            "status": "error",
            "model_loaded": False,
            "error": "OutOfMemoryError: CUDA out of memory",
        }
        with patch("metacognition.context_processors.requests.get", return_value=err_resp), \
             patch("llm_api.diagnostics.check_docker_daemon") as mock_docker, \
             patch("llm_api.diagnostics.check_hf_model_cached") as mock_hf:
            from llm_api.diagnostics import DockerDaemonStatus, HuggingFaceCacheStatus
            mock_docker.return_value = DockerDaemonStatus(available=True, detail="ok")
            mock_hf.return_value = HuggingFaceCacheStatus(
                model_id=local_model.hf_model_id, cached_on_disk=True, cache_path="/tmp", detail="Cached"
            )
            err_banner = str(sys_admin.backend_status_display(cfg))

        self.assertIn("Active Host Unavailable", err_banner)
        self.assertIn("CUDA out of memory", err_banner)

    def test_get_solo_raises_and_logs_error_on_connection_or_fd_exhaustion(self):
        from unittest.mock import patch
        from django.db import OperationalError
        from llm_api.ai_service import AIService
        from llm_api.models import SystemConfiguration

        with patch.object(
            SystemConfiguration.objects,
            "get_or_create",
            side_effect=OperationalError("FATAL: sorry, too many clients already"),
        ):
            with self.assertLogs("llm_api.models", level="ERROR") as cm:
                with self.assertRaises(OperationalError):
                    SystemConfiguration.get_solo()
            self.assertTrue(any("too many clients already" in line for line in cm.output))

        with patch.object(
            SystemConfiguration.objects,
            "get_or_create",
            side_effect=OSError(24, "Too many open files"),
        ):
            with self.assertLogs("llm_api.models", level="ERROR") as cm2:
                ai = AIService()
                ai.role = "inference"
                ai.run_model_load_safely()
            self.assertEqual(ai.load_state, "error")
            self.assertIn("Too many open files", ai.load_error or "")
            self.assertTrue(any("Too many open files" in line for line in cm2.output))

    def test_get_solo_still_returns_none_gracefully_when_table_missing_during_migrate(self):
        from unittest.mock import patch
        from django.db import ProgrammingError
        from llm_api.models import SystemConfiguration

        with patch.object(
            SystemConfiguration.objects,
            "get_or_create",
            side_effect=ProgrammingError('relation "llm_api_systemconfiguration" does not exist'),
        ):
            self.assertIsNone(SystemConfiguration.get_solo())

    def test_manage_hosting_backend_signal_runs_via_setting_without_sys_argv_patch(self):
        from unittest.mock import patch
        from llm_api.models import LocalAIModel, SystemConfiguration

        m1 = LocalAIModel.objects.create(name="Model A", hf_model_id="org/model-a", context_window=4096)
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = "llamacpp"
        cfg.active_local_model = m1
        cfg.save()

        with override_settings(ENABLE_HOSTING_BACKEND_SYNC=True), \
             patch("requests.post") as mock_post, \
             patch("llm_api.ollama_client.stop_container"), \
             patch("llm_api.vllm_client.stop_container"):
            cfg.hosting_backend = "pytorch"
            cfg.save()
            mock_post.assert_called_with("http://127.0.0.1:8001/api/llm/internal/reload-model/", timeout=10)


class unittest_patch_attr:
    """Small context manager setting an attribute even if not yet present on the target."""
    _MISSING = object()

    def __init__(self, target, attr, value):
        self.target = target
        self.attr = attr
        self.value = value
        self.prev = self._MISSING

    def __enter__(self):
        self.prev = getattr(self.target, self.attr, self._MISSING)
        setattr(self.target, self.attr, self.value)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.prev is self._MISSING:
            delattr(self.target, self.attr)
        else:
            setattr(self.target, self.attr, self.prev)


class WS44TorchaoQuarantineTests(TestCase):
    """Verifies unconditional PEP 451 quarantine of torchao to protect BitsAndBytes NF4 loading."""

    def test_torch_compat_blocks_torchao_even_when_top_level_import_succeeds(self):
        import importlib.util
        import sys
        import types
        from unittest.mock import patch
        import transformers.utils.import_utils as iu
        from llm_api.torch_compat import apply_torch_compatibility_shims

        # Simulate a lazy torchao package present in sys.modules whose top-level import
        # succeeded, as happens before transformers imports torchao.quantization.
        fake_torchao = types.ModuleType("torchao")
        fake_sub = types.ModuleType("torchao.quantization")
        prev_main = sys.modules.get("torchao", unittest_patch_attr._MISSING)
        prev_sub = sys.modules.get("torchao.quantization", unittest_patch_attr._MISSING)
        prev_fn = iu.is_torchao_available

        try:
            sys.modules["torchao"] = fake_torchao
            sys.modules["torchao.quantization"] = fake_sub
            with patch.dict(os.environ, {"VERBAL_ALLOW_TORCHAO": ""}, clear=False):
                apply_torch_compatibility_shims()
                self.assertIsNone(sys.modules.get("torchao"))
                self.assertNotIn("torchao.quantization", sys.modules)
                self.assertIsNone(importlib.util.find_spec("torchao"))
                self.assertFalse(iu.is_torchao_available())
                with self.assertRaises(ModuleNotFoundError):
                    __import__("torchao")
        finally:
            iu.is_torchao_available = prev_fn
            if prev_main is unittest_patch_attr._MISSING:
                sys.modules.pop("torchao", None)
            else:
                sys.modules["torchao"] = prev_main
            if prev_sub is unittest_patch_attr._MISSING:
                sys.modules.pop("torchao.quantization", None)
            else:
                sys.modules["torchao.quantization"] = prev_sub


class WS45TelemetryRoleAndLifespanTests(TestCase):
    """
    WS45 tests for:
    1. Blocking huggingface_hub /api/agent-harnesses and library telemetry probes.
    2. Preventing uncommanded runtime HF remote downloads when ALLOW_UNCOMMANDED_HF_DOWNLOADS=False.
    3. Dynamic AIService role resolution and explicit role-mismatch reporting on /internal/ping/ & /internal/reload-model/.
    4. Clean ASGI lifespan.startup / lifespan.shutdown handling in verbal_config.asgi.application.
    """

    def test_enforce_library_network_guardrails_blocks_hf_agent_harness_probe(self):
        from unittest.mock import patch
        import huggingface_hub.constants as hf_constants
        import huggingface_hub.utils._detect_agent as detect_agent_mod
        from huggingface_hub.utils import build_hf_headers
        from llm_api.torch_compat import enforce_library_network_guardrails

        with patch.object(detect_agent_mod, "_fetch_registry", side_effect=AssertionError("Outbound /api/agent-harnesses call forbidden!")) as mock_fetch:
            detect_agent_mod._registry = None
            enforce_library_network_guardrails()

            self.assertTrue(hf_constants.HF_HUB_DISABLE_TELEMETRY)
            self.assertTrue(hf_constants.HF_HUB_DISABLE_IMPLICIT_TOKEN)
            self.assertIsNotNone(detect_agent_mod._registry)
            self.assertEqual(os.environ.get("HF_HUB_DISABLE_TELEMETRY"), "1")
            self.assertEqual(os.environ.get("DO_NOT_TRACK"), "1")

            headers = build_hf_headers(library_name="transformers", library_version="4.50.0", token=False)
            self.assertIn("user-agent", headers)
            self.assertIsNone(detect_agent_mod.detect_agent())
            mock_fetch.assert_not_called()

    @override_settings(ALLOW_UNCOMMANDED_HF_DOWNLOADS=False)
    def test_system_tokenizer_and_pytorch_load_disallow_uncommanded_remote_fetch_by_default(self):
        from unittest.mock import patch
        from llm_api.ai_service import AIService
        from llm_api.models import LocalAIModel, SystemConfiguration

        tok_model = LocalAIModel.objects.create(name="Sys Tok", hf_model_id="org/uncached-sys-tok")
        llm_model = LocalAIModel.objects.create(name="Uncached LLM", hf_model_id="org/uncached-llm")
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = "pytorch"
        cfg.system_tokenizer = tok_model
        cfg.active_local_model = llm_model
        cfg.active_mini_model = None
        cfg.save()

        web_service = AIService()
        web_service.role = "web"
        tok_id, allow_remote = web_service._resolve_tokenizer_source(cfg)
        self.assertEqual(tok_id, "org/uncached-sys-tok")
        self.assertFalse(allow_remote)

        inf_service = AIService()
        inf_service.role = "inference"
        with patch("transformers.AutoTokenizer.from_pretrained", side_effect=OSError("Not in local cache")) as mock_tok, \
             patch("transformers.AutoModelForCausalLM.from_pretrained", side_effect=OSError("Not in local cache")) as mock_llm:
            with self.assertRaises(OSError):
                inf_service.load_models()
            # Strictly 1 local_files_only=True attempt each; zero remote fallback calls!
            self.assertEqual(mock_tok.call_count, 1)
            self.assertTrue(mock_tok.call_args.kwargs.get("local_files_only"))
            self.assertEqual(mock_llm.call_count, 1)
            self.assertTrue(mock_llm.call_args.kwargs.get("local_files_only"))
            self.assertEqual(inf_service.load_state, "error")

    def test_ai_service_honors_override_settings_role_and_internal_endpoints_flag_client_role_mismatch(self):
        from django.test import RequestFactory
        from llm_api.ai_service import AIService
        from llm_api.api import internal_ping, internal_reload_model
        from llm_api.models import LocalAIModel, SystemConfiguration

        local_mod = LocalAIModel.objects.create(name="Gemma 4 12B", hf_model_id="google/gemma-4-12b-it")
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = "pytorch"
        cfg.active_local_model = local_mod
        cfg.save()

        # Verify @override_settings(VERBAL_ROLE="inference") propagates when class role isn't forced to web
        with unittest_patch_attr(AIService, "role", AIService._IMPORT_TIME_ROLE), \
             override_settings(VERBAL_ROLE="inference"):
            inf_ai = AIService()
            self.assertEqual(inf_ai.role, "inference")

        # Verify misconfigured client role ('web') hitting internal_reload_model / internal_ping
        # immediately reports explicit VERBAL_ROLE misconfiguration instead of silent idle 503.
        misconfigured_ai = AIService()
        misconfigured_ai.role = "web"
        rf = RequestFactory()
        with override_settings(VERBAL_ROLE="web"), \
             unittest_patch_attr(service_registry, "_ai_service", misconfigured_ai), \
             unittest_patch_attr(service_registry, "_initializing_ai_service", None):
            reload_resp = internal_reload_model(rf.post("/api/llm/internal/reload-model/"))
            self.assertEqual(reload_resp.status_code, 503)
            self.assertEqual(misconfigured_ai.load_state, "error")
            self.assertIn("VERBAL_ROLE", misconfigured_ai.load_error)

            ping_resp = internal_ping(rf.get("/api/llm/internal/ping/"))
            self.assertEqual(ping_resp.status_code, 503)
            ping_data = json.loads(ping_resp.content)
            self.assertIn("VERBAL_ROLE", ping_data.get("error", ""))

    def test_asgi_application_supports_lifespan_startup_and_shutdown(self):
        import asyncio
        from verbal_config.asgi import application

        events_in = [
            {"type": "lifespan.startup"},
            {"type": "lifespan.shutdown"},
        ]
        events_out = []

        async def receive():
            return events_in.pop(0)

        async def send(message):
            events_out.append(message)

        asyncio.run(application({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send))
        self.assertEqual(
            events_out,
            [
                {"type": "lifespan.startup.complete"},
                {"type": "lifespan.shutdown.complete"},
            ],
        )


class WS46QuantizationSyncAndVRAMHeadroomTests(TestCase):
    """
    WS46 tests ensuring quantization_mode is the single source of truth on LocalAIModel,
    active model edits trigger inference reload, explicit dtype is passed alongside
    BitsAndBytesConfig, and warmup OOMs degrade gracefully.
    """

    def test_quantization_mode_persists_cleanly_without_legacy_flag_interference(self):
        from llm_api.models import LocalAIModel

        m = LocalAIModel.objects.create(
            name="Gemma 4 12B",
            hf_model_id="google/gemma-4-12B-it",
            quantization_mode=LocalAIModel.QuantizationMode.NONE,
        )
        m_from_db = LocalAIModel.objects.get(pk=m.pk)
        m_from_db.quantization_mode = LocalAIModel.QuantizationMode.NF4
        m_from_db.save()

        m_reloaded = LocalAIModel.objects.get(pk=m.pk)
        self.assertEqual(m_reloaded.quantization_mode, LocalAIModel.QuantizationMode.NF4)

    @override_settings(ENABLE_HOSTING_BACKEND_SYNC=True)
    def test_editing_active_local_model_quantization_triggers_inference_reload(self):
        from unittest.mock import patch
        from llm_api.models import LocalAIModel, SystemConfiguration

        m = LocalAIModel.objects.create(
            name="Gemma 4 12B",
            hf_model_id="google/gemma-4-12B-it",
            quantization_mode=LocalAIModel.QuantizationMode.NONE,
        )
        with patch("requests.post"), \
             patch("llm_api.ollama_client.stop_container"), \
             patch("llm_api.vllm_client.stop_container"):
            cfg = SystemConfiguration.get_solo()
            cfg.hosting_backend = "pytorch"
            cfg.active_local_model = m
            cfg.save()

        m_edit = LocalAIModel.objects.get(pk=m.pk)
        m_edit.quantization_mode = LocalAIModel.QuantizationMode.NF4
        with patch("requests.post") as mock_post:
            m_edit.save()
            mock_post.assert_called_once_with(
                "http://127.0.0.1:8001/api/llm/internal/reload-model/",
                timeout=10,
            )

    def test_load_models_passes_dtype_with_nf4_and_reports_oom_context(self):
        import torch
        from unittest.mock import MagicMock, patch
        from llm_api.ai_service import AIService
        from llm_api.diagnostics import HuggingFaceCacheStatus
        from llm_api.models import LocalAIModel, SystemConfiguration

        local_mod = LocalAIModel.objects.create(
            name="Gemma 4 12B",
            hf_model_id="google/gemma-4-12B-it",
            quantization_mode=LocalAIModel.QuantizationMode.NF4,
            compute_dtype="bfloat16",
        )
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = "pytorch"
        cfg.active_local_model = local_mod
        cfg.save()

        service = AIService()
        service.role = "inference"
        # Pre-seed an existing model reference to verify pre-load purge
        stale_model = MagicMock()
        service.model = stale_model

        fake_loaded_model = MagicMock()
        fake_loaded_model.named_modules.return_value = [("", fake_loaded_model)]
        fake_tok = MagicMock()
        fake_tok.pad_token_id = 0
        fake_tok.eos_token_id = 1
        fake_tok.convert_tokens_to_ids.return_value = 106

        cached_ok = HuggingFaceCacheStatus(
            model_id="google/gemma-4-12B-it",
            cached_on_disk=True,
            cache_path="/tmp/fake",
            detail="Cached",
        )
        with patch("torch.cuda.is_available", return_value=True), \
             patch("llm_api.diagnostics.check_hf_model_cached", return_value=cached_ok), \
             patch("transformers.AutoTokenizer.from_pretrained", return_value=fake_tok), \
             patch("transformers.AutoModelForCausalLM.from_pretrained", return_value=fake_loaded_model) as mock_fp, \
             patch("outlines.models.transformers.Transformers", return_value=MagicMock()):
            service.load_models()

        call_kwargs = mock_fp.call_args.kwargs
        self.assertIn("quantization_config", call_kwargs)
        self.assertIsNotNone(call_kwargs["quantization_config"])
        self.assertTrue(call_kwargs["quantization_config"].load_in_4bit)
        self.assertEqual(call_kwargs["quantization_config"].bnb_4bit_quant_type, "nf4")
        self.assertEqual(call_kwargs.get("dtype"), torch.bfloat16)

        # Now verify OOM includes explicit quantization diagnostic context in load_error when both primary + fallback OOM
        with patch("torch.cuda.is_available", return_value=True), \
             patch("llm_api.diagnostics.check_hf_model_cached", return_value=cached_ok), \
             patch("transformers.AutoTokenizer.from_pretrained", return_value=fake_tok), \
             patch.dict(os.environ, {"VERBAL_DISABLE_CPU_OFFLOAD_FALLBACK": "1"}), \
             patch("transformers.AutoModelForCausalLM.from_pretrained", side_effect=torch.cuda.OutOfMemoryError("CUDA out of memory. Tried to allocate 14.00 GiB")):
            with self.assertRaises(torch.cuda.OutOfMemoryError):
                service.load_models()
        self.assertIsNone(service.model)
        self.assertIn("quantization=nf4", service.load_error)
        self.assertIn("4bit_active=True", service.load_error)

    def test_caching_allocator_warmup_oom_is_caught_gracefully_without_expandable_segments(self):
        import torch
        from unittest.mock import patch
        import transformers.modeling_utils as mu
        from llm_api.torch_compat import apply_torch_compatibility_shims

        os.environ["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"
        apply_torch_compatibility_shims()
        self.assertNotIn("expandable_segments", os.environ.get("PYTORCH_CUDA_ALLOC_CONF", ""))
        self.assertTrue(getattr(mu.caching_allocator_warmup, "_verbal_safe_wrapped", False))

        # Simulate inner warmup raising OutOfMemoryError on >=20 GiB unquantized setup and verify wrapper swallows it safely
        orig_inner = mu.caching_allocator_warmup._verbal_inner_fn
        try:
            mu.caching_allocator_warmup._verbal_inner_fn = lambda *a, **kw: (_ for _ in ()).throw(
                torch.OutOfMemoryError("Warmup contiguous alloc failed")
            )
            with patch("torch.cuda.is_available", return_value=True), \
                 patch("torch.cuda.mem_get_info", return_value=(32 * 1024 ** 3, 40 * 1024 ** 3)), \
                 patch("torch.cuda.empty_cache") as mock_empty:
                # Must NOT raise!
                mu.caching_allocator_warmup(None, {}, None)
                mock_empty.assert_called_once()
        finally:
            mu.caching_allocator_warmup._verbal_inner_fn = orig_inner


class WS47CudaDriverCompatAndVRAMFittingTests(TestCase):
    """
    WS47 tests verifying:
    1. PYTORCH_CUDA_ALLOC_CONF / PYTORCH_ALLOC_CONF strips unsupported expandable_segments while preserving valid flags.
    2. caching_allocator_warmup is bypassed completely when hf_quantizer is active or free VRAM < 20 GiB,
       and catches RuntimeError ('Operation not supported by CUDA driver') if ever raised.
    3. AIService.load_models() automatically retries on primary CUDA OOM using a 4-bit-aware GPU+CPU hybrid
       device_map with llm_int8_enable_fp32_cpu_offload=True so ~13.4 GiB PLE models still load on 13.69 GiB free VRAM.
    4. RAGService defaults embeddings to CPU across all production roles including 'inference'.
    """

    def test_sanitize_cuda_allocator_env_strips_expandable_segments_and_preserves_other_flags(self):
        from unittest.mock import patch
        from llm_api.torch_compat import sanitize_cuda_allocator_env

        with patch.dict(
            os.environ,
            {
                "PYTORCH_CUDA_ALLOC_CONF": "max_split_size_mb:256,expandable_segments:True,garbage_collection_threshold:0.8",
                "PYTORCH_ALLOC_CONF": "expandable_segments:true",
            },
            clear=False,
        ):
            os.environ.pop("VERBAL_ALLOW_CUDA_EXPANDABLE_SEGMENTS", None)
            sanitize_cuda_allocator_env()
            self.assertEqual(
                os.environ.get("PYTORCH_CUDA_ALLOC_CONF"),
                "max_split_size_mb:256,garbage_collection_threshold:0.8",
            )
            self.assertNotIn("PYTORCH_ALLOC_CONF", os.environ)

    def test_caching_allocator_warmup_bypassed_for_quantized_or_sub_20gib_vram_and_catches_runtime_error(self):
        from unittest.mock import MagicMock, patch
        import transformers.modeling_utils as mu
        from llm_api.torch_compat import patch_transformers_allocator_warmup

        patch_transformers_allocator_warmup(force_import=True)
        orig_inner = mu.caching_allocator_warmup._verbal_inner_fn
        mock_inner = MagicMock()
        try:
            mu.caching_allocator_warmup._verbal_inner_fn = mock_inner

            # Case 1: hf_quantizer is active -> must skip inner warmup completely without calling torch.empty
            with patch("torch.cuda.is_available", return_value=True), \
                 patch("torch.cuda.mem_get_info", return_value=(40 * 1024 ** 3, 48 * 1024 ** 3)):
                mu.caching_allocator_warmup(MagicMock(), {"": 0}, hf_quantizer=MagicMock())
            mock_inner.assert_not_called()

            # Case 2: unquantized, but free VRAM is 13.69 GiB (< 20 GiB) -> must skip inner warmup completely
            with patch("torch.cuda.is_available", return_value=True), \
                 patch("torch.cuda.mem_get_info", return_value=(int(13.69 * 1024 ** 3), int(15.77 * 1024 ** 3))):
                mu.caching_allocator_warmup(MagicMock(), {"": 0}, hf_quantizer=None)
            mock_inner.assert_not_called()

            # Case 3: >= 20 GiB unquantized where inner warmup raises CUDA driver RuntimeError -> caught safely
            mock_inner.side_effect = RuntimeError("Operation not supported by CUDA driver")
            with patch("torch.cuda.is_available", return_value=True), \
                 patch("torch.cuda.mem_get_info", return_value=(32 * 1024 ** 3, 40 * 1024 ** 3)), \
                 patch("torch.cuda.empty_cache") as mock_empty:
                mu.caching_allocator_warmup(MagicMock(), {"": 0}, hf_quantizer=None)
                mock_empty.assert_called_once()
        finally:
            mu.caching_allocator_warmup._verbal_inner_fn = orig_inner

    def test_load_models_retries_with_hybrid_gpu_cpu_offload_on_primary_vram_oom(self):
        import torch
        from unittest.mock import MagicMock, patch
        from llm_api.ai_service import AIService
        from llm_api.diagnostics import HuggingFaceCacheStatus
        from llm_api.models import LocalAIModel, SystemConfiguration

        local_mod = LocalAIModel.objects.create(
            name="Gemma 4 12B PLE",
            hf_model_id="google/gemma-4-12B-it",
            quantization_mode=LocalAIModel.QuantizationMode.NF4,
            compute_dtype="bfloat16",
        )
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = "pytorch"
        cfg.active_local_model = local_mod
        cfg.save()

        service = AIService()
        service.role = "inference"

        fake_loaded_model = MagicMock()
        fake_loaded_model.named_modules.return_value = [("", fake_loaded_model)]
        fake_loaded_model.hf_device_map = {
            "model.language_model.embed_tokens": 0,
            "model.language_model.layers.0": 0,
            "model.language_model.embed_tokens_per_layer": "cpu",
        }
        fake_tok = MagicMock()
        fake_tok.pad_token_id = 0
        fake_tok.eos_token_id = 1
        fake_tok.convert_tokens_to_ids.return_value = 106

        cached_ok = HuggingFaceCacheStatus(
            model_id="google/gemma-4-12B-it",
            cached_on_disk=True,
            cache_path="/tmp/fake_gemma4",
            detail="Cached",
        )
        inferred_hybrid_map = {
            "model.language_model.embed_tokens": 0,
            "model.language_model.layers.0": 0,
            "model.language_model.embed_tokens_per_layer": "cpu",
        }

        call_log = []

        def fake_from_pretrained(model_id, **kwargs):
            call_log.append(kwargs)
            if len(call_log) == 1:
                raise torch.cuda.OutOfMemoryError("CUDA out of memory on primary full-GPU load")
            return fake_loaded_model

        with patch("torch.cuda.is_available", return_value=True), \
             patch("torch.cuda.mem_get_info", return_value=(int(13.69 * 1024 ** 3), int(15.77 * 1024 ** 3))), \
             patch("llm_api.diagnostics.check_hf_model_cached", return_value=cached_ok), \
             patch("transformers.AutoTokenizer.from_pretrained", return_value=fake_tok), \
             patch("llm_api.ai_service._infer_bnb_hybrid_device_map", return_value=inferred_hybrid_map) as mock_infer_map, \
             patch("transformers.AutoModelForCausalLM.from_pretrained", side_effect=fake_from_pretrained), \
             patch("outlines.models.transformers.Transformers", return_value=MagicMock()):
            service.load_models()

        self.assertEqual(service.load_state, "loaded")
        self.assertIs(service.model, fake_loaded_model)
        self.assertEqual(len(call_log), 2)
        # Attempt 1 tried pure GPU device_map={"": 0}
        self.assertEqual(call_log[0]["device_map"], {"": 0})
        # Attempt 2 used hybrid GPU+CPU device_map dict with llm_int8_enable_fp32_cpu_offload=True
        mock_infer_map.assert_called_once()
        self.assertEqual(call_log[1]["device_map"], inferred_hybrid_map)
        self.assertTrue(call_log[1]["quantization_config"].llm_int8_enable_fp32_cpu_offload)
        self.assertTrue(call_log[1]["quantization_config"].load_in_4bit)
        self.assertEqual(call_log[1]["quantization_config"].bnb_4bit_quant_type, "nf4")

    @override_settings(VERBAL_ROLE="inference")
    def test_rag_service_pins_embeddings_to_cpu_under_inference_role(self):
        from unittest.mock import patch
        from background_resources.rag_service import RAGService

        with patch.dict(os.environ, {"REASON_EMBEDDING_DEVICE": ""}, clear=False), \
             patch("background_resources.rag_service.load_huggingface_embeddings") as mock_load_emb:
            RAGService()
            mock_load_emb.assert_called_once()
            self.assertEqual(mock_load_emb.call_args.kwargs.get("device"), "cpu")


class WS52SafetensorsPreadLoadingTests(TestCase):
    """
    WS52: transformers 5.21.0 hardcodes safe_open(backend="mmap") on Linux, which reserves
    commit charge for the whole checkpoint (24 GB for Gemma 4 12B) and fails with ENOMEM.
    The shim rewrites mmap -> pread so tensors stream one slice at a time.
    """

    def setUp(self):
        import safetensors
        import transformers.integrations.accelerate as acc
        import transformers.modeling_layers as ml
        import transformers.modeling_utils as mu
        self._st, self._mu, self._ml, self._acc = safetensors, mu, ml, acc
        self._orig_st = safetensors.safe_open
        self._orig_mu = mu.safe_open
        self._orig_ml = ml.safe_open
        self._orig_acc = acc.safe_open

    def tearDown(self):
        self._st.safe_open = self._orig_st
        self._mu.safe_open = self._orig_mu
        self._ml.safe_open = self._orig_ml
        self._acc.safe_open = self._orig_acc

    def _install_with_fake(self, fake):
        from llm_api.torch_compat import patch_safetensors_pread_loading
        self._mu.safe_open = fake
        self._ml.safe_open = fake
        self._acc.safe_open = fake
        patch_safetensors_pread_loading(force_import=True)

    def test_patch_rebinds_symbols_and_is_idempotent(self):
        from llm_api.torch_compat import patch_safetensors_pread_loading
        patch_safetensors_pread_loading(force_import=True)
        first = self._mu.safe_open
        self.assertTrue(getattr(self._st.safe_open, "_verbal_ws52_wrapped", False))
        self.assertTrue(getattr(first, "_verbal_ws52_wrapped", False))
        self.assertTrue(getattr(self._ml.safe_open, "_verbal_ws52_wrapped", False))
        self.assertTrue(getattr(self._acc.safe_open, "_verbal_ws52_wrapped", False))
        patch_safetensors_pread_loading(force_import=True)
        self.assertIs(self._mu.safe_open, first)

    def test_mmap_and_default_backends_rewritten_to_pread(self):
        from unittest.mock import MagicMock, patch
        fake = MagicMock(return_value="handle")
        with patch.dict(os.environ, {"VERBAL_SAFETENSORS_BACKEND": ""}, clear=False):
            self._install_with_fake(fake)
            self._mu.safe_open("/x.safetensors", framework="pt", device="cpu", backend="mmap")
            self.assertEqual(fake.call_args.kwargs["backend"], "pread")
            self._mu.safe_open("/x.safetensors", framework="pt")
            self.assertEqual(fake.call_args.kwargs["backend"], "pread")
            # Explicit non-mmap backends (e.g. MPS pread) are preserved verbatim
            self._ml.safe_open("/x.safetensors", framework="pt", device="mps", backend="pread")
            self.assertEqual(fake.call_args.kwargs["device"], "mps")
            self.assertEqual(fake.call_args.kwargs["backend"], "pread")

    def test_env_opt_out_restores_mmap(self):
        from unittest.mock import MagicMock, patch
        fake = MagicMock(return_value="handle")
        with patch.dict(os.environ, {"VERBAL_SAFETENSORS_BACKEND": "mmap"}, clear=False):
            self._install_with_fake(fake)
            self._mu.safe_open("/x.safetensors", framework="pt", device="cpu", backend="mmap")
            self.assertEqual(fake.call_args.kwargs["backend"], "mmap")

    def test_falls_back_when_safetensors_rejects_backend_kwarg(self):
        from unittest.mock import patch
        calls = []

        def old_safe_open(*args, **kwargs):
            calls.append(dict(kwargs))
            if "backend" in kwargs:
                raise TypeError("unexpected keyword argument 'backend'")
            return "legacy-handle"

        with patch.dict(os.environ, {"VERBAL_SAFETENSORS_BACKEND": ""}, clear=False):
            self._install_with_fake(old_safe_open)
            result = self._mu.safe_open("/x.safetensors", framework="pt", device="cpu", backend="mmap")
        self.assertEqual(result, "legacy-handle")
        self.assertEqual(calls[0]["backend"], "pread")
        self.assertNotIn("backend", calls[-1])

    def test_real_safetensors_roundtrip_through_patched_symbol(self):
        import tempfile
        import torch
        from safetensors.torch import save_file
        from llm_api.torch_compat import patch_safetensors_pread_loading

        patch_safetensors_pread_loading(force_import=True)
        expected = torch.arange(12, dtype=torch.bfloat16).reshape(3, 4)
        with tempfile.NamedTemporaryFile(suffix=".safetensors") as tf:
            save_file({"layer.weight": expected}, tf.name)
            handle = self._mu.safe_open(tf.name, framework="pt", device="cpu", backend="mmap")
            pointers = {handle}  # transformers stores handles in a set
            loaded = handle.get_slice("layer.weight")[...]
            handle.__exit__(None, None, None)
        self.assertEqual(len(pointers), 1)
        self.assertTrue(torch.equal(loaded, expected))

    def test_load_models_applies_pread_patch_before_from_pretrained(self):
        from unittest.mock import MagicMock, patch
        from llm_api.ai_service import AIService
        from llm_api.diagnostics import HuggingFaceCacheStatus
        from llm_api.models import LocalAIModel, SystemConfiguration

        local_mod = LocalAIModel.objects.create(
            name="Gemma 4 12B",
            hf_model_id="google/gemma-4-12B-it",
            quantization_mode=LocalAIModel.QuantizationMode.NF4,
            compute_dtype="bfloat16",
        )
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = "pytorch"
        cfg.active_local_model = local_mod
        cfg.save()

        service = AIService()
        service.role = "inference"
        fake_model = MagicMock()
        fake_model.named_modules.return_value = []
        fake_tok = MagicMock(pad_token_id=0, eos_token_id=1)
        fake_tok.convert_tokens_to_ids.return_value = 106
        order = []

        def fake_from_pretrained(model_id, **kwargs):
            order.append(("from_pretrained", getattr(self._mu.safe_open, "_verbal_ws52_wrapped", False)))
            return fake_model

        # Unwrap before load_models() to prove load_models() itself re-applies the pread shim
        self._mu.safe_open = getattr(self._mu.safe_open, "_verbal_inner_fn", self._mu.safe_open)
        self.assertFalse(getattr(self._mu.safe_open, "_verbal_ws52_wrapped", False))

        cached_ok = HuggingFaceCacheStatus(
            model_id="google/gemma-4-12B-it", cached_on_disk=True, cache_path="/tmp/x", detail="Cached"
        )
        with patch("torch.cuda.is_available", return_value=False), \
             patch("llm_api.diagnostics.check_hf_model_cached", return_value=cached_ok), \
             patch("transformers.AutoTokenizer.from_pretrained", return_value=fake_tok), \
             patch("transformers.AutoModelForCausalLM.from_pretrained", side_effect=fake_from_pretrained), \
             patch("outlines.models.transformers.Transformers", return_value=MagicMock()):
            service.load_models()

        self.assertEqual(service.load_state, "loaded")
        self.assertEqual(order, [("from_pretrained", True)])


class SystemPromptRoleHandlingTests(TestCase):
    """Verifies /api/llm/generate_response/ emits exactly one system message at index 0 across turns."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        self.user = User.objects.create_user(username="sys_prompt_tester", password="pw")

    def test_single_system_prompt_at_index_zero_and_override_on_followup(self):
        import json
        from django.test import RequestFactory
        from unittest.mock import patch
        from llm_api.api import GenerateIn, generate_response
        from llm_api.models import Conversation

        captured = []

        def fake_generate(messages, **kwargs):
            captured.append([dict(m) for m in messages])
            return ["Acknowledged."]

        fake_request = RequestFactory().post("/api/llm/generate_response/")
        fake_request.auth = self.user
        fake_request.user = self.user

        with patch("llm_api.apps.service_registry.ai_service.generate_response2", side_effect=fake_generate), \
             patch("llm_api.apps.service_registry.ai_service.clean_response", side_effect=lambda s: s), \
             patch("llm_api.apps.service_registry.ai_service.count_conversation_tokens", return_value=42):
            # Turn 1: new conversation with custom system prompt
            resp1 = generate_response(
                fake_request,
                GenerateIn(
                    system_prompt="You are a concise statistician.",
                    user_prompt="Hello turn 1",
                    skip_rag=True,
                ),
            )
            conv_id = json.loads(resp1.content)["conversation_id"] if hasattr(resp1, "content") else resp1["conversation_id"]
            self.assertEqual([m["role"] for m in captured[0]], ["system", "user"])
            self.assertIn("You are a concise statistician.", captured[0][0]["content"])

            # Turn 2: follow-up without override preserves root system prompt without duplicating it
            generate_response(
                fake_request,
                GenerateIn(
                    conversation_id=str(conv_id),
                    user_prompt="Hello turn 2",
                    skip_rag=True,
                ),
            )
            roles_turn2 = [m["role"] for m in captured[1]]
            self.assertEqual(roles_turn2.count("system"), 1)
            self.assertEqual(roles_turn2[0], "system")
            self.assertEqual(roles_turn2, ["system", "user", "assistant", "user"])
            # Uncertainty directive is not duplicated across turns
            self.assertEqual(
                captured[1][0]["content"].count("explicitly ask the user if they would like you to search"),
                1,
            )

            # Turn 3: explicit system_prompt override replaces messages[0] cleanly
            generate_response(
                fake_request,
                GenerateIn(
                    conversation_id=str(conv_id),
                    system_prompt="You are now a critical reviewer.",
                    user_prompt="Critique our discussion",
                    skip_rag=True,
                ),
            )
            roles_turn3 = [m["role"] for m in captured[2]]
            self.assertEqual(roles_turn3.count("system"), 1)
            self.assertEqual(roles_turn3[0], "system")
            self.assertIn("You are now a critical reviewer.", captured[2][0]["content"])
            self.assertNotIn("concise statistician", captured[2][0]["content"])
            self.assertTrue(Conversation.objects.filter(id=conv_id).exists())


class TestWS53StreamingAndCancellation(TestCase):
    """WS53: Verifies OpenAI SSE streaming, delta flushing, and mid-generation cancellation."""

    def test_event_stopping_criteria_halts_when_set(self):
        import threading
        from llm_api.ai_service import _EventStoppingCriteria

        ev = threading.Event()
        criteria = _EventStoppingCriteria(ev)
        self.assertFalse(criteria(None, None))
        ev.set()
        self.assertTrue(criteria(None, None))

    def test_openai_chat_completions_stream_returns_sse_deltas(self):
        from unittest.mock import patch
        from django.test import RequestFactory
        from llm_api.api import OpenAIChatCompletionIn, OpenAIChatMessage, openai_chat_completions

        rf = RequestFactory()
        req = rf.post("/api/llm/v1/chat/completions")
        payload = OpenAIChatCompletionIn(
            model="local-model",
            messages=[OpenAIChatMessage(role="user", content="Hi")],
            stream=True,
        )

        with patch("llm_api.api.service_registry") as mock_reg:
            mock_reg.ai_service.model_id = "test-hf-model"
            mock_reg._ai_service = mock_reg.ai_service
            mock_reg.ai_service.stream_local_response.return_value = iter(["Hello", " world", "!"])
            resp = openai_chat_completions(req, payload)
            self.assertEqual(resp["Content-Type"], "text/event-stream")
            self.assertEqual(resp["X-Accel-Buffering"], "no")
            body = b"".join(resp.streaming_content).decode("utf-8")

        self.assertIn('"delta": {"content": "Hello"}', body)
        self.assertIn('"delta": {"content": " world"}', body)
        self.assertIn('"delta": {"content": "!"}', body)
        self.assertIn("data: [DONE]", body)

    def test_consume_openai_stream_request_emits_chunks_and_cancels_midstream(self):
        from unittest.mock import MagicMock, patch
        from llm_api.ai_service import AIService, GenerationCancelledError

        svc = AIService.__new__(AIService)
        svc.role = "worker"

        # 1. Normal SSE stream
        sse_lines = [
            'data: {"model":"test-m","choices":[{"delta":{"content":"Part 1 "}}]}',
            'data: {"model":"test-m","choices":[{"delta":{"content":"Part 2"}}]}',
            "data: [DONE]",
        ]
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "text/event-stream"}
        mock_resp.iter_lines.return_value = iter(sse_lines)

        chunks = []
        with patch("llm_api.ai_service.requests.post", return_value=mock_resp), patch("llm_api.ai_service.time.sleep"):
            text, usage, model_name = svc._consume_openai_stream_request(
                api_url="http://127.0.0.1:8001/api/llm/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                payload={"stream": True},
                timeout=30,
                target_model="local-model",
                on_chunk=chunks.append,
                should_cancel=lambda: False,
                return_usage=True,
            )
        self.assertEqual(text, "Part 1 Part 2")
        self.assertEqual(chunks, ["Part 1 ", "Part 2"])
        self.assertEqual(model_name, "test-m")
        mock_resp.close.assert_called_once()

        # 2. Mid-stream cancellation closes response and preserves partial_text
        mock_resp2 = MagicMock()
        mock_resp2.headers = {"Content-Type": "text/event-stream"}
        mock_resp2.iter_lines.return_value = iter([
            'data: {"choices":[{"delta":{"content":"First half "}}]}',
            'data: {"choices":[{"delta":{"content":"Second half"}}]}',
        ])
        seen = []
        cancel_after_first = lambda: len(seen) >= 1

        with patch("llm_api.ai_service.requests.post", return_value=mock_resp2):
            with self.assertRaises(GenerationCancelledError) as ctx:
                svc._consume_openai_stream_request(
                    api_url="http://127.0.0.1:8001/api/llm/v1/chat/completions",
                    headers={"Content-Type": "application/json"},
                    payload={"stream": True},
                    timeout=30,
                    target_model="local-model",
                    on_chunk=seen.append,
                    should_cancel=cancel_after_first,
                )
        self.assertEqual(ctx.exception.partial_text, "First half ")
        mock_resp2.close.assert_called_once()

    def test_task_generate_response_flushes_deltas_and_handles_cancellation(self):
        from unittest.mock import patch
        from django.test import override_settings
        from llm_api.ai_service import GenerationCancelledError
        from llm_api.models import PromptResponseLog
        from llm_api.tasks import get_partial_generation_key, task_generate_response
        from verbal_tasks.postgres_events import get_runtime_flag

        log = PromptResponseLog.objects.create(
            user_prompt="Write a long essay",
            generated_response="",
            input_tokens=12,
        )
        run_id = "ws53-test-run-cancel"
        published = []

        def fake_generate(*args, on_chunk=None, should_cancel=None, **kwargs):
            on_chunk("Opening paragraph. ")
            on_chunk("Second sentence.")
            raise GenerationCancelledError(partial_text="Opening paragraph. Second sentence.")

        with override_settings(LLM_STREAM_FLUSH_INTERVAL_SECONDS=0.0):
            with patch("llm_api.apps.service_registry") as mock_reg, patch(
                "verbal_tasks.postgres_events.publish_pg_event",
                side_effect=lambda ch, ev, data: published.append((ch, ev, data)) or True,
            ):
                mock_reg.ai_service.generate_response2.side_effect = fake_generate
                mock_reg.ai_service.clean_response.side_effect = lambda s: s.strip()
                mock_reg.ai_service.count_conversation_tokens.return_value = 7

                result = task_generate_response.func(
                    messages=[{"role": "user", "content": "Write a long essay"}],
                    max_new_tokens=500,
                    user_id=None,
                    run_id=run_id,
                    log_id=str(log.id),
                )

        self.assertEqual(result["status"], "cancelled")
        log.refresh_from_db()
        self.assertIn("Opening paragraph. Second sentence.", log.generated_response)
        self.assertIn("*[Stopped by user]*", log.generated_response)
        # Partial events were flushed with deltas, followed by terminal cancelled event
        event_types = [ev for _, ev, _ in published]
        self.assertIn("partial", event_types)
        self.assertEqual(event_types[-1], "cancelled")
        # Partial snapshot flag is cleaned up in finally
        self.assertIsNone(get_runtime_flag(get_partial_generation_key(run_id)))


class WS54WorkspaceArtifactTests(TestCase):
    """
    Tests for WS54 Phase 3: WorkspaceArtifact indexing, PostgreSQL text mirroring,
    path-traversal protection, HMAC inter-node auth, best-effort binary mirroring,
    offline degradation, and HTTP endpoints.
    """

    def setUp(self):
        import tempfile
        from unittest.mock import MagicMock, patch
        from django.contrib.auth.models import User
        from llm_api.models import Conversation, WorkspaceArtifact
        from verbal_tasks.models import ComputeNode, ComputeNodeStatus

        self._patch = patch
        self._MagicMock = MagicMock

        self._tmp = tempfile.TemporaryDirectory()
        self.user = User.objects.create_user(username="ws54_artifact_tester", password="pw")
        self.conv = Conversation.objects.create(user=self.user, title="Artifact Federation Test")
        self.workspace_dir = os.path.join(self._tmp.name, str(self.conv.id))
        os.makedirs(self.workspace_dir, exist_ok=True)

        self.principal = ComputeNode.objects.create(
            node_id="j3455",
            hostname="j3455.local",
            is_principal=True,
            status=ComputeNodeStatus.ONLINE,
            api_base_url="http://j3455.local:8000",
        )
        self.laptop = ComputeNode.objects.create(
            node_id="rtx5000",
            hostname="rtx5000.local",
            is_principal=False,
            status=ComputeNodeStatus.ONLINE,
            api_base_url="http://rtx5000.local:8000",
        )
        WorkspaceArtifact.objects.all().delete()

    def tearDown(self):
        self._tmp.cleanup()

    def test_path_traversal_and_hmac_verification(self):
        import time
        from llm_api.artifacts import (
            resolve_safe_artifact_path,
            sign_cluster_request,
            verify_cluster_request,
        )

        with self._patch.object(type(self.conv), "get_workspace_dir", return_value=self.workspace_dir):
            with self.assertRaises(ValueError):
                resolve_safe_artifact_path(self.conv, "../escape.txt")
            with self.assertRaises(ValueError):
                resolve_safe_artifact_path(self.conv, "/etc/passwd")
            safe = resolve_safe_artifact_path(self.conv, "renders/shot_01.png")
            self.assertTrue(safe.startswith(self.workspace_dir))

        now = int(time.time())
        headers = sign_cluster_request("GET", "/api/llm/node/artifacts/abc/", timestamp=now)
        self.assertTrue(verify_cluster_request("GET", "/api/llm/node/artifacts/abc/", headers, now=now + 5))
        # Tampered path fails
        self.assertFalse(verify_cluster_request("GET", "/api/llm/node/artifacts/other/", headers, now=now + 5))
        # Expired timestamp (> 300s) fails
        self.assertFalse(verify_cluster_request("GET", "/api/llm/node/artifacts/abc/", headers, now=now + 600))

    def test_text_artifact_mirrors_to_postgres_and_survives_offline_node(self):
        from llm_api.artifacts import register_workspace_artifact, resolve_artifact_bytes
        from verbal_tasks.models import ComputeNodeStatus

        note_path = os.path.join(self.workspace_dir, "report.md")
        with open(note_path, "w", encoding="utf-8") as f:
            f.write("# Findings\nMirrored safely in Postgres.")

        with self._patch.object(type(self.conv), "get_workspace_dir", return_value=self.workspace_dir):
            art = register_workspace_artifact(
                self.conv,
                "report.md",
                origin_node=self.laptop,
                pack_slug="study_design",
            )
            self.assertEqual(art.artifact_kind, "TEXT")
            self.assertIn("Mirrored safely in Postgres.", art.text_content)

            # Remove local file and mark laptop offline -> still resolves from PostgreSQL text mirror!
            os.remove(note_path)
            self.laptop.status = ComputeNodeStatus.OFFLINE
            self.laptop.save(update_fields=["status"])

            data, source, status = resolve_artifact_bytes(art)
            self.assertEqual(source, "db_text_mirror")
            self.assertEqual(status, "ok")
            self.assertIn(b"Mirrored safely in Postgres.", data)

    def test_binary_artifact_mirror_proxy_and_offline_degradation(self):
        from llm_api.artifacts import (
            mirror_artifact_to_principal,
            register_workspace_artifact,
            resolve_artifact_bytes,
        )
        from verbal_tasks.models import ComputeNodeStatus

        mesh_bytes = b"glTF\x02\x00\x00\x00fake-binary-mesh"
        mesh_path = os.path.join(self.workspace_dir, "castle.glb")
        with open(mesh_path, "wb") as f:
            f.write(mesh_bytes)

        with self._patch.object(type(self.conv), "get_workspace_dir", return_value=self.workspace_dir):
            art = register_workspace_artifact(
                self.conv,
                "castle.glb",
                origin_node=self.laptop,
                pack_slug="creative_work",
            )
            self.assertEqual(art.artifact_kind, "MESH_3D")
            self.assertEqual(art.text_content, "")
            self.assertFalse(art.mirrored_on_principal)

            # Best-effort mirror to principal succeeds with signed PUT
            put_calls = []

            def fake_put(url, data=None, headers=None, timeout=None):
                put_calls.append((url, data, headers))
                resp = self._MagicMock()
                resp.raise_for_status = self._MagicMock()
                return resp

            self.assertTrue(mirror_artifact_to_principal(art, http_put=fake_put))
            self.assertEqual(len(put_calls), 1)
            self.assertIn("X-Reason-Signature", put_calls[0][2])
            art.refresh_from_db()
            self.assertTrue(art.mirrored_on_principal)

            # Simulate viewing from another web node: remove local file, mark unmirrored & laptop offline -> offline
            os.remove(mesh_path)
            art.mirrored_on_principal = False
            art.save(update_fields=["mirrored_on_principal"])
            self.laptop.status = ComputeNodeStatus.OFFLINE
            self.laptop.save(update_fields=["status"])

            data, source, detail = resolve_artifact_bytes(art)
            self.assertIsNone(data)
            self.assertEqual(source, "offline")
            self.assertIn("rtx5000", detail)

            # Bring laptop back ONLINE -> live proxy fetch succeeds
            self.laptop.status = ComputeNodeStatus.ONLINE
            self.laptop.save(update_fields=["status"])

            def fake_get(url, headers=None, timeout=None):
                resp = self._MagicMock()
                resp.content = mesh_bytes
                resp.raise_for_status = self._MagicMock()
                return resp

            data_2, source_2, status_2 = resolve_artifact_bytes(art, http_get=fake_get)
            self.assertEqual(source_2, "origin_proxy")
            self.assertEqual(status_2, "ok")
            self.assertEqual(data_2, mesh_bytes)

    def test_artifact_http_endpoints_auth_mirror_and_session_listing(self):
        import hashlib
        from llm_api.artifacts import register_workspace_artifact, sign_cluster_request
        from verbal_tasks.models import ComputeNodeStatus

        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-content"
        png_path = os.path.join(self.workspace_dir, "scene.png")
        with open(png_path, "wb") as f:
            f.write(png_bytes)

        with self._patch.object(type(self.conv), "get_workspace_dir", return_value=self.workspace_dir):
            art = register_workspace_artifact(
                self.conv,
                "scene.png",
                origin_node=self.laptop,
                pack_slug="creative_work",
            )

            node_url = f"/api/llm/node/artifacts/{art.id}/"
            # Unsigned inter-node request is rejected (403)
            resp_unauth = self.client.get(node_url)
            self.assertEqual(resp_unauth.status_code, 403)

            # Signed inter-node request returns the bytes
            sig_headers = sign_cluster_request("GET", node_url)
            resp_ok = self.client.get(
                node_url,
                HTTP_X_REASON_TIMESTAMP=sig_headers["X-Reason-Timestamp"],
                HTTP_X_REASON_SIGNATURE=sig_headers["X-Reason-Signature"],
            )
            self.assertEqual(resp_ok.status_code, 200)
            self.assertEqual(resp_ok.content, png_bytes)

            # Mirror receiver writes bytes and marks mirrored_on_principal=True
            os.remove(png_path)
            mirror_url = f"/api/llm/node/artifacts/{art.id}/mirror/"
            mirror_headers = sign_cluster_request("PUT", mirror_url)
            resp_mirror = self.client.put(
                mirror_url,
                data=png_bytes,
                content_type="image/png",
                HTTP_X_REASON_TIMESTAMP=mirror_headers["X-Reason-Timestamp"],
                HTTP_X_REASON_SIGNATURE=mirror_headers["X-Reason-Signature"],
                HTTP_X_ARTIFACT_SHA256=hashlib.sha256(png_bytes).hexdigest(),
            )
            self.assertEqual(resp_mirror.status_code, 200)
            art.refresh_from_db()
            self.assertTrue(art.mirrored_on_principal)
            self.assertTrue(os.path.isfile(png_path))

            # Session listing returns all artifacts with availability
            list_resp = self.client.get(f"/api/llm/conversations/{self.conv.id}/artifacts/")
            self.assertEqual(list_resp.status_code, 200)
            payload = list_resp.json()
            self.assertEqual(len(payload["artifacts"]), 1)
            self.assertEqual(payload["artifacts"][0]["relative_path"], "scene.png")

            # Offline unmirrored content returns clean 503 JSON
            os.remove(png_path)
            art.mirrored_on_principal = False
            art.save(update_fields=["mirrored_on_principal"])
            self.laptop.status = ComputeNodeStatus.OFFLINE
            self.laptop.save(update_fields=["status"])

            off_resp = self.client.get(f"/api/llm/artifacts/{art.id}/content/")
            self.assertEqual(off_resp.status_code, 503)
            self.assertEqual(off_resp.json()["status"], "offline")





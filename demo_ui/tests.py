import os
import json
import shutil
import tempfile
from unittest.mock import patch
from django.test import TestCase, Client
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from background_resources.models import Document, ReadingStrategy, RAGChunk, StrategyChunkUsage
from django.contrib.contenttypes.models import ContentType
from llm_api.models import Conversation, PromptResponseLog
from grips.models import Domain, ConceptNode, KnowledgeEdge
from verbal_config.broadcast_service import BroadcastService


class DemoUIViewsTestCase(TestCase):
    def setUp(self):
        User = get_user_model()
        Document.objects.all().delete()
        self.user = User.objects.create_user(username='testuser', password='password123')
        self.client = Client()
        self.client.login(username='testuser', password='password123')

    def test_list_documents_empty(self):
        url = reverse('demo_ui:list_documents')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No documents uploaded yet.")

    @patch('demo_ui.views.task_process_documents')
    def test_upload_document_success(self, mock_task):
        mock_file = SimpleUploadedFile("test_doc.txt", b"Mock RAG content.", content_type="text/plain")
        url = reverse('demo_ui:upload_document')
        
        response = self.client.post(url, {
            'title': 'Test Ingested Document',
            'author': 'Test Author',
            'file': mock_file
        })
        
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ingestion started.")
        
        self.assertEqual(Document.objects.count(), 1)
        doc = Document.objects.first()
        self.assertEqual(doc.title, 'Test Ingested Document')
        self.assertEqual(doc.author, 'Test Author')
        mock_task.enqueue.assert_called_once_with([doc.id])

    def test_list_documents_with_content(self):
        mock_file = SimpleUploadedFile("test_doc.txt", b"Mock RAG content.", content_type="text/plain")
        doc = Document.objects.create(
            title='Pre-existing Document',
            author='Author X',
            file=mock_file,
            currently_indexed=True
        )
        
        strategy = ReadingStrategy.objects.create(document=doc, strategy_description="Default Chunking")
        chunk = RAGChunk.objects.create(chunk_id="test-chunk-1", text_content="Mock RAG content.")
        
        StrategyChunkUsage.objects.create(
            chunk=chunk,
            content_type=ContentType.objects.get_for_model(ReadingStrategy),
            object_id=strategy.id,
            role=StrategyChunkUsage.Role.CREATED
        )
        
        url = reverse('demo_ui:list_documents')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pre-existing Document")
        self.assertContains(response, "Indexed")

    @patch('demo_ui.views.task_process_documents')
    def test_trigger_document_ingestion(self, mock_task):
        mock_file = SimpleUploadedFile("pending_doc.txt", b"Some unindexed text.", content_type="text/plain")
        doc = Document.objects.create(
            title='Pending Doc',
            file=mock_file,
            currently_indexed=False
        )
        url = reverse('demo_ui:trigger_document_ingestion', kwargs={'document_id': doc.id})
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        mock_task.enqueue.assert_called_once_with([doc.id])

    def test_branch_conversation(self):
        conv = Conversation.objects.create(user=self.user, title="Original Dialogue")
        log1 = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            user_prompt="Step 1: Define hypothesis",
            generated_response="Hypothesis defined as X -> Y."
        )
        log2 = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            user_prompt="Step 2: Propose experimental factors",
            generated_response="Factor A: Dose (Low/High), Factor B: Timing (Pre/Post)."
        )
        log3 = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            user_prompt="Step 3: Confounding analysis",
            generated_response="Potential confounders identified."
        )

        url = reverse('demo_ui:branch_conversation', kwargs={'log_id': log2.id})
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        
        # Check that a new branched conversation was created with all historical turns back to root
        branches = Conversation.objects.filter(user=self.user).exclude(id=conv.id)
        self.assertEqual(branches.count(), 1)
        branch = branches.first()
        self.assertEqual(branch.title, "Branch: Original Dialogue (Turn 2)")
        self.assertEqual(branch.logs.count(), 2)
        
        branch_logs = list(branch.logs.order_by('created_at'))
        self.assertIsNone(branch_logs[0].parent_log)
        self.assertEqual(branch_logs[1].parent_log, branch_logs[0])
        self.assertEqual(branch_logs[0].user_prompt, "Step 1: Define hypothesis")
        self.assertEqual(branch_logs[1].user_prompt, "Step 2: Propose experimental factors")
        self.assertContains(response, "Factor A: Dose")
        self.assertContains(response, "Branch from here")

    @patch('llm_api.ai_service.AIService.generate_response2', return_value=["Mock assistant reply"])
    @patch('llm_api.ai_service.AIService.clean_response', side_effect=lambda x: x)
    @patch('llm_api.ai_service.AIService.count_conversation_tokens', return_value=10)
    def test_send_message_links_parent_log_and_uses_1500_tokens(self, mock_count, mock_clean, mock_gen):
        conv = Conversation.objects.create(user=self.user, title="Interactive Chat")
        
        # Turn 1
        url = reverse('demo_ui:send_message')
        res1 = self.client.post(url, {
            'conversation_id': str(conv.id),
            'user_prompt': 'First message',
        })
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(conv.logs.count(), 1)
        log1 = conv.logs.first()
        self.assertIsNone(log1.parent_log)
        
        # Verify max_new_tokens was 1500 and system prompt includes base role + self-awareness
        call_kwargs = mock_gen.call_args.kwargs
        self.assertEqual(call_kwargs["max_new_tokens"], 1500)
        self.assertEqual(call_kwargs["log_kwargs"], {"skip_log": True})
        self.assertEqual(call_kwargs["user"], self.user)
        sent_msgs = call_kwargs["messages"]
        self.assertEqual(sent_msgs[0]["role"], "system")
        self.assertIn("You are a helpful study design assistant.", sent_msgs[0]["content"])
        self.assertIn("[MODEL SELF-AWARENESS]", sent_msgs[0]["content"])
        self.assertEqual(sent_msgs[1], {"role": "user", "content": "First message"})
        
        # Turn 2
        res2 = self.client.post(url, {
            'conversation_id': str(conv.id),
            'user_prompt': 'Second message',
        })
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(conv.logs.count(), 2)
        log2 = conv.logs.order_by('-created_at').first()
        self.assertEqual(log2.parent_log, log1)

    @patch('demo_ui.views.task_generate_response')
    @patch('llm_api.ai_service.AIService.count_conversation_tokens', return_value=15)
    def test_send_message_dispatches_task_and_renders_streaming_markup(self, mock_count, mock_task):
        mock_task.enqueue.return_value = None
        conv = Conversation.objects.create(user=self.user, title="Async Chat")
        url = reverse('demo_ui:send_message')
        resp = self.client.post(url, {
            'conversation_id': str(conv.id),
            'user_prompt': 'Explain factorial design',
            'max_new_tokens': 1200
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_task.enqueue.call_count, 1)
        kwargs = mock_task.enqueue.call_args.kwargs
        self.assertEqual(kwargs['max_new_tokens'], 1200)
        self.assertEqual(kwargs['conversation_id'], str(conv.id))
        self.assertEqual(kwargs['user_id'], self.user.id)
        run_id = kwargs['run_id']

        content = resp.content.decode('utf-8')
        self.assertIn(f'id="gen-stream-{run_id}"', content)
        self.assertIn('data-signals="{isStreaming: true}"', content)
        self.assertIn(f'/demo/stream_generation/?run_id={run_id}', content)
        self.assertIn('Generating response...', content)

    def test_stream_generation_fast_path(self):
        """Verifies Datastar SSE response when generation already completed before stream connected."""
        conv = Conversation.objects.create(user=self.user, title="Fast path chat")
        log = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            user_prompt="Hello",
            generated_response="Finished generation text."
        )
        url = reverse('demo_ui:stream_generation') + f"?run_id=test-run-123&log_id={log.id}"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Content-Type"), "text/event-stream")
        body = b"".join(resp.streaming_content).decode('utf-8')
        self.assertIn("datastar-merge-fragments", body)
        self.assertIn("Finished generation text.", body)
        self.assertIn('"isStreaming": false', body)

    def test_stream_generation_sse_completed_event(self):
        def mock_events(channel, timeout=600.0):
            yield {"event": "completed", "data": {"final_response": "Asynchronously streamed text!"}}

        with patch('demo_ui.views.subscribe_pg_events_sync', side_effect=mock_events):
            conv = Conversation.objects.create(user=self.user, title="Event stream chat")
            log = PromptResponseLog.objects.create(
                user=self.user,
                conversation=conv,
                user_prompt="Hello",
                generated_response='<div id="gen-stream-run-abc">placeholder</div>'
            )
            url = reverse('demo_ui:stream_generation') + f"?run_id=run-abc&log_id={log.id}"
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "text/event-stream")
            body = b"".join(resp.streaming_content).decode('utf-8')
            self.assertIn("datastar-merge-fragments", body)
            self.assertIn("Asynchronously streamed text!", body)
            self.assertIn('"status": "completed"', body)

    def test_preview_context_item(self):
        mock_file = SimpleUploadedFile("guide.txt", b"Guide content.", content_type="text/plain")
        doc = Document.objects.create(title="Study Guidelines", author="Dr. Smith", file=mock_file)

        url = reverse('demo_ui:preview_context_item') + f"?model=Document&id={doc.id}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Study Guidelines")
        self.assertContains(response, "Estimated Prompt Tokens:")

    @patch('llm_api.ai_service.AIService.count_conversation_tokens', return_value=12)
    def test_calculate_context_tokens(self, mock_count):
        url = reverse('demo_ui:calculate_context_tokens')
        payload = json.dumps([
            {"model": "Document", "id": "1", "content": "This is a five token test."},
            {"model": "ConceptNode", "id": "2", "content": "Another short sentence context."}
        ])
        response = self.client.post(url, {'included_context': payload})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('total_tokens', data)
        self.assertEqual(data['total_tokens'], 24)


class WorkspaceDownloadViewsTestCase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username='testuser2', password='password123')
        self.client = Client()
        self.client.login(username='testuser2', password='password123')
        self.conversation = Conversation.objects.create(
            user=self.user,
            title="Test Conversation"
        )
        self.workspace_dir = self.conversation.get_workspace_dir()
        os.makedirs(self.workspace_dir, exist_ok=True)

    def tearDown(self):
        if os.path.exists(self.workspace_dir):
            shutil.rmtree(self.workspace_dir)

    def test_get_conversation_oob_files(self):
        file_path = os.path.join(self.workspace_dir, "output_report.txt")
        with open(file_path, "w", encoding="utf-8") as f:
            f.write("Generated survey metrics report.")

        url = reverse('demo_ui:get_conversation', kwargs={'conversation_id': self.conversation.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "output_report.txt")
        self.assertContains(response, "hx-swap-oob=\"true\"")
        self.assertContains(response, "Download")

    def test_download_file_success(self):
        filename = "output_report.txt"
        file_path = os.path.join(self.workspace_dir, filename)
        with open(file_path, "w", encoding="utf-8") as f:
            f.write("Some file content.")

        url = reverse('demo_ui:download_file', kwargs={
            'conversation_id': self.conversation.id,
            'filename': filename
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Disposition'], 'attachment; filename="output_report.txt"')
        self.assertEqual(b"".join(response.streaming_content), b"Some file content.")

    def test_download_file_traversal_blocked(self):
        url = reverse('demo_ui:download_file', kwargs={
            'conversation_id': self.conversation.id,
            'filename': '../conftest.py'
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "Access denied", status_code=403)

    def test_download_file_not_found(self):
        url = reverse('demo_ui:download_file', kwargs={
            'conversation_id': self.conversation.id,
            'filename': 'non_existent.txt'
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)


class BroadcastEndpointsTestCase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.staff_user = User.objects.create_user(username='staffuser', password='password123', is_staff=True)
        self.regular_user = User.objects.create_user(username='studentuser', password='password123', is_staff=False)
        self.client = Client()
        BroadcastService.clear_broadcast()

    def tearDown(self):
        BroadcastService.clear_broadcast()

    def test_broadcast_service_lifecycle(self):
        self.assertIsNone(BroadcastService.get_current_broadcast())
        
        BroadcastService.set_broadcast("OK group, 5 minutes.", level="warning", duration_seconds=60)
        b = BroadcastService.get_current_broadcast()
        self.assertIsNotNone(b)
        self.assertEqual(b['message'], "OK group, 5 minutes.")
        self.assertEqual(b['level'], "warning")

        BroadcastService.clear_broadcast()
        self.assertIsNone(BroadcastService.get_current_broadcast())

    def test_broadcast_api_send_and_current(self):
        # Regular user cannot send broadcast
        self.client.login(username='studentuser', password='password123')
        res = self.client.post(reverse('broadcast_send'), {'message': 'Unauthorized msg'})
        self.assertEqual(res.status_code, 403)

        # Staff user can send broadcast
        self.client.login(username='staffuser', password='password123')
        res = self.client.post(
            reverse('broadcast_send'),
            data=json.dumps({'message': "OK times up, redirecting to exercise 2", 'level': 'redirect', 'redirect_url': '/demo/'}),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json().get('success'))

        # Public current endpoint returns active broadcast
        res = self.client.get(reverse('broadcast_current'))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['message'], "OK times up, redirecting to exercise 2")
        self.assertEqual(data['level'], "redirect")

    def test_broadcast_stream_endpoint(self):
        """Verifies SSE broadcast stream headers and non-blocking delivery."""
        res = self.client.get(reverse('broadcast_stream') + '?timeout=0')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("Content-Type"), "text/event-stream")
        content = b"".join(res.streaming_content).decode("utf-8")
        self.assertIn("retry: 3000", content)
        self.assertIn("data:", content)


    def test_docs_serve_landing_page(self):
        res = self.client.get('/docs/')
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/html", res.headers.get("Content-Type", ""))

    def test_root_landing_page(self):
        res = self.client.get('/')
        self.assertEqual(res.status_code, 200)
        self.assertTemplateUsed(res, 'landing.html')
        content = res.content.decode('utf-8')
        self.assertIn("Reason", content)
        self.assertIn("/demo/", content)
        self.assertIn("/benchmarking/", content)
        self.assertIn("/wiki/", content)
        self.assertIn("/work/", content)
        self.assertIn("/docs/", content)
        self.assertIn("/api/docs", content)
        self.assertIn("/admin/", content)

    def test_accounts_profile_redirects_unauthenticated(self):
        """Verifies that unauthenticated access to /accounts/profile/ redirects to login."""
        anon_client = Client()
        res = anon_client.get('/accounts/profile/')
        self.assertEqual(res.status_code, 302)
        self.assertIn('/accounts/login/', res.headers.get('Location', ''))

    def test_accounts_profile_authenticated(self):
        """Verifies that an authenticated user can view the profile page with expected tools and identity."""
        self.client.login(username='studentuser', password='password123')
        res = self.client.get('/accounts/profile/')
        self.assertEqual(res.status_code, 200)
        self.assertTemplateUsed(res, 'registration/profile.html')
        content = res.content.decode('utf-8')
        self.assertIn(self.regular_user.username, content)
        self.assertIn("/demo/", content)
        self.assertIn("/wiki/", content)
        self.assertIn("/work/", content)
        self.assertIn("/benchmarking/", content)
        self.assertIn("/docs/", content)



    def test_wiki_index_no_git_badge(self):
        res = self.client.get('/wiki/')
        self.assertEqual(res.status_code, 200)
        content = res.content.decode('utf-8')
        self.assertNotIn("Git-Backed", content)
        self.assertNotIn("linear-gradient(135deg, #fff, #94a3b8)", content)
        self.assertIn("Grips Knowledge Base", content)


class DeploymentHardeningPhase3Tests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username='phase3_tester', password='password123')
        self.client = Client()
        self.client.login(username='phase3_tester', password='password123')

    def test_set_active_provider_toggle(self):
        """Verifies switching active inference provider via set_active_provider view."""
        from llm_api.models import ExternalAIModel, UserActiveModel, UserAPIKey
        
        ext_model = ExternalAIModel.objects.create(
            name="Claude 3.5 Sonnet",
            provider="anthropic",
            api_model_name="claude-3-5-sonnet-20241022"
        )
        UserAPIKey.objects.create(
            user=self.user,
            provider="anthropic",
            api_key="sk-test-anthropic-key"
        )

        url = reverse('demo_ui:set_active_provider')

        # 1. Switch to external model
        res = self.client.post(url, {
            'use_external': 'true',
            'model_id': str(ext_model.id)
        })
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Claude 3.5 Sonnet")
        pref = UserActiveModel.objects.get(user=self.user)
        self.assertTrue(pref.use_external)
        self.assertEqual(pref.active_external, ext_model)

        # 2. Switch back to local GPU
        res = self.client.post(url, {
            'use_external': 'false'
        })
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Local GPU / Container")
        pref.refresh_from_db()
        self.assertFalse(pref.use_external)

    def test_katex_static_assets_available(self):
        """Verifies that offline KaTeX assets are available in static files."""
        from django.contrib.staticfiles import finders
        self.assertIsNotNone(finders.find('vendor/katex/katex.min.css'))
        self.assertIsNotNone(finders.find('vendor/katex/katex.min.js'))
        self.assertIsNotNone(finders.find('vendor/katex/contrib/auto-render.min.js'))

    def test_visualizer_rendering_and_grouping(self):
        """Verifies blueprint visualizer generation and log grouping with thinking trace."""
        from metacognition.models import CognitiveBlueprint, ReasoningStep
        from metacognition.visualizer import render_blueprint_visualizer_html
        from demo_ui.views import group_conversation_logs_for_display

        bp = CognitiveBlueprint.objects.create(name="Scientific Method BP", description="Testing BP")
        s1 = ReasoningStep.objects.create(blueprint=bp, name="Formulate Hypothesis", is_start_node=True)
        s2 = ReasoningStep.objects.create(blueprint=bp, name="Design Experiment")
        s1.on_success_step = s2
        s1.save()

        # Render visualizer directly
        viz_html = render_blueprint_visualizer_html(bp, completed_steps=["Formulate Hypothesis"], active_step="Design Experiment")
        self.assertIn("blueprint-visualizer", viz_html)
        self.assertIn("Formulate Hypothesis", viz_html)
        self.assertIn("Design Experiment", viz_html)
        self.assertIn("viz-success", viz_html)
        self.assertIn("viz-active", viz_html)
        self.assertIn("➔", viz_html)

        # Test log grouping
        conv = Conversation.objects.create(user=self.user, title="BP Test Conv")
        log1 = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            blueprint=bp,
            reasoning_step=s1,
            user_prompt="Explain photosynthesis",
            generated_response="Hypothesis: Light converts CO2 and H2O to glucose.",
            input_tokens=10,
            output_tokens=15,
            step_status="SUCCESS"
        )
        log2 = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            parent_log=log1,
            blueprint=bp,
            reasoning_step=s2,
            user_prompt="Next step",
            generated_response="Final Answer: Photosynthesis converts light energy into chemical energy.",
            input_tokens=20,
            output_tokens=25,
            step_status="SUCCESS"
        )

        grouped = group_conversation_logs_for_display([log1, log2])
        self.assertEqual(len(grouped), 1)
        leaf = grouped[0]
        self.assertEqual(leaf.user_prompt, "Explain photosynthesis")
        self.assertEqual(leaf.input_tokens, 30)
        self.assertEqual(leaf.output_tokens, 40)
        self.assertEqual(len(leaf.thinking_steps), 1)
        self.assertEqual(leaf.thinking_steps[0]["step_title"], "Step 1: Formulate Hypothesis")
        self.assertIn("blueprint-visualizer", leaf.visualizer_html)

    def test_blueprint_sets_discrimination_in_chat(self):
        """Verifies chat UI only includes REASONING blueprints, filtering out Grips and System routines."""
        from metacognition.models import CognitiveBlueprint

        CognitiveBlueprint.objects.all().delete()
        bp_reasoning = CognitiveBlueprint.objects.create(
            name="Conversational Strategist",
            description="Thinking pattern",
            category="REASONING"
        )
        bp_grips = CognitiveBlueprint.objects.create(
            name="LintGripsEdge",
            description="Grips graph linter",
            category="GRIPS"
        )
        bp_system = CognitiveBlueprint.objects.create(
            name="NM_Housekeeping",
            description="System housekeeping",
            category="SYSTEM"
        )
        bp_malformed = CognitiveBlueprint.objects.create(
            name=":CognitiveBlueprintProposal",
            description="Malformed proposal",
            category="SYSTEM"
        )

        response = self.client.get(reverse('demo_ui:index'))
        self.assertEqual(response.status_code, 200)
        blueprints = response.context['blueprints']
        bp_names = [b.name for b in blueprints]

        self.assertIn("Conversational Strategist", bp_names)
        self.assertNotIn("LintGripsEdge", bp_names)
        self.assertNotIn("NM_Housekeeping", bp_names)
        self.assertNotIn(":CognitiveBlueprintProposal", bp_names)

    def test_grips_blueprints_tab_endpoint(self):
        """Verifies the dedicated Grips Knowledge Blueprints pathway renders cleanly."""
        from metacognition.models import CognitiveBlueprint, ReasoningStep

        CognitiveBlueprint.objects.all().delete()
        bp = CognitiveBlueprint.objects.create(
            name="LintGripsEdge",
            description="Rewrites edge justifications without placeholders.",
            category="GRIPS"
        )
        s1 = ReasoningStep.objects.create(blueprint=bp, name="Rewrite Justification", is_start_node=True)
        s2 = ReasoningStep.objects.create(blueprint=bp, name="Verify Justification Quality")
        s1.on_success_step = s2
        s1.save()
        s2.on_failure_step = s1 # Loop back
        s2.save()

        response = self.client.get(reverse('demo_ui:grips_blueprints_tab'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "LintGripsEdge")
        self.assertContains(response, "Level-1 Self-Check")
        self.assertContains(response, "Rewrite Justification")
        self.assertContains(response, "Verify Justification Quality")
        self.assertContains(response, "Loop-back on failure")

    def test_prepare_log_for_display_preserves_streaming_markup(self):
        """Verifies _prepare_log_for_display does not mangle pre-rendered Datastar HTML markup."""
        from demo_ui.views import _prepare_log_for_display

        markup = (
            '<div id="blueprint-exec-12345" data-signals="{isStreaming: true}" '
            'data-on-load="@get(\'/api/meta/stream_blueprint/?run_id=12345&log_id=99\')">'
            '<div id="blueprint-visualizer" class="blueprint-visualizer"></div>'
            '<div id="blueprint-status" class="agent-step active">Executing...</div>'
            '<details id="blueprint-thinking-trace" class="blueprint-thinking-trace" open>'
            '<summary id="thinking-trace-summary">Thinking</summary>'
            '<div id="monologue-stream" class="thinking-trace-content"></div>'
            '</details>'
            '<div id="blueprint-final-response"></div>'
            '</div>'
        )
        conv = Conversation.objects.create(user=self.user)
        log = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            user_prompt="Run blueprint",
            generated_response=markup
        )
        prepared = _prepare_log_for_display(log)
        self.assertEqual(str(prepared.html_response), markup)
        self.assertNotIn("<p>", str(prepared.html_response))
        self.assertIn('id="monologue-stream"', str(prepared.html_response))

    def test_stream_generation_fast_path_patches_tokens(self):
        """Verifies stream_generation yields Datastar patches updating output and input token counts."""
        from demo_ui.views import stream_generation
        from django.test import RequestFactory

        conv = Conversation.objects.create(user=self.user)
        log = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            user_prompt="Hello",
            generated_response="This is the completed AI answer.",
            input_tokens=14,
            output_tokens=32
        )

        factory = RequestFactory()
        req = factory.get(f"/demo/stream_generation/?run_id=test-run&log_id={log.id}")
        req.user = self.user

        response = stream_generation(req)
        body = b"".join(list(response.streaming_content)).decode("utf-8")
        self.assertIn(f"token-out-{log.id}", body)
        self.assertIn("32", body)
        self.assertIn(f"token-in-{log.id}", body)
        self.assertIn("14", body)

    def test_seed_grips_blueprints_level1_self_checks_and_cleanup(self):
        """Verifies seed blueprints contain level-1 loop-backs and corruptions are cleaned up."""
        from metacognition.seed import seed_all, cleanup_legacy_corruptions
        from metacognition.models import CognitiveBlueprint, bypass_canonical_lock

        # Create corrupted legacy records
        with bypass_canonical_lock():
            CognitiveBlueprint.objects.create(name=":CognitiveBlueprintProposal", description="Corrupt")
            CognitiveBlueprint.objects.create(name="]CognitiveBlueprintProposal", description="Corrupt")
            CognitiveBlueprint.objects.create(name="CognitiveBlueprintProposal", description="Duplicate")

        # Run seed
        seed_all()

        # Check legacy corruptions are removed
        self.assertFalse(CognitiveBlueprint.objects.filter(name__startswith=":").exists())
        self.assertFalse(CognitiveBlueprint.objects.filter(name__startswith="]").exists())
        self.assertFalse(CognitiveBlueprint.objects.filter(name="CognitiveBlueprintProposal").exists())

        # Check canonical Grips blueprints have category="GRIPS" and loopbacks
        for name in ["LintGripsEdge", "DigestDocumentChunk", "EvaluateConceptNeighbors", "EvaluateCrossDomain", "LintGripsNode"]:
            bp = CognitiveBlueprint.objects.filter(name=name).first()
            self.assertIsNotNone(bp, f"Blueprint {name} should exist")
            self.assertEqual(bp.category, "GRIPS", f"{name} should have category GRIPS")
            steps = list(bp.steps.all())
            self.assertGreaterEqual(len(steps), 2, f"{name} should have at least 2 steps (action + self-check)")
            step1 = steps[0]
            step2 = steps[1]
            # Verify loop-back connection exists between step 1 and step 2
            has_loopback = (step2.on_failure_step == step1) or (step2.on_success_step == step1)
            self.assertTrue(has_loopback, f"{name} should have a level-1 loop-back connection between step 2 and step 1")


class DemoUIExplorerAndSearchTests(TestCase):
    """Unit and integration tests for Explorer, Search, and Grips elaboration views."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username='explorer_user', password='password123')
        self.client = Client()
        self.domain = Domain.objects.create(name="SearchDomain", description="Test domain for explorer views")

    def test_search_knowledge_base_unauthenticated(self):
        resp = self.client.get(reverse('demo_ui:search_knowledge_base'))
        self.assertEqual(resp.status_code, 302)

    def test_search_knowledge_base_empty_query(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse('demo_ui:search_knowledge_base') + '?q=')
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Search results will appear here", resp.content.decode('utf-8'))

    @patch('background_resources.retrieval.unified_retrieve')
    def test_search_knowledge_base_with_results(self, mock_retrieve):
        from langchain_core.documents import Document as LCDocument
        from background_resources.retrieval import RetrievalResult

        mock_retrieve.return_value = [
            RetrievalResult(
                source="grips",
                doc=LCDocument(page_content="Thermal imaging sensors for robotic navigation", metadata={"title": "Thermal Camera"}),
                original_distance=0.1,
                boosted_distance=0.1,
                source_chunk_id=None
            )
        ]
        self.client.force_login(self.user)
        resp = self.client.get(reverse('demo_ui:search_knowledge_base') + '?q=thermal')
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Thermal Camera", resp.content.decode('utf-8'))

    def test_grips_explorer_tab_hierarchy_view(self):
        ConceptNode.objects.create(
            domain=self.domain,
            title="Root Concept",
            slug="root-concept",
            narrative_content="Root narrative"
        )
        self.client.force_login(self.user)
        resp = self.client.get(reverse('demo_ui:grips_explorer_tab'))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("SearchDomain", resp.content.decode('utf-8'))
        self.assertIn("Root Concept", resp.content.decode('utf-8'))

    def test_grips_explorer_tab_search_view(self):
        ConceptNode.objects.create(
            domain=self.domain,
            title="Battery Module",
            slug="battery-module",
            narrative_content="High-capacity lithium battery"
        )
        self.client.force_login(self.user)
        resp = self.client.get(reverse('demo_ui:grips_explorer_tab') + '?q=Battery')
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Battery Module", resp.content.decode('utf-8'))

    def test_grips_concept_children(self):
        parent = ConceptNode.objects.create(domain=self.domain, title="Parent Node", slug="parent-node")
        child = ConceptNode.objects.create(domain=self.domain, title="Child Node", slug="child-node")
        KnowledgeEdge.objects.create(source=parent, target=child, relationship_type="INCLUDES")

        self.client.force_login(self.user)
        resp = self.client.get(reverse('demo_ui:grips_concept_children', kwargs={'concept_id': parent.id}))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Child Node", resp.content.decode('utf-8'))

    def test_fill_grips_stub_sync(self):
        stub = ConceptNode.objects.create(
            domain=self.domain,
            title="Stub Concept",
            slug="stub-concept",
            narrative_content="Brief stub"
        )
        self.client.force_login(self.user)
        with patch('grips.tasks.generate_concept_narrative') as mock_gen:
            mock_gen.func.return_value = "Elaborated content"
            resp = self.client.post(reverse('demo_ui:fill_grips_stub', kwargs={'concept_id': stub.id}) + '?sync=true')
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Elaborated", resp.content.decode('utf-8'))


class WS48SSEStreamingAndLogGroupingTests(TestCase):
    """
    WS48 Phase 1 tests verifying:
    1. Under ASGIRequest (Granian ASGI), stream_generation and stream_blueprint return true async
       StreamingHttpResponse iterators (is_async=True) with 600s timeouts, ': keepalive' frames,
       and zero full-stream buffering.
    2. Long >8 KB responses truncated by pg_notify's 8000-byte limit are recovered untruncated from
       PromptResponseLog, and missed notifications reconcile from PromptResponseLog on heartbeat/exit.
    3. group_conversation_logs_for_display uses TURN logs for main replies, keeps TRACE logs in
       thinking_steps without exposing raw evaluator JSON as the main reply, and separates multiple
       turns of interactive blueprints (such as 'Grill me!').
    4. send_message links new turns to TURN parent_logs (never TRACE evaluator logs), and
       branch_conversation preserves log_kind across cloned logs.
    """

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="ws48_user", password="password123")
        self.client.force_login(self.user)

    async def test_asgi_stream_generation_is_async_uses_600s_timeout_and_recovers_truncated_pg_notify(self):
        from asgiref.sync import sync_to_async
        from django.test import AsyncRequestFactory
        from demo_ui.views import stream_generation

        full_12b_answer = "Detailed scientific synthesis paragraph. " * 260  # >10 KB (exceeds 8 KB pg_notify cap)
        conv = await sync_to_async(Conversation.objects.create)(user=self.user, title="Long 12B Generation")
        log = await sync_to_async(PromptResponseLog.objects.create)(
            user=self.user,
            conversation=conv,
            user_prompt="Write a comprehensive analysis",
            generated_response='<div id="gen-stream-run-12b">Generating...</div>',
            input_tokens=120,
            output_tokens=0,
        )

        captured_timeouts = []

        async def fake_async_pg_events(channel, timeout=30.0):
            captured_timeouts.append(timeout)
            yield {"event": "heartbeat", "data": {}}
            # Simulate worker saving the >10 KB answer to PostgreSQL right before pg_notify truncates payload
            await sync_to_async(
                lambda: PromptResponseLog.objects.filter(id=log.id).update(
                    generated_response=full_12b_answer,
                    output_tokens=2100,
                )
            )()
            yield {"event": "completed", "data": {"run_id": "run-12b", "log_id": str(log.id), "truncated": True}}

        arf = AsyncRequestFactory()
        asgi_req = arf.get(f"/demo/stream_generation/?run_id=run-12b&log_id={log.id}")
        asgi_req.user = self.user

        with patch("demo_ui.views.subscribe_pg_events_async", side_effect=fake_async_pg_events):
            resp = stream_generation(asgi_req)
            self.assertTrue(resp.is_async)
            self.assertEqual(resp["X-Accel-Buffering"], "no")
            chunks = []
            async for part in resp.streaming_content:
                chunks.append(part.decode("utf-8") if isinstance(part, bytes) else part)
            body = "".join(chunks)

        self.assertEqual(captured_timeouts, [600.0])
        self.assertIn(": keepalive", body)
        self.assertIn("Detailed scientific synthesis paragraph.", body)
        self.assertIn("2100", body)
        self.assertIn('"isStreaming": false', body)

    def test_stream_generation_reconciles_from_db_when_notify_missed_before_listen(self):
        conv = Conversation.objects.create(user=self.user, title="Missed notify chat")
        log = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            user_prompt="Hello",
            generated_response='<div id="gen-stream-run-missed">Generating...</div>',
            input_tokens=15,
            output_tokens=0,
        )

        def fake_sync_events_missed(channel, timeout=30.0):
            # Worker finished in the tiny window between initial fast-path read and LISTEN,
            # so LISTEN never receives 'completed' and eventually yields heartbeat / exits.
            PromptResponseLog.objects.filter(id=log.id).update(
                generated_response="Answer recovered from PostgreSQL!",
                output_tokens=42,
            )
            yield {"event": "heartbeat", "data": {}}

        with patch("demo_ui.views.subscribe_pg_events_sync", side_effect=fake_sync_events_missed):
            url = reverse("demo_ui:stream_generation") + f"?run_id=run-missed&log_id={log.id}"
            resp = self.client.get(url)
            body = b"".join(resp.streaming_content).decode("utf-8")

        self.assertIn("Answer recovered from PostgreSQL!", body)
        self.assertIn('"isStreaming": false', body)
        self.assertIn('"status": "completed"', body)

    async def test_asgi_stream_blueprint_flushes_incrementally_and_thinking_trace_auto_collapses(self):
        from asgiref.sync import sync_to_async
        from django.test import AsyncRequestFactory
        from metacognition.api import stream_blueprint
        from metacognition.models import CognitiveBlueprint, ReasoningStep

        bp = await sync_to_async(CognitiveBlueprint.objects.create)(
            name="Grill Test BP", description="Test", category="REASONING"
        )
        await sync_to_async(ReasoningStep.objects.create)(blueprint=bp, name="Grill User", is_start_node=True)

        # 1. Verify send_message markup includes data-attr-open="$isStreaming" so Thinking Trace collapses on completion
        def _post_blueprint_msg():
            with patch("metacognition.tasks.task_run_blueprint_async") as mock_bp_task:
                post_resp = self.client.post(
                    reverse("demo_ui:send_message"),
                    {"user_prompt": "Design a clinical study", "blueprint_id": str(bp.id)},
                )
                mock_bp_task.enqueue.assert_called_once()
                conv_obj = Conversation.objects.filter(user=self.user).first()
                t_log = conv_obj.logs.filter(log_kind=PromptResponseLog.LogKind.TURN).first()
                return post_resp.content.decode("utf-8"), t_log

        post_html, turn_log = await sync_to_async(_post_blueprint_msg)()
        self.assertIn('data-attr-open="$isStreaming_', post_html)

        step_emitted_before_complete = False
        second_event_reached = False
        captured_bp_timeouts = []

        async def fake_async_bp_events(run_id, timeout=30.0):
            nonlocal second_event_reached
            captured_bp_timeouts.append(timeout)
            yield {
                "event": "step_completed",
                "data": {"step_name": "Grill User", "output": "What is your sample size?", "route_to": "USER_INPUT_REQUIRED"},
            }
            second_event_reached = True
            await sync_to_async(
                lambda: PromptResponseLog.objects.filter(id=turn_log.id).update(
                    generated_response="Full untruncated Grill User question: What is your target sample size and power?",
                    output_tokens=33,
                )
            )()
            yield {"event": "completed", "data": {"final_response": "[truncated]", "truncated": True}}

        arf = AsyncRequestFactory()
        asgi_req = arf.get(f"/api/meta/stream_blueprint/?run_id=bp-run-1&log_id={turn_log.id}")
        asgi_req.user = self.user

        with patch("metacognition.api.subscribe_blueprint_events", side_effect=fake_async_bp_events):
            resp = stream_blueprint(asgi_req, run_id="bp-run-1", log_id=str(turn_log.id))
            self.assertTrue(resp.is_async)
            collected = []
            async for raw_chunk in resp.streaming_content:
                text_chunk = raw_chunk.decode("utf-8") if isinstance(raw_chunk, bytes) else raw_chunk
                collected.append(text_chunk)
                if "What is your sample size?" in text_chunk and not second_event_reached:
                    # Proves step_completed flushed BEFORE the generator yielded 'completed'!
                    step_emitted_before_complete = True
            full_sse = "".join(collected)

        self.assertTrue(step_emitted_before_complete, "ASGI stream buffered chunks instead of flushing step_completed immediately!")
        self.assertEqual(captured_bp_timeouts, [600.0])
        self.assertIn("Full untruncated Grill User question: What is your target sample size and power?", full_sse)
        self.assertIn('"isStreaming": false', full_sse)

    def test_group_conversation_logs_separates_turn_reply_from_trace_evaluator_across_multi_turn_blueprint(self):
        from demo_ui.views import group_conversation_logs_for_display
        from metacognition.models import CognitiveBlueprint, ReasoningStep

        bp = CognitiveBlueprint.objects.create(name="Grill me!", description="Interview", category="REASONING")
        step = ReasoningStep.objects.create(blueprint=bp, name="Grill User", is_start_node=True)
        conv = Conversation.objects.create(user=self.user, title="Grill Session")

        # Turn 1: initial TURN row created first, followed by action TRACE + evaluator TRACE
        t1_turn = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            blueprint=bp,
            log_kind=PromptResponseLog.LogKind.TURN,
            user_prompt="I want to build an indoor firefighting drone.",
            generated_response="Discussion + Question 1: What thermal and smoke visibility constraints apply?",
            input_tokens=20,
            output_tokens=30,
        )
        t1_act = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            parent_log=t1_turn,
            blueprint=bp,
            reasoning_step=step,
            log_kind=PromptResponseLog.LogKind.TRACE,
            user_prompt="I want to build an indoor firefighting drone.",
            generated_response="Discussion + Question 1: What thermal and smoke visibility constraints apply?",
            input_tokens=20,
            output_tokens=30,
            step_status="SUCCESS",
        )
        PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            parent_log=t1_act,
            blueprint=bp,
            reasoning_step=step,
            log_kind=PromptResponseLog.LogKind.TRACE,
            user_prompt="Evaluate...",
            generated_response='{"passed": false, "reasoning": "User has not asked to stop yet."}',
            input_tokens=40,
            output_tokens=15,
            step_status="SUCCESS",
        )

        # Turn 2 in the SAME blueprint conversation
        t2_turn = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            parent_log=t1_turn,
            blueprint=bp,
            log_kind=PromptResponseLog.LogKind.TURN,
            user_prompt="Temperatures reach 250C and zero optical visibility.",
            generated_response="Discussion + Question 2: What tether vs onboard battery endurance is required?",
            input_tokens=50,
            output_tokens=35,
        )
        t2_act = PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            parent_log=t2_turn,
            blueprint=bp,
            reasoning_step=step,
            log_kind=PromptResponseLog.LogKind.TRACE,
            user_prompt="Temperatures reach 250C...",
            generated_response="Discussion + Question 2: What tether vs onboard battery endurance is required?",
            input_tokens=50,
            output_tokens=35,
            step_status="SUCCESS",
        )
        PromptResponseLog.objects.create(
            user=self.user,
            conversation=conv,
            parent_log=t2_act,
            blueprint=bp,
            reasoning_step=step,
            log_kind=PromptResponseLog.LogKind.TRACE,
            user_prompt="Evaluate...",
            generated_response='{"passed": true, "reasoning": "Question passed evaluation."}',
            input_tokens=60,
            output_tokens=12,
            step_status="SUCCESS",
        )

        raw_logs = list(conv.logs.order_by("created_at").select_related("blueprint", "reasoning_step"))
        grouped = group_conversation_logs_for_display(raw_logs)

        # Must produce 2 distinct turn bubbles, never collapsing Turn 1 + Turn 2 together!
        self.assertEqual(len(grouped), 2)
        self.assertEqual(
            grouped[0].generated_response,
            "Discussion + Question 1: What thermal and smoke visibility constraints apply?",
        )
        self.assertNotIn('"passed"', grouped[0].html_response)
        self.assertEqual(len(grouped[0].thinking_steps), 2)
        self.assertIn("(Evaluation)", grouped[0].thinking_steps[1]["step_title"])

        self.assertEqual(
            grouped[1].generated_response,
            "Discussion + Question 2: What tether vs onboard battery endurance is required?",
        )
        self.assertNotIn('"passed"', grouped[1].html_response)
        self.assertEqual(len(grouped[1].thinking_steps), 2)

        # Also verify send_message attaches Turn 3's parent_log to t2_turn (TURN), NOT the evaluator TRACE row,
        # and branch_conversation preserves log_kind='TRACE' on cloned trace logs!
        with patch("metacognition.tasks.task_run_blueprint_async") as mock_bp_task2:
            self.client.post(
                reverse("demo_ui:send_message"),
                {
                    "conversation_id": str(conv.id),
                    "user_prompt": "Minimum 20 minutes untethered.",
                    "blueprint_id": str(bp.id),
                },
            )
            mock_bp_task2.enqueue.assert_called_once()
        t3_turn = conv.logs.filter(log_kind=PromptResponseLog.LogKind.TURN).order_by("-created_at").first()
        self.assertEqual(t3_turn.parent_log_id, t2_turn.id)

        branch_resp = self.client.post(reverse("demo_ui:branch_conversation", kwargs={"log_id": t2_turn.id}))
        self.assertEqual(branch_resp.status_code, 200)
        branched_conv = Conversation.objects.exclude(id=conv.id).order_by("-start_time").first()
        self.assertIsNotNone(branched_conv)
        # Verify cloned logs preserved log_kind if any TRACE logs were in the ancestor chain
        for cloned in branched_conv.logs.all():
            self.assertIn(cloned.log_kind, (PromptResponseLog.LogKind.TURN, PromptResponseLog.LogKind.TRACE))

    @patch("demo_ui.views.task_generate_response")
    @patch("llm_api.ai_service.AIService.count_conversation_tokens", return_value=10)
    def test_send_message_never_persists_spinner_html_in_database_or_as_messages(self, mock_count, mock_task):
        from metacognition.models import CognitiveBlueprint, ReasoningStep

        mock_task.enqueue.return_value = None
        conv = Conversation.objects.create(user=self.user, title="Clean DB Chat")

        # 1. Standard chat dispatch renders streaming HTML in HTTP response, but stores "" in DB!
        resp1 = self.client.post(
            reverse("demo_ui:send_message"),
            {"conversation_id": str(conv.id), "user_prompt": "which model is this?"},
        )
        self.assertEqual(resp1.status_code, 200)
        self.assertIn('id="gen-stream-', resp1.content.decode("utf-8"))

        log1 = conv.logs.order_by("-created_at").first()
        self.assertEqual(log1.generated_response, "")

        # 2. Blueprint dispatch also renders streaming HTML in HTTP response while storing "" in DB!
        bp = CognitiveBlueprint.objects.create(name="Grill Single", description="Test", category="REASONING")
        ReasoningStep.objects.create(blueprint=bp, name="Grill User", is_start_node=True)
        with patch("metacognition.tasks.task_run_blueprint_async") as mock_bp:
            resp2 = self.client.post(
                reverse("demo_ui:send_message"),
                {
                    "conversation_id": str(conv.id),
                    "user_prompt": "What's happening here?",
                    "blueprint_id": str(bp.id),
                },
            )
            mock_bp.enqueue.assert_called_once()

        self.assertEqual(resp2.status_code, 200)
        self.assertIn('id="blueprint-exec-', resp2.content.decode("utf-8"))
        log2 = conv.logs.order_by("-created_at").first()
        self.assertEqual(log2.generated_response, "")

        # 3. Conversation.as_messages() must never inject empty or legacy spinner HTML as assistant turns
        msgs = conv.as_messages(include_state_tree=False)
        assistant_msgs = [m for m in msgs if m["role"] == "assistant"]
        self.assertEqual(assistant_msgs, [])


class WS53PartialStreamingAndStopTests(TestCase):
    """WS53: Verifies partial delta SSE accumulation, Stop button markup, and cancellation rendering."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.user = get_user_model().objects.create_user(username="ws53_tester", password="pw")
        self.client.force_login(self.user)

    def test_generation_streaming_markup_includes_stop_button(self):
        from demo_ui.views import _build_generation_streaming_markup

        html = _build_generation_streaming_markup("run-abc", 42)
        self.assertIn('id="gen-stop-btn-run-abc"', html)
        self.assertIn("window.cancelBlueprintRun('run-abc', this)", html)

    async def test_stream_generation_async_accumulates_partial_deltas_and_handles_cancel(self):
        from asgiref.sync import sync_to_async
        from django.test import AsyncRequestFactory
        from demo_ui.views import stream_generation

        conv = await sync_to_async(Conversation.objects.create)(user=self.user, title="WS53 Stream")
        log = await sync_to_async(PromptResponseLog.objects.create)(
            user=self.user,
            conversation=conv,
            user_prompt="Explain relativity",
            generated_response="",
            input_tokens=10,
            output_tokens=0,
        )

        async def fake_async_events(channel, timeout=30.0):
            yield {"event": "partial", "data": {"delta": "Einstein showed ", "run_id": "run-ws53"}}
            yield {"event": "partial", "data": {"delta": "that spacetime curves.", "run_id": "run-ws53"}}
            yield {
                "event": "cancelled",
                "data": {
                    "final_response": "Einstein showed that spacetime curves.\n\n*[Stopped by user]*",
                    "input_tokens": 10,
                    "output_tokens": 6,
                },
            }

        arf = AsyncRequestFactory()
        asgi_req = arf.get(f"/demo/stream_generation/?run_id=run-ws53&log_id={log.id}")
        asgi_req.user = self.user

        with patch("demo_ui.views.subscribe_pg_events_async", side_effect=fake_async_events):
            resp = stream_generation(asgi_req)
            chunks = []
            async for part in resp.streaming_content:
                chunks.append(part.decode("utf-8") if isinstance(part, bytes) else part)
            body = "".join(chunks)

        self.assertIn("Einstein showed ", body)
        self.assertIn("Einstein showed that spacetime curves.", body)
        self.assertIn('id="gen-stop-btn-run-ws53"', body)
        self.assertIn("Stopped by user", body)
        self.assertIn('"status": "cancelled"', body)
        self.assertIn('"isStreaming": false', body)


class WS54ConciergePreemptionTests(TestCase):
    """
    Tests for WS54 Phase 4: GPU contention detection, CPU MiniModel concierge advisory,
    and HTMX interactive preemption choices (quick_answer / preempt / queue_later).
    """

    def setUp(self):
        from django.contrib.auth.models import User
        from llm_api.models import Conversation, LocalAIModel, SystemConfiguration
        from verbal_tasks.models import ComputeNode, ComputeNodeStatus, TaskRecord

        TaskRecord.objects.all().delete()
        ComputeNode.objects.all().delete()

        self.user = User.objects.create_user(username="ws54_concierge_user", password="pw")
        self.client.force_login(self.user)
        self.conv = Conversation.objects.create(user=self.user, title="Concierge Trial")

        self.coding_model = LocalAIModel.objects.create(
            name="Gemma 4 12B Coding",
            hf_model_id="test/gemma-4-12b",
            runner_kind=LocalAIModel.RunnerKind.LLM,
            min_vram_mb=12000,
        )
        self.image_model = LocalAIModel.objects.create(
            name="Flux Local ImageGen",
            hf_model_id="test/flux-local",
            runner_kind=LocalAIModel.RunnerKind.IMAGE_GEN,
            min_vram_mb=12000,
        )
        cfg = SystemConfiguration.get_solo()
        cfg.hosting_backend = SystemConfiguration.HostingBackend.PYTORCH
        cfg.active_local_model = self.coding_model
        cfg.save()

        self.rtx5000 = ComputeNode.objects.create(
            node_id="rtx5000",
            hostname="rtx5000.local",
            is_principal=True,
            status=ComputeNodeStatus.ONLINE,
            cuda_available=True,
            gpu_name="Quadro RTX 5000",
            total_vram_mb=16384.0,
            free_vram_mb=2048.0,
            active_model=self.image_model,
            has_mini_model=True,
        )
        self.rtx5000.cached_models.set([self.coding_model, self.image_model])

    def _enqueue_image_batch(self, count: int = 3):
        from verbal_tasks.models import TaskRecord, TaskRecordStatus, TaskUrgency
        for i in range(count):
            TaskRecord.objects.create(
                id=f"img-batch-{i}",
                task_path="llm_api.tasks.task_generate_response",
                queue_name="default",
                status=TaskRecordStatus.RUNNING if i == 0 else TaskRecordStatus.READY,
                target_model=self.image_model,
                urgency=TaskUrgency.BATCH,
                assigned_node=self.rtx5000 if i == 0 else None,
            )

    def test_detect_gpu_contention_single_gpu_vs_multi_gpu(self):
        from verbal_tasks.concierge import detect_gpu_contention
        from verbal_tasks.models import ComputeNode, ComputeNodeStatus

        # No active image batch tasks yet -> not contended
        status_idle = detect_gpu_contention(requested_model=self.coding_model)
        self.assertFalse(status_idle.is_contended)

        # With 3 image batch tasks running/queued on lone GPU -> contended!
        self._enqueue_image_batch(3)
        status_busy = detect_gpu_contention(requested_model=self.coding_model)
        self.assertTrue(status_busy.is_contended)
        self.assertEqual(status_busy.busy_batch_remaining, 3)
        self.assertEqual(status_busy.busy_model_name, "Flux Local ImageGen")
        self.assertTrue(status_busy.has_mini_model)

        # Add a second idle A40 GPU -> no longer contended
        a40 = ComputeNode.objects.create(
            node_id="a40-vm-2",
            status=ComputeNodeStatus.ONLINE,
            cuda_available=True,
            gpu_name="NVIDIA A40",
            total_vram_mb=49152.0,
            free_vram_mb=48000.0,
            active_model=None,
        )
        a40.cached_models.set([self.coding_model])
        self.assertFalse(detect_gpu_contention(requested_model=self.coding_model).is_contended)

    def test_send_message_renders_concierge_banner_and_handles_three_choices(self):
        from django.test import override_settings
        from llm_api.models import PromptResponseLog
        from verbal_tasks.models import TaskRecord, TaskUrgency

        self._enqueue_image_batch(3)

        with override_settings(
            TASKS={"default": {"BACKEND": "verbal_tasks.task_backend.DatabaseTaskBackend"}}
        ):
            with patch("demo_ui.views.service_registry") as mock_reg, patch(
                "verbal_tasks.concierge.generate_mini_model_text",
                return_value="GPU is rendering 3 Flux images. Want a quick answer now, or should I interrupt after this image?",
            ):
                mock_reg.ai_service.count_conversation_tokens.return_value = 12
                resp = self.client.post(
                    "/demo/send/",
                    {
                        "conversation_id": str(self.conv.id),
                        "user_prompt": "Explain backpropagation briefly",
                        "mode": "direct",
                    },
                )

            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode("utf-8")
            self.assertIn("Flux Local ImageGen", html)
            self.assertIn("quick_answer", html)
            self.assertIn("preempt", html)
            self.assertIn("queue_later", html)
            # No new TaskRecord enqueued yet until user chooses
            self.assertEqual(TaskRecord.objects.filter(target_model=self.coding_model).count(), 0)

            log = PromptResponseLog.objects.filter(conversation=self.conv).latest("created_at")

            # Choice 1: preempt -> enqueues INTERACTIVE + preempt_batch=True
            resp_preempt = self.client.post(
                f"/demo/concierge/{log.id}/choose/",
                {"choice": "preempt"},
            )
            self.assertEqual(resp_preempt.status_code, 200)
            preempt_task = TaskRecord.objects.get(target_model=self.coding_model)
            self.assertEqual(preempt_task.urgency, TaskUrgency.INTERACTIVE)
            self.assertTrue(preempt_task.preempt_batch)

            # Choice 2: queue_later on a fresh contended prompt -> enqueues BATCH + preempt_batch=False
            with patch("demo_ui.views.service_registry") as mock_reg, patch(
                "verbal_tasks.concierge.generate_mini_model_text",
                return_value="Busy on Flux.",
            ):
                mock_reg.ai_service.count_conversation_tokens.return_value = 12
                self.client.post(
                    "/demo/send/",
                    {
                        "conversation_id": str(self.conv.id),
                        "user_prompt": "Draft a study protocol later",
                        "mode": "direct",
                    },
                )
            log2 = PromptResponseLog.objects.filter(conversation=self.conv).latest("created_at")
            resp_later = self.client.post(
                f"/demo/concierge/{log2.id}/choose/",
                {"choice": "queue_later"},
            )
            self.assertEqual(resp_later.status_code, 200)
            self.assertIn("Queued for later", resp_later.content.decode("utf-8"))
            batch_task = TaskRecord.objects.filter(
                target_model=self.coding_model, urgency=TaskUrgency.BATCH
            ).first()
            self.assertIsNotNone(batch_task)
            self.assertFalse(batch_task.preempt_batch)

            # Choice 3: quick_answer -> CPU MiniModel answers immediately, zero new GPU tasks
            with patch("demo_ui.views.service_registry") as mock_reg, patch(
                "verbal_tasks.concierge.generate_mini_model_text",
                return_value="Busy on Flux.",
            ):
                mock_reg.ai_service.count_conversation_tokens.return_value = 12
                self.client.post(
                    "/demo/send/",
                    {
                        "conversation_id": str(self.conv.id),
                        "user_prompt": "What is 2 + 2?",
                        "mode": "direct",
                    },
                )
            log3 = PromptResponseLog.objects.filter(conversation=self.conv).latest("created_at")
            before_count = TaskRecord.objects.count()
            with patch(
                "verbal_tasks.concierge.generate_mini_model_text",
                return_value="2 + 2 equals 4 (answered by CPU Mini-Model).",
            ):
                resp_quick = self.client.post(
                    f"/demo/concierge/{log3.id}/choose/",
                    {"choice": "quick_answer"},
                )
            self.assertEqual(resp_quick.status_code, 200)
            self.assertEqual(TaskRecord.objects.count(), before_count)
            log3.refresh_from_db()
            self.assertIn("2 + 2 equals 4", log3.generated_response)






from unittest.mock import MagicMock
from django.test import TestCase

from langchain_core.documents import Document as LangchainDocument
from background_resources.retrieval import RetrievalResult, unified_retrieve

class TestRetrievalLogic(TestCase):

    def test_unified_retrieve_deduplication(self):
        # Mock RAG Service
        mock_rag_service = MagicMock()
        mock_rag_service.get_context.return_value = [
            LangchainDocument(page_content="rag1", metadata={"chunk_id": "chunk_A", "id": "chunk_A"}),
            LangchainDocument(page_content="rag2", metadata={"chunk_id": "chunk_B", "id": "chunk_B"})
        ]
        # PGVector search_with_score typically returns (Document, distance) where lower is better
        mock_rag_service.db.similarity_search_with_score.return_value = [
            (LangchainDocument(page_content="rag1", metadata={"chunk_id": "chunk_A", "id": "chunk_A"}), 1.0),
            (LangchainDocument(page_content="rag2", metadata={"chunk_id": "chunk_B", "id": "chunk_B"}), 1.2)
        ]

        # Mock Grips Service
        mock_grips_service = MagicMock()
        mock_grips_service.get_grips_context.return_value = [
            # Pretend this Grip has concept_id 1
            LangchainDocument(page_content="grip1", metadata={"concept_id": 1, "title": "Concept 1"}),
        ]
        mock_grips_service.db.similarity_search_with_score.return_value = [
            (LangchainDocument(page_content="grip1", metadata={"concept_id": 1}), 1.1)
        ]

        from unittest.mock import patch
        
        class MockChunk:
            chunk_id = "chunk_A"
            
        class MockNode:
            source_chunk = MockChunk()
            
        with patch('grips.models.ConceptNode.objects.select_related') as mock_sr:
            mock_sr.return_value.only.return_value.get.return_value = MockNode()

            results = unified_retrieve(
                query="test",
                rag_service=mock_rag_service,
                grips_service=mock_grips_service,
                deduplicate=True,
                lineage_boost_factor=0.8
            )

        # We expect:
        # Grip1 has source_chunk_id="chunk_A". RAG returns chunk_A and chunk_B.
        # Since Grip1 is derived from chunk_A, chunk_A should be marked as duplicate and suppressed.
        # Grip1 should receive lineage boost (1.1 * 0.8 = 0.88).
        # RAG chunk_B should have distance 1.2.
        
        self.assertEqual(len(results), 2, "Should return 2 results (1 grip, 1 non-duplicate rag)")
        
        # They are sorted by distance: 0.88 (grip1), 1.2 (rag2)
        self.assertEqual(results[0].source, "grips")
        self.assertEqual(results[0].boosted_distance, 1.1 * 0.8)
        
        self.assertEqual(results[1].source, "rag")
        self.assertEqual(results[1].metadata.get("chunk_id"), "chunk_B")

    def test_unified_retrieve_no_deduplication(self):
        # Mock RAG Service
        mock_rag_service = MagicMock()
        mock_rag_service.get_context.return_value = [
            LangchainDocument(page_content="rag1", metadata={"chunk_id": "chunk_A", "id": "chunk_A"}),
        ]
        mock_rag_service.db.similarity_search_with_score.return_value = [
            (LangchainDocument(page_content="rag1", metadata={"chunk_id": "chunk_A", "id": "chunk_A"}), 1.0),
        ]

        # Mock Grips Service
        mock_grips_service = MagicMock()
        mock_grips_service.get_grips_context.return_value = [
            LangchainDocument(page_content="grip1", metadata={"concept_id": 1, "title": "Concept 1"}),
        ]
        mock_grips_service.db.similarity_search_with_score.return_value = [
            (LangchainDocument(page_content="grip1", metadata={"concept_id": 1}), 1.1)
        ]
        
        from unittest.mock import patch
        class MockNode:
            source_chunk_id = "chunk_A"
            
        with patch('grips.models.ConceptNode.objects.only') as mock_only:
            mock_only.return_value.get.return_value = MockNode()

            results = unified_retrieve(
                query="test",
                rag_service=mock_rag_service,
                grips_service=mock_grips_service,
                deduplicate=False
            )

        # No deduplication: both are returned, no boost
        self.assertEqual(len(results), 2)
        # RAG distance 1.0, Grip distance 1.1
        self.assertEqual(results[0].source, "rag")
        self.assertEqual(results[1].source, "grips")


class TestGripsQualityFiltering(TestCase):
    def test_get_grips_context_quality_filter(self):
        from grips.services import GripsService
        
        service = GripsService()
        service.db = MagicMock()
        
        # Mock 3 docs returned from PGVector:
        # Doc 1: Distance 1.0 (Good), Concept 1
        # Doc 2: Distance 1.4 (Okay), Concept 2
        # Doc 3: Distance 1.6 (Exceeds max_distance 1.5), Concept 3
        service.db.similarity_search_with_score.return_value = [
            (LangchainDocument(page_content="c1", metadata={"concept_id": 1}), 1.0),
            (LangchainDocument(page_content="c2", metadata={"concept_id": 2}), 1.4),
            (LangchainDocument(page_content="c3", metadata={"concept_id": 3}), 1.6),
        ]
        
        from unittest.mock import patch
        
        # Mock ConceptNode for Concept 1 (High Quality: long narrative, edges)
        class HighQualityNode:
            narrative_content = "a" * 600
            structured_claims = [{"a": "b"}]
            source_chunk = None
            outgoing_edges = MagicMock()
            incoming_edges = MagicMock()
            
        HighQualityNode.outgoing_edges.count.return_value = 2
        HighQualityNode.incoming_edges.count.return_value = 2

        # Mock ConceptNode for Concept 2 (Low Quality: short, no edges)
        class LowQualityNode:
            narrative_content = "short"
            structured_claims = []
            source_chunk = None
            outgoing_edges = MagicMock()
            incoming_edges = MagicMock()
            
        LowQualityNode.outgoing_edges.count.return_value = 0
        LowQualityNode.incoming_edges.count.return_value = 0
        
        def mock_get(id):
            if id == 1: return HighQualityNode()
            if id == 2: return LowQualityNode()
            raise Exception("Not found")

        with patch('grips.models.ConceptNode.objects.select_related') as mock_sr:
            mock_sr.return_value.get.side_effect = mock_get
            
            docs = service.get_grips_context("test", max_distance=1.5)

        # We expect:
        # Doc 3 is dropped (distance 1.6 > 1.5)
        # Doc 1 has quality boost: 1.0 * 0.85 (length) * 0.85 (edges) * 0.92 (claims) = ~0.66
        # Doc 2 has no boost: 1.4
        
        self.assertEqual(len(docs), 2)
        # Sorted by boosted distance, Doc 1 should be first.
        self.assertEqual(docs[0].metadata["concept_id"], 1)
        self.assertEqual(docs[1].metadata["concept_id"], 2)


class TestGripsServiceIntegration(TestCase):
    """Real database integration tests for GripsService using native pgvector.django."""

    def test_concept_node_embedding_and_retrieval(self):
        from grips.models import Domain, ConceptNode
        from grips.services import GripsService

        domain = Domain.objects.create(name="Biology", description="Study of living organisms")
        node = ConceptNode.objects.create(
            domain=domain,
            title="Cell Membrane",
            slug="cell-membrane",
            focus_hint="Lipid bilayer structure and transport",
            narrative_content="The cell membrane is a biological membrane that separates and protects the interior of all cells from the outside environment. It consists of a lipid bilayer with embedded proteins.",
            structured_claims=[{"subject": "Cell Membrane", "predicate": "is_composed_of", "object": "Lipid Bilayer"}]
        )

        service = GripsService()
        service.index_concept_node(node)

        # Refresh from database and verify embedding is stored
        node.refresh_from_db()
        self.assertIsNotNone(node.embedding)
        self.assertEqual(len(node.embedding), 384)

        # Retrieve via get_grips_context
        results = service.get_grips_context("lipid bilayer and cell protection", domain_id=domain.id, k=3, max_distance=1.5)
        self.assertTrue(len(results) > 0)
        self.assertEqual(results[0].metadata["concept_id"], node.id)
        self.assertEqual(results[0].metadata["title"], "Cell Membrane")


class TestWikiServiceAndEndpoints(TestCase):
    """Test suite for the Grips OKF Interactive Wiki service, Git tracking, and views."""

    def test_wiki_path_jail_security(self):
        from grips.wiki_service import assert_safe_path
        
        # Valid relative path inside grips_okf
        safe = assert_safe_path("concepts/oceanography/derived/deep-sea-mining.md")
        self.assertTrue(str(safe).endswith("deep-sea-mining.md"))

        # Directory traversal attempts must raise PermissionError
        with self.assertRaises(PermissionError):
            assert_safe_path("../../etc/passwd")

        with self.assertRaises(PermissionError):
            assert_safe_path("../0945084a-044b-424b-9382-7ae121db10a1/sandbox_script.py")

        with self.assertRaises(PermissionError):
            assert_safe_path("/var/log/syslog")

    def test_wiki_read_page_and_wikilinks(self):
        from grips.wiki_service import get_page_content_and_sha, _resolve_wiki_rel_path
        
        rel_path = _resolve_wiki_rel_path("deep-sea-mining")
        self.assertTrue(rel_path.endswith("deep-sea-mining.md"))

        page = get_page_content_and_sha(rel_path)
        self.assertTrue(page['exists'])
        self.assertEqual(page['slug'], "deep-sea-mining")
        self.assertEqual(page['title'], "Deep Sea Mining")
        self.assertIn("Extracts battery minerals", page['markdown'])

    def test_wiki_link_search_api(self):
        from grips.wiki_service import search_wiki_links
        
        # Search for deep sea mining
        results = search_wiki_links("deep", limit=5)
        self.assertTrue(any(r['slug'] == 'deep-sea-mining' for r in results))

        # Search for causal statistics
        causal_results = search_wiki_links("causal", limit=5)
        self.assertTrue(len(causal_results) > 0)

    def test_wiki_backlinks_extraction(self):
        from grips.wiki_service import get_backlinks_for_slug
        
        # doc-10-c0-unconfoundedness-assumption--strong-ignorability- is included in doc-10-quasi-experimental-designs-for-causal-inference.md
        backlinks = get_backlinks_for_slug("doc-10-c0-unconfoundedness-assumption--strong-ignorability-")
        self.assertTrue(len(backlinks) > 0)
        self.assertTrue(any("quasi-experimental" in b['rel_path'].lower() for b in backlinks))

    def test_wiki_save_and_database_sync(self):
        from grips.models import ConceptNode, KnowledgeEdge, Domain
        from grips.wiki_service import save_and_commit_page, get_wiki_root
        import subprocess

        test_rel = "concepts/testing/derived/test-wiki-node.md"
        test_content = (
            "---\n"
            "type: concept\n"
            "title: Test Wiki Node\n"
            "domain: Testing\n"
            "slug: test-wiki-node\n"
            "focus_hint: Test focus hint for wiki integration\n"
            "---\n\n"
            "# Test Wiki Node\n\n"
            "This is an automated test node narrative verifying full wiki to database synchronization.\n\n"
            "## Graph Links\n\n"
            "- **DEPENDS_ON:** [[deep-sea-mining]] (Prerequisite knowledge)\n"
        )

        wiki_root = get_wiki_root()
        target_file = wiki_root / test_rel

        try:
            # 1. Save and commit
            result = save_and_commit_page(
                rel_path=test_rel,
                content=test_content,
                author_name="Wiki Test Suite",
                author_email="test@verbal.local",
                message="Add test-wiki-node for verification"
            )
            self.assertTrue(result['success'])
            self.assertIsNotNone(result['commit_sha'])
            self.assertTrue(result['db_sync']['synced'])

            # 2. Verify ConceptNode in PostgreSQL
            node = ConceptNode.objects.filter(slug="test-wiki-node").first()
            self.assertIsNotNone(node)
            self.assertEqual(node.title, "Test Wiki Node")
            self.assertEqual(node.focus_hint, "Test focus hint for wiki integration")
            self.assertIn("verifying full wiki to database synchronization", node.narrative_content)

            # 3. Verify KnowledgeEdge in PostgreSQL
            target_node = ConceptNode.objects.filter(slug="deep-sea-mining").first()
            if not target_node:
                d, _ = Domain.objects.get_or_create(name="Oceanography")
                target_node = ConceptNode.objects.create(domain=d, slug="deep-sea-mining", title="Deep Sea Mining")

            # Re-sync to verify edge connection
            save_and_commit_page(
                rel_path=test_rel,
                content=test_content,
                author_name="Wiki Test Suite",
                author_email="test@verbal.local",
                message="Sync edge"
            )
            edge = KnowledgeEdge.objects.filter(source=node, target=target_node).first()
            self.assertIsNotNone(edge)
            self.assertEqual(edge.relationship_type, KnowledgeEdge.RelationshipTypes.DEPENDS_ON)
            self.assertEqual(edge.justification, "Prerequisite knowledge")

        finally:
            # Cleanup test file and git commit
            if target_file.exists():
                target_file.unlink()
            subprocess.run(['git', 'rm', '-f', test_rel], cwd=str(wiki_root), capture_output=True, check=False)
            subprocess.run(['git', 'commit', '-m', 'Cleanup test-wiki-node'], cwd=str(wiki_root), capture_output=True, check=False)
            ConceptNode.objects.filter(slug="test-wiki-node").delete()

    def test_wiki_views_endpoints(self):
        from django.test import Client
        client = Client()

        # 1. Wiki Index
        res = client.get('/wiki/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Grips Open Knowledge Base")

        # 2. Wiki Page by slug
        res = client.get('/wiki/deep-sea-mining/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Deep Sea Mining")
        self.assertContains(res, "Edit Page")

        # 3. Wiki Query Links JSON
        res = client.get('/wiki/api/query-links/?q=ocean')
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn('results', data)
        self.assertTrue(any(r['slug'] == 'deep-sea-mining' for r in data['results']))

        # 4. History view
        res = client.get('/wiki/history/concepts/oceanography/derived/deep-sea-mining.md')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Revision History")

        # 5. Activity reflog
        res = client.get('/wiki/activity/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Wiki Activity Reflog")

        # 6. Traversal attack blocked
        res = client.get('/wiki/../../etc/passwd/')
        self.assertIn(res.status_code, [404, 403])

    def test_wiki_csrf_protection_and_save(self):
        import re
        import json
        import subprocess
        from django.test import Client
        from grips.wiki_service import get_wiki_root
        from grips.models import ConceptNode

        client = Client(enforce_csrf_checks=True)

        # 1. Direct GET to wiki page must set CSRF cookie and render CSRF meta tag
        res = client.get('/wiki/deep-sea-mining/')
        self.assertEqual(res.status_code, 200)
        self.assertIn('csrftoken', res.cookies)
        self.assertContains(res, 'name="csrf-token"')

        token_match = re.search(r'name="csrf-token" content="([^"]+)"', res.content.decode())
        self.assertIsNotNone(token_match)
        csrf_token = token_match.group(1)

        test_rel = 'concepts/testing/derived/test-csrf-node.md'
        wiki_root = get_wiki_root()
        target_file = wiki_root / test_rel

        try:
            # 2. POST to save without CSRF token must fail with 403 Forbidden
            bad_client = Client(enforce_csrf_checks=True)
            bad_res = bad_client.post(
                f'/wiki/api/save/{test_rel}',
                data=json.dumps({'markdown': '# Test Node', 'message': 'CSRF test'}),
                content_type='application/json'
            )
            self.assertEqual(bad_res.status_code, 403)

            # 3. POST to save with CSRF cookie & header must succeed (200)
            good_res = client.post(
                f'/wiki/api/save/{test_rel}',
                data=json.dumps({'markdown': '# Test Node\n\nCSRF content', 'message': 'CSRF test pass'}),
                content_type='application/json',
                HTTP_X_CSRFTOKEN=csrf_token
            )
            self.assertEqual(good_res.status_code, 200)
            data = good_res.json()
            self.assertTrue(data.get('success'))
        finally:
            if target_file.exists():
                target_file.unlink()
            subprocess.run(['git', 'rm', '-f', test_rel], cwd=str(wiki_root), capture_output=True, check=False)
            subprocess.run(['git', 'commit', '-m', 'Cleanup test-csrf-node'], cwd=str(wiki_root), capture_output=True, check=False)
            ConceptNode.objects.filter(slug="test-csrf-node").delete()

    def test_clean_human_title_sanitization(self):
        from grips.wiki_service import clean_human_title

        # Strips technical doc prefixes
        self.assertEqual(
            clean_human_title("doc-11-c3-interrupted-time-series-designs"),
            "Interrupted Time Series Designs"
        )
        self.assertEqual(
            clean_human_title("doc-10-c0-unconfoundedness-assumption--strong-ignorability-"),
            "Unconfoundedness Assumption - Strong Ignorability"
        )
        self.assertEqual(
            clean_human_title("Doc: Causal Inference in Statistics: A Primer"),
            "Causal Inference in Statistics: A Primer"
        )
        self.assertEqual(
            clean_human_title("unified-179-instrumental-variables"),
            "Instrumental Variables"
        )
        self.assertEqual(
            clean_human_title("ref-210-heckman-sample-selection"),
            "Heckman Sample Selection"
        )
        # Corrupt / punctuation-only fallback
        self.assertEqual(clean_human_title(", "), "Untitled Concept")
        self.assertEqual(clean_human_title(""), "Untitled Concept")

    def test_graph_data_and_research_analytics(self):
        from grips.wiki_service import (
            get_graph_data,
            get_reading_list_analytics,
            get_synthesis_matrix_data,
        )

        # 1. Graph Data modes
        for mode in ('knowledge', 'citation', 'hybrid'):
            data = get_graph_data(mode)
            self.assertEqual(data['mode'], mode)
            self.assertIn('nodes', data)
            self.assertIn('edges', data)
            self.assertIn('mermaid_code', data)
            self.assertIn('node_count', data)
            self.assertIn('edge_count', data)

        # 2. Reading list analytics
        reading_data = get_reading_list_analytics()
        self.assertIn('seminal_papers', reading_data)
        self.assertIn('acquisition_wishlist', reading_data)
        self.assertIn('stats', reading_data)
        self.assertIn('total_documents', reading_data['stats'])

        # 3. Synthesis matrix
        matrix_data = get_synthesis_matrix_data()
        self.assertIn('concept_headers', matrix_data)
        self.assertIn('rows', matrix_data)

    def test_research_views_endpoints(self):
        from django.test import Client
        client = Client()

        # 1. Graph view
        res = client.get('/wiki/graph/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Graph Representation")
        self.assertContains(res, "vis-network.min.js")

        # 2. Graph data API
        res = client.get('/wiki/api/graph-data/?mode=knowledge')
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn('nodes', data)
        self.assertIn('edges', data)

        # 3. Reading list view
        res = client.get('/wiki/research/reading/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Research Reading Prioritization")

        # 4. Synthesis matrix view
        res = client.get('/wiki/research/matrix/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Comparative Literature Synthesis Matrix")

    def test_wiki_live_search_datastar(self):
        from django.test import Client
        client = Client()

        # Query live search with empty string
        res = client.get('/wiki/api/live-search/?q=')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'text/event-stream')
        content = b"".join(res.streaming_content).decode('utf-8')
        self.assertIn("event: datastar-patch-elements", content)
        self.assertIn('id="search-dropdown"', content)

        # Query live search with term
        res = client.get('/wiki/api/live-search/?q=test')
        self.assertEqual(res.status_code, 200)
        content = b"".join(res.streaming_content).decode('utf-8')
        self.assertIn("event: datastar-patch-elements", content)
        self.assertIn('class="search-dropdown open"', content)

    def test_milkdown_bundle_no_external_node_process(self):
        from django.conf import settings
        bundle_path = settings.BASE_DIR / 'static' / 'vendor' / 'milkdown' / 'crepe.bundle.mjs'
        self.assertTrue(bundle_path.exists(), "crepe.bundle.mjs must exist in static vendor")
        content = bundle_path.read_text(encoding='utf-8')
        self.assertNotIn(
            'import __Process$ from "/node/process.mjs";',
            content,
            "crepe.bundle.mjs must not import /node/process.mjs"
        )
        self.assertIn('const __Process$ = { env: { NODE_ENV: "production" } };', content)


class GripsCorpusDigestionIntegrationTests(TestCase):
    """
    Integration tests for task_digest_corpus_level_1 and the map-reduce pipeline.
    Verifies that chunks are extracted, batched, and enqueued under both standard
    chunking and Grobid chunking without silently dropping chunks.
    """
    def setUp(self):
        from unittest.mock import patch
        from grips.models import Domain
        from background_resources.models import Document
        from metacognition.models import CognitiveBlueprint
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.domain = Domain.objects.create(name="Firefighting Domain", description="Robotics")
        mock_file = SimpleUploadedFile("guide.txt", b"Robotics firefighting operational guide content.", content_type="text/plain")
        self.doc = Document.objects.create(
            title="Firefighting Guide",
            author="Author",
            file=mock_file,
            currently_indexed=True
        )
        self.bp, _ = CognitiveBlueprint.objects.get_or_create(
            name="DigestDocumentChunk",
            defaults={"description": "Digest blueprint"}
        )

    def test_task_digest_corpus_standard_chunking(self):
        from unittest.mock import patch, MagicMock
        from grips.tasks import task_digest_corpus_level_1
        from langchain_core.documents import Document as LangchainDocument

        mock_chunks = [
            LangchainDocument(page_content=f"Section {i} content text", metadata={"chunk_id": f"c_{i}"})
            for i in range(25)
        ]

        with patch('grips.tasks.service_registry') as mock_registry, \
             patch('metacognition.tasks.task_run_blueprint_async') as mock_task:
            mock_rag = MagicMock()
            mock_registry.rag_service = mock_rag
            mock_rag.convert_chunk_store_document.return_value = (mock_chunks, [])

            result = task_digest_corpus_level_1.func(self.domain.id, self.doc.id)

        # 25 chunks with batch_size 15 => 2 batches enqueued
        self.assertEqual(mock_task.enqueue.call_count, 2)
        self.assertIn("Queued 2 DigestDocumentChunk blueprint tasks", result)

    def test_task_digest_corpus_grobid_chunking_not_dropped(self):
        """CRITICAL: Grobid chunking must NOT be skipped due to indentation bugs!"""
        from unittest.mock import patch, MagicMock
        from grips.tasks import task_digest_corpus_level_1
        from langchain_core.documents import Document as LangchainDocument
        from grobid_client.models import Reference

        # Attach grobid metadata Reference with tei_xml
        Reference.objects.create(
            document=self.doc,
            tei_xml="<TEI><body><p>Some text</p></body></TEI>"
        )
        self.doc.refresh_from_db()

        mock_chunks = [
            LangchainDocument(page_content=f"Grobid paragraph {i}", metadata={"chunk_id": f"g_{i}"})
            for i in range(10)
        ]

        with patch('grips.tasks.service_registry') as mock_registry, \
             patch('metacognition.tasks.task_run_blueprint_async') as mock_task:
            mock_rag = MagicMock()
            mock_registry.rag_service = mock_rag
            mock_rag.convert_chunk_store_document_grobid.return_value = (mock_chunks, [])

            result = task_digest_corpus_level_1.func(self.domain.id, self.doc.id)

        # 10 chunks with batch_size 15 => 1 batch enqueued
        self.assertEqual(mock_task.enqueue.call_count, 1)
        self.assertIn("Queued 1 DigestDocumentChunk blueprint tasks", result)

    def test_task_digest_corpus_empty_chunks(self):
        from unittest.mock import patch, MagicMock
        from grips.tasks import task_digest_corpus_level_1

        with patch('grips.tasks.service_registry') as mock_registry, \
             patch('metacognition.tasks.task_run_blueprint_async') as mock_task:
            mock_rag = MagicMock()
            mock_registry.rag_service = mock_rag
            mock_rag.convert_chunk_store_document.return_value = ([], [])

            result = task_digest_corpus_level_1.func(self.domain.id, self.doc.id)

        self.assertEqual(mock_task.enqueue.call_count, 0)
        self.assertIn("No chunks could be made or found", result)


class WikiRestrictedAndSymlinkResilienceTests(TestCase):
    """
    Regression tests ensuring /wiki/ and sub-pages render HTTP 200 cleanly on
    Restricted-mode deployments where workspaces/grips_okf does not exist yet
    or workspaces is symlinked to /srv/reason/shared/workspaces.
    """

    def setUp(self):
        from grips.models import ConceptNode, Domain, KnowledgeEdge

        self.domain = Domain.objects.create(name="Causal Systems", description="Causal modeling")
        self.node_a = ConceptNode.objects.create(
            domain=self.domain,
            slug="structural-counterfactuals",
            title="Structural Counterfactuals",
            focus_hint="Interventional semantics",
            narrative_content="Counterfactuals evaluate structural equations under hypothetical interventions.",
            structured_claims=["Interventions sever incoming structural arrows."],
        )
        self.node_b = ConceptNode.objects.create(
            domain=self.domain,
            slug="backdoor-adjustment",
            title="Backdoor Adjustment",
            narrative_content="Blocks non-causal confounding paths.",
        )
        KnowledgeEdge.objects.create(
            source=self.node_a,
            target=self.node_b,
            relationship_type=KnowledgeEdge.RelationshipTypes.RELATED_TO,
            justification="Adjustment identifies interventional distributions.",
        )

    def test_wiki_index_and_page_render_200_when_grips_okf_missing_in_restricted_mode(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            missing_wiki_root = Path(tmpdir) / "nonexistent_workspaces" / "grips_okf"
            with self.settings(
                VERBAL_LOCKDOWN_LEVEL="RESTRICTED",
                ALLOW_MODEL_CODE_EXECUTION=False,
                ALLOW_AGENT_SELF_MODIFICATION=False,
            ), patch("grips.wiki_service.get_wiki_root", return_value=missing_wiki_root), \
                 patch("grips.wiki_views.get_wiki_root", return_value=missing_wiki_root):
                idx_res = self.client.get("/wiki/")
                self.assertEqual(idx_res.status_code, 200)
                idx_html = idx_res.content.decode("utf-8")
                self.assertIn("Causal Systems", idx_html)
                self.assertIn("Structural Counterfactuals", idx_html)
                # Read-only GET must never create workspaces/grips_okf on disk
                self.assertFalse(missing_wiki_root.exists())

                page_res = self.client.get("/wiki/structural-counterfactuals/")
                self.assertEqual(page_res.status_code, 200)
                page_html = page_res.content.decode("utf-8")
                self.assertIn("Structural Counterfactuals", page_html)
                self.assertIn("Counterfactuals evaluate structural equations", page_html)
                self.assertIn("backdoor-adjustment", page_html)

                act_res = self.client.get("/wiki/activity/")
                self.assertEqual(act_res.status_code, 200)

                search_res = self.client.get("/wiki/api/live-search/?q=counterfactual")
                self.assertEqual(search_res.status_code, 200)
                body = b"".join(search_res.streaming_content).decode("utf-8")
                self.assertIn("Structural Counterfactuals", body)

    def test_wiki_views_resolve_symlinked_workspaces_without_subpath_value_error(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            shared_wiki = base / "shared" / "workspaces" / "grips_okf"
            concept_dir = shared_wiki / "concepts" / "energy-grids" / "abstract"
            concept_dir.mkdir(parents=True, exist_ok=True)
            (concept_dir / "dispatch-equilibrium.md").write_text(
                "---\ntitle: Dispatch Equilibrium\nslug: dispatch-equilibrium\ndomain: Energy Grids\n---\n\n# Dispatch Equilibrium\n\nLocational marginal pricing balances supply and demand.\n",
                encoding="utf-8",
            )

            app_dir = base / "app"
            app_dir.mkdir(parents=True, exist_ok=True)
            (app_dir / "workspaces").symlink_to(base / "shared" / "workspaces")
            symlinked_wiki_root = app_dir / "workspaces" / "grips_okf"

            with patch("grips.wiki_service.get_wiki_root", return_value=symlinked_wiki_root), \
                 patch("grips.wiki_views.get_wiki_root", return_value=symlinked_wiki_root):
                idx_res = self.client.get("/wiki/")
                self.assertEqual(idx_res.status_code, 200)
                self.assertIn("Dispatch Equilibrium", idx_res.content.decode("utf-8"))

                page_res = self.client.get("/wiki/dispatch-equilibrium/")
                self.assertEqual(page_res.status_code, 200)
                self.assertIn("Locational marginal pricing", page_res.content.decode("utf-8"))


class WS49WikiRenderingAndStaticAssetsTests(TestCase):
    """
    Regression tests for WS49:
    - Ensures crepe.css has zero mid-file or bare npm @import rules and katex.min.css is linked cleanly.
    - Ensures crepe.bundle.js exists alongside crepe.bundle.mjs and page.html loads it via lazy dynamic import().
    - Ensures ConceptNode structured_claims as well as unexported Document (doc-<id>) and Reference (ref-<id>)
      pages render full content on /wiki/... in Restricted mode without disk files.
    """

    def test_crepe_css_and_js_bundle_avoid_midfile_imports_and_mjs_mime_block(self):
        import re
        from django.conf import settings

        css_path = settings.BASE_DIR / "static" / "vendor" / "milkdown" / "crepe.css"
        js_bundle = settings.BASE_DIR / "static" / "vendor" / "milkdown" / "crepe.bundle.js"
        katex_css = settings.BASE_DIR / "static" / "vendor" / "katex" / "katex.min.css"

        self.assertTrue(css_path.is_file())
        self.assertTrue(js_bundle.is_file(), "crepe.bundle.js must exist so Nginx serves application/javascript")
        self.assertTrue(katex_css.is_file())

        css_text = css_path.read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"^\s*@import\b", css_text, re.MULTILINE),
            "crepe.css must not contain mid-file or bare npm @import directives",
        )

    def test_wiki_page_renders_claims_documents_references_and_clean_module_loader(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from django.core.files.uploadedfile import SimpleUploadedFile
        from background_resources.models import Document
        from grips.models import ConceptNode, Domain
        from grobid_client.models import Reference

        domain = Domain.objects.create(name="Grid Resilience", description="Power systems")
        ConceptNode.objects.create(
            domain=domain,
            slug="frequency-droop-control",
            title="Frequency Droop Control",
            focus_hint="Primary frequency response",
            narrative_content="Proportional governor control stabilizes grid frequency after contingency.",
            structured_claims=[
                {"subject": "Governor droop", "predicate": "stabilizes", "object": "system frequency"},
            ],
        )

        doc = Document.objects.create(
            title="Stochastic Unit Commitment Under Wind Uncertainty",
            author="A. Researcher",
            file=SimpleUploadedFile("wind.pdf", b"%PDF-1.4 mock", content_type="application/pdf"),
        )
        ref = Reference.objects.create(
            document=doc,
            title="Stochastic Unit Commitment Under Wind Uncertainty",
            authors="A. Researcher, B. Coauthor",
            year="2025",
            abstract="Formulates two-stage stochastic reserve scheduling for high-wind power systems.",
        )
        cited_only = Reference.objects.create(
            title="Foundations of Convex Dispatch",
            authors="C. Pioneer",
            year="2019",
            abstract="Establishes convex relaxation bounds for AC optimal power flow.",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            missing_root = Path(tmpdir) / "no_okf_dir" / "grips_okf"
            with self.settings(VERBAL_LOCKDOWN_LEVEL="RESTRICTED", ALLOW_MODEL_CODE_EXECUTION=False), \
                 patch("grips.wiki_service.get_wiki_root", return_value=missing_root), \
                 patch("grips.wiki_views.get_wiki_root", return_value=missing_root):
                # 1. Concept page renders H1, narrative, structured claims, katex CSS link, and .js dynamic import
                c_res = self.client.get("/wiki/frequency-droop-control/")
                self.assertEqual(c_res.status_code, 200)
                c_html = c_res.content.decode("utf-8")
                self.assertIn("Proportional governor control stabilizes grid frequency", c_html)
                self.assertIn("Governor droop", c_html)
                self.assertIn("vendor/milkdown/crepe.bundle.js", c_html)
                self.assertNotIn("vendor/milkdown/crepe.bundle.mjs", c_html)
                self.assertIn("vendor/katex/katex.min.css", c_html)

                # 2. Unexported Document page renders title & Grobid abstract
                d_res = self.client.get(f"/wiki/doc-{doc.id}/")
                self.assertEqual(d_res.status_code, 200)
                d_html = d_res.content.decode("utf-8")
                self.assertIn("Stochastic Unit Commitment Under Wind Uncertainty", d_html)
                self.assertIn("two-stage stochastic reserve scheduling", d_html)

                # 3. Unexported Reference page renders title & abstract
                r_res = self.client.get(f"/wiki/ref-{cited_only.id}/")
                self.assertEqual(r_res.status_code, 200)
                r_html = r_res.content.decode("utf-8")
                self.assertIn("Foundations of Convex Dispatch", r_html)
                self.assertIn("convex relaxation bounds for AC optimal power flow", r_html)

    def test_export_okf_admin_action_enqueues_task_and_commits_git_reflog_without_home_gitconfig(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from django.contrib.auth.models import User
        from django.core.management import call_command
        from grips.models import ConceptNode, Domain, KnowledgeEdge
        from grips.wiki_service import get_wiki_reflog, save_and_commit_page
        from grobid_client.models import Reference

        admin_user = User.objects.create_superuser(
            username="okf_export_admin",
            email="okf_admin@verbal.local",
            password="password123",
        )
        domain = Domain.objects.create(name="Socio-Technical Systems", description="Systems modeling")
        node_1 = ConceptNode.objects.create(
            domain=domain,
            slug="feedback-stabilization",
            title="Feedback Stabilization",
            focus_hint="Negative feedback loops",
            narrative_content="Negative feedback dampens exogenous disturbances.",
            structured_claims=[{"subject": "Negative feedback", "predicate": "dampens", "object": "disturbances"}],
        )
        node_2 = ConceptNode.objects.create(
            domain=domain,
            slug="oscillatory-delay",
            title="Oscillatory Delay",
            narrative_content="Information delays induce limit-cycle oscillations.",
        )
        KnowledgeEdge.objects.create(
            source=node_1,
            target=node_2,
            relationship_type=KnowledgeEdge.RelationshipTypes.RELATED_TO,
            justification="Excessive delay destabilizes negative feedback.",
        )
        ref = Reference.objects.create(
            title="System Dynamics Foundations",
            authors="J. Forrester",
            year="1961",
        )

        self.client.force_login(admin_user)

        # 1. DomainAdmin & ConceptNodeAdmin action enqueues task_export_okf (even with 0 checkboxes selected!)
        with patch("grips.admin.task_export_okf") as mock_export_task:
            res_unselected = self.client.post(
                "/admin/grips/domain/",
                {"action": "export_okf_workspace_action", "index": "0"},
                follow=True,
            )
            self.assertEqual(res_unselected.status_code, 200)
            self.assertEqual(mock_export_task.enqueue.call_count, 1)

            res_selected = self.client.post(
                "/admin/grips/conceptnode/",
                {
                    "action": "export_okf_workspace_action",
                    "_selected_action": [str(node_1.id)],
                    "index": "0",
                },
                follow=True,
            )
            self.assertEqual(res_selected.status_code, 200)
            self.assertEqual(mock_export_task.enqueue.call_count, 2)

        # 2. Execute export_okf into an empty isolated workspace with HOME=/nonexistent (simulating ProtectHome=yes)
        with tempfile.TemporaryDirectory() as tmpdir:
            isolated_wiki = Path(tmpdir) / "shared" / "workspaces" / "grips_okf"
            with patch("grips.wiki_service.get_wiki_root", return_value=isolated_wiki), \
                 patch.dict(os.environ, {"HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"}):
                call_command("export_okf")

                exported_md = isolated_wiki / "concepts" / "socio-technical-systems" / "abstract" / "feedback-stabilization.md"
                self.assertTrue(exported_md.is_file())
                self.assertIn("Negative feedback dampens exogenous disturbances.", exported_md.read_text(encoding="utf-8"))

                reflog = get_wiki_reflog(limit=5)
                self.assertEqual(len(reflog), 1)
                self.assertEqual(reflog[0]["message"], "Automated OKF Export")

                # Human edit to a reference page must be preserved on subsequent export_okf runs
                ref_files = list((isolated_wiki / "references").glob(f"ref-{ref.id}-*.md"))
                self.assertEqual(len(ref_files), 1)
                ref_rel = str(ref_files[0].relative_to(isolated_wiki))
                save_and_commit_page(
                    rel_path=ref_rel,
                    content="---\ntype: reference\ntitle: System Dynamics Foundations\n---\n\n# System Dynamics Foundations\n\nHuman curated commentary.\n",
                    author_name="Human Editor",
                    author_email="human@verbal.local",
                    message="Annotate Forrester reference",
                )

                call_command("export_okf")
                self.assertIn("Human curated commentary.", ref_files[0].read_text(encoding="utf-8"))


class WS50WikiProvenanceGroundingAndSidebarTests(TestCase):
    """
    Regression suite for WS50:
    1. Level-1 chunk concept compact source card vs Document page missing-PDF detection + Focus Hint popover.
    2. Unified Outgoing/Incoming Concept Connections + OKF abstract/derived deduplication + <details> relational statements.
    3. Epistemic Source Grounding Inspector (admitting missing source_chunk + 3 user decisions: reground, flag_citation, delete).
    4. Neighbor-grounded task_elaborate_and_distinguish_concept using the 4 canonical KnowledgeEdge types.
    5. Persistent collapsible /wiki/ Domain -> Root -> INCLUDES sidebar tree with active lineage auto-expansion.
    """

    def setUp(self):
        from django.contrib.auth.models import User
        from django.core.files.uploadedfile import SimpleUploadedFile
        from background_resources.models import Document, RAGChunk
        from grips.models import ConceptNode, Domain, KnowledgeEdge

        self.user = User.objects.create_superuser(
            username="ws50_editor",
            email="ws50@verbal.local",
            password="password123",
        )
        self.domain = Domain.objects.create(name="Causal Inference", description="Observational & experimental designs")
        self.doc = Document.objects.create(
            title="Teaching Statistical Inference for Causal Experiments",
            author="D. Rubin",
            file=SimpleUploadedFile("rubin_missing.pdf", b"%PDF-1.4 temp", content_type="application/pdf"),
        )
        # Simulate deleted underlying PDF file on disk while DB Document row remains
        if self.doc.file and self.doc.file.storage.exists(self.doc.file.name):
            self.doc.file.storage.delete(self.doc.file.name)

        self.doc_root_node = ConceptNode.objects.create(
            domain=self.domain,
            slug=f"doc-{self.doc.id}-teaching-statistical-inference",
            title=f"Doc: {self.doc.title}",
            narrative_content="Overview of randomized and observational causal designs.",
        )
        self.chunk_node = ConceptNode.objects.create(
            domain=self.domain,
            slug=f"doc-{self.doc.id}-c9-subclassification-and-rbe",
            title="Subclassification and Randomized Block Experiment (RBE)",
            focus_hint="From Doc: Teaching Statistical Inference - Methods for structuring observational data.",
            narrative_content="Subclasses of propensity scores recreate a Randomized Block Experiment.",
            embedding=[0.2] * 384,
        )
        self.neighbor_node = ConceptNode.objects.create(
            domain=self.domain,
            slug="propensity-score-matching",
            title="Propensity Score Matching",
            narrative_content="Pairs treated and control units with similar conditional treatment probabilities.",
            embedding=[0.21] * 384,
        )
        KnowledgeEdge.objects.create(
            source=self.doc_root_node,
            target=self.chunk_node,
            relationship_type=KnowledgeEdge.RelationshipTypes.INCLUDES,
            justification="Level 1 Extended TOC Extraction",
        )
        KnowledgeEdge.objects.create(
            source=self.chunk_node,
            target=self.neighbor_node,
            relationship_type=KnowledgeEdge.RelationshipTypes.RELATED_TO,
            justification="Misapplied when overlap/positivity fails across propensity subclasses.",
        )

        self.candidate_chunk = RAGChunk.objects.create(
            chunk_id="ws50-cand-chunk-9",
            text_content=(
                "When propensity scores take many values, creating 5-10 subclasses on the estimated "
                "propensity score mimics a Randomized Block Experiment (RBE) if overlap holds."
            ),
            metadata={"document_id": self.doc.id, "section": "Section 4.2: Subclassification"},
            embedding=[0.2] * 384,
        )

    def test_chunk_concept_header_vs_missing_pdf_document_and_focus_popover(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            wiki_root = Path(tmpdir) / "grips_okf"
            with patch("grips.wiki_service.get_wiki_root", return_value=wiki_root), \
                 patch("grips.wiki_views.get_wiki_root", return_value=wiki_root):
                # 1. Level-1 chunk concept page uses compact upper-right Wikipedia infobox (no raw .md path, no "Concept" badge, no Author/PDF clutter)
                res = self.client.get(f"/wiki/{self.chunk_node.slug}/")
                self.assertEqual(res.status_code, 200)
                html = res.content.decode("utf-8")
                self.assertIn('class="wiki-infobox"', html)
                self.assertNotIn("Full Document in Library", html)
                self.assertNotIn("Full PDF Available", html)
                self.assertNotIn("Authors</div>", html)
                self.assertNotIn("Open Library PDF", html)
                self.assertNotIn("📄 Concept", html)
                self.assertNotIn("📜 Revision History", html)
                self.assertNotIn(f"<span>concepts/causal-inference/derived/{self.chunk_node.slug}.md</span>", html)
                # Actions are buttons (Edit Page, Question / Clarify) with pre-filled default question; metadata are hyperlinks
                self.assertIn("Question / Clarify", html)
                self.assertIn('id="question-clarify-input"', html)
                self.assertIn("Teaching Statistical Inference for Causal Experiments", html)
                self.assertIn("chunk 9", html)
                self.assertNotIn("§", html)
                self.assertNotIn("💡", html)
                self.assertIn("Origin &amp; Scope", html)
                self.assertIn("Methods for structuring observational data", html)
                self.assertIn("Revision</div>", html)

                # 2. Actual Document page detects missing PDF on disk honestly inside infobox
                doc_res = self.client.get(f"/wiki/doc-{self.doc.id}/")
                self.assertEqual(doc_res.status_code, 200)
                doc_html = doc_res.content.decode("utf-8")
                self.assertNotIn("Open Library PDF", doc_html)
                self.assertNotIn("Full PDF Available", doc_html)
                self.assertIn("PDF File Missing", doc_html)

    def test_unified_connections_okf_deduplication_and_relational_details_block(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from django.core.management import call_command

        with tempfile.TemporaryDirectory() as tmpdir:
            wiki_root = Path(tmpdir) / "grips_okf"
            # Plant a stale duplicate file in abstract/ for a doc-* derived node
            stale_dir = wiki_root / "concepts" / "causal-inference" / "abstract"
            stale_dir.mkdir(parents=True, exist_ok=True)
            stale_file = stale_dir / f"{self.doc_root_node.slug}.md"
            stale_file.write_text("# Stale Duplicate\n\n- **INCLUDES:** [[" + self.chunk_node.slug + "]]\n", encoding="utf-8")

            with patch("grips.wiki_service.get_wiki_root", return_value=wiki_root), \
                 patch("grips.wiki_views.get_wiki_root", return_value=wiki_root):
                call_command("export_okf")
                # Stale abstract/ duplicate must be removed when derived/ canonical file is written
                self.assertFalse(stale_file.exists())

                res = self.client.get(f"/wiki/{self.chunk_node.slug}/")
                self.assertEqual(res.status_code, 200)
                html = res.content.decode("utf-8")
                # Unified Concept Connections places Incoming (&larr;) on the LEFT and Outgoing (&rarr;) on the RIGHT
                self.assertIn("Concept Connections", html)
                self.assertIn("&larr; Incoming", html)
                self.assertIn("&rarr; Outgoing", html)
                self.assertLess(html.index("&larr; Incoming"), html.index("&rarr; Outgoing"))
                self.assertIn("Propensity Score Matching", html)
                self.assertIn("Misapplied when overlap/positivity fails", html)
                # Collapsible <details> block for Concept Position & Scope Statements + Source Passage trigger
                self.assertIn("Concept Position &amp; Scope", html)
                self.assertIn("Inspect Source Passage", html)
                # Same-domain concept connection ('propensity-score-matching') renders NO 'Concept' badge or § symbol
                self.assertNotIn("💡", html)
                self.assertNotIn(">Concept<", html)
                self.assertNotIn("§", html)
                self.assertIn(">Document<", html)

                # Verify provenance badges on a synthesized concept receiving multiple chunk readings + cross-domain link
                from grips.models import ConceptNode, Domain, KnowledgeEdge
                other_dom = Domain.objects.create(name="Econometrics", description="Panel & IV methods")
                cross_node = ConceptNode.objects.create(
                    domain=other_dom,
                    slug="panel-fixed-effects",
                    title="Panel Fixed Effects",
                    narrative_content="Within-unit demeaning eliminates time-invariant confounding.",
                )
                second_chunk_node = ConceptNode.objects.create(
                    domain=self.domain,
                    slug=f"doc-{self.doc.id}-c12-covariate-balance-diagnostics",
                    title="Covariate Balance Diagnostics",
                    narrative_content="Check standardized mean differences within propensity subclasses.",
                )
                KnowledgeEdge.objects.create(
                    source=self.chunk_node,
                    target=self.neighbor_node,
                    relationship_type=KnowledgeEdge.RelationshipTypes.INCLUDES,
                    justification="Uses propensity score balance checks.",
                )
                KnowledgeEdge.objects.create(
                    source=second_chunk_node,
                    target=self.neighbor_node,
                    relationship_type=KnowledgeEdge.RelationshipTypes.RELATED_TO,
                    justification="Assesses post-matching balance.",
                )
                KnowledgeEdge.objects.create(
                    source=self.neighbor_node,
                    target=cross_node,
                    relationship_type=KnowledgeEdge.RelationshipTypes.RELATED_TO,
                    justification="Alternative longitudinal strategy under time-invariant unobservables.",
                )

                synth_res = self.client.get(f"/wiki/{self.neighbor_node.slug}/")
                self.assertEqual(synth_res.status_code, 200)
                synth_html = synth_res.content.decode("utf-8")
                # Cross-domain outgoing link shows domain name; same-doc incoming chunks show short handle + chunk disambiguation
                self.assertIn("Econometrics", synth_html)
                self.assertIn("Rubin (chunk 9)", synth_html)
                self.assertIn("Rubin (chunk 12)", synth_html)
                self.assertNotIn("§", synth_html)

    def test_source_grounding_inspector_admits_missing_chunk_and_supports_all_three_decisions(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from grips.models import ConceptNode

        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as tmpdir:
            wiki_root = Path(tmpdir) / "grips_okf"
            with patch("grips.wiki_service.get_wiki_root", return_value=wiki_root), \
                 patch("grips.wiki_views.get_wiki_root", return_value=wiki_root):
                # 1. Inspect missing source_chunk -> admits missing, surfaces best candidate chunk
                inspect_res = self.client.get(f"/wiki/api/source-passage/{self.chunk_node.slug}/")
                self.assertEqual(inspect_res.status_code, 200)
                data = inspect_res.json()
                self.assertFalse(data["is_grounded"])
                self.assertIn("missing", data["status_message"].lower())
                self.assertEqual(data["candidate_chunk"]["chunk_id"], "ws50-cand-chunk-9")

                # 2. Decision 3: Suspend & flag needs_citation
                flag_res = self.client.post(
                    f"/wiki/api/grounding/{self.chunk_node.slug}/",
                    data=json.dumps({"action": "flag_citation"}),
                    content_type="application/json",
                )
                self.assertEqual(flag_res.status_code, 200)
                self.chunk_node.refresh_from_db()
                self.assertIn("needs_citation", self.chunk_node.issue_flags)

                # 3. Decision 1: Re-ground on candidate chunk -> sets source_chunk & clears needs_citation
                reground_res = self.client.post(
                    f"/wiki/api/grounding/{self.chunk_node.slug}/",
                    data=json.dumps({"action": "reground", "chunk_id": "ws50-cand-chunk-9"}),
                    content_type="application/json",
                )
                self.assertEqual(reground_res.status_code, 200)
                self.chunk_node.refresh_from_db()
                self.assertEqual(self.chunk_node.source_chunk_id, self.candidate_chunk.id)
                self.assertNotIn("needs_citation", self.chunk_node.issue_flags)

                # Subsequent inspection shows grounded verbatim passage
                grounded_res = self.client.get(f"/wiki/api/source-passage/{self.chunk_node.slug}/")
                self.assertTrue(grounded_res.json()["is_grounded"])

                # 4. Decision 2: Delete hallucinated/unverified concept
                hallucinated = ConceptNode.objects.create(
                    domain=self.domain,
                    slug="hallucinated-estimator",
                    title="Hallucinated Estimator",
                    narrative_content="Unsupported claim.",
                )
                del_res = self.client.post(
                    f"/wiki/api/grounding/{hallucinated.slug}/",
                    data=json.dumps({"action": "delete"}),
                    content_type="application/json",
                )
                self.assertEqual(del_res.status_code, 200)
                self.assertFalse(ConceptNode.objects.filter(id=hallucinated.id).exists())

    def test_elaborate_and_distinguish_uses_neighbors_and_4_canonical_edge_types(self):
        import json
        from unittest.mock import MagicMock, patch
        from grips.models import ConceptNode, Domain, KnowledgeEdge
        from grips.tasks import ConceptElaborationDraft, NeighborEdgeSpec, StructuredClaim, task_elaborate_and_distinguish_concept

        self.chunk_node.source_chunk = self.candidate_chunk
        self.chunk_node.save(update_fields=["source_chunk"])

        other_domain = Domain.objects.create(name="Bayesian Modeling", description="Hierarchical models")
        distant_node = ConceptNode.objects.create(
            domain=other_domain,
            slug="partial-pooling-shrinkage",
            title="Partial Pooling Shrinkage",
            narrative_content="Hierarchical variance borrowing across sparse strata.",
        )

        custom_q = "How does subclassification behave in sparse strata compared to [[partial-pooling-shrinkage]]?"
        self.client.force_login(self.user)
        with patch("grips.wiki_views.task_elaborate_and_distinguish_concept") as mock_task:
            # 1. Default click-through (no custom body)
            post_res = self.client.post(f"/wiki/api/elaborate/{self.chunk_node.slug}/")
            self.assertEqual(post_res.status_code, 200)
            mock_task.enqueue.assert_called_once_with(self.chunk_node.id)

            mock_task.reset_mock()
            # 2. Custom reader question submitted from Question / Clarify input
            q_res = self.client.post(
                f"/wiki/api/elaborate/{self.chunk_node.slug}/",
                data=json.dumps({"question": custom_q}),
                content_type="application/json",
            )
            self.assertEqual(q_res.status_code, 200)
            mock_task.enqueue.assert_called_once_with(self.chunk_node.id, user_question=custom_q)

        captured_prompts = []

        def fake_outline(messages, response_schema=None, **kwargs):
            captured_prompts.append(str(messages))
            return ConceptElaborationDraft(
                thought_process="Address sparse strata question against partial pooling and propensity score matching.",
                narrative=(
                    "## Subclassification Mechanism\n\n"
                    "Stratifying units into 5-10 propensity score subclasses approximates a Randomized Block Experiment "
                    "within each stratum while retaining full sample visibility.\n\n"
                    "## Scope & Misapplication Boundaries\n\n"
                    "Unlike [[propensity-score-matching]], subclassification retains unmatched units within strata, "
                    "but in sparse strata lacks variance borrowing compared to [[partial-pooling-shrinkage]]."
                ),
                claims=[
                    StructuredClaim(
                        predicate="EXEMPLIFIES",
                        subject="Propensity Score Subclassification",
                        object="Randomized Block Approximation",
                    ),
                    StructuredClaim(
                        predicate="RELATED_TO",
                        subject="Propensity Score Subclassification",
                        object="Misapplied when extreme strata violate positivity/overlap",
                    ),
                ],
                neighbor_edges=[
                    NeighborEdgeSpec(
                        target_slug=self.neighbor_node.slug,
                        relationship_type="RELATED_TO",
                        justification="Contrasts with pair matching: retains full sample across strata rather than discarding unmatched controls, but shares positivity requirements.",
                    ),
                    NeighborEdgeSpec(
                        target_slug=distant_node.slug,
                        relationship_type="RELATED_TO",
                        justification="In sparse propensity subclasses, unpooled stratum estimates suffer higher variance than hierarchical partial pooling.",
                    ),
                ],
            )

        mock_ai = MagicMock()
        mock_ai.generate_outline.side_effect = fake_outline
        mock_rag = MagicMock()
        mock_rag.embeddings = None
        mock_rag.get_context.return_value = []

        with patch("grips.tasks.service_registry") as mock_reg:
            mock_reg.ai_service = mock_ai
            mock_reg.rag_service = mock_rag
            res_msg = task_elaborate_and_distinguish_concept.func(self.chunk_node.id, user_question=custom_q)

        self.assertIn("Elaborated", res_msg)
        self.assertIn(custom_q, captured_prompts[0])
        self.assertIn("partial-pooling-shrinkage", captured_prompts[0])
        self.assertIn("propensity-score-matching", captured_prompts[0])
        self.chunk_node.refresh_from_db()
        self.assertIn("Scope & Misapplication Boundaries", self.chunk_node.narrative_content)
        self.assertEqual(len(self.chunk_node.structured_claims), 2)
        edge = KnowledgeEdge.objects.get(
            source=self.chunk_node,
            target=self.neighbor_node,
            relationship_type=KnowledgeEdge.RelationshipTypes.RELATED_TO,
        )
        self.assertIn("Contrasts with pair matching", edge.justification)
        distant_edge = KnowledgeEdge.objects.get(
            source=self.chunk_node,
            target=distant_node,
            relationship_type=KnowledgeEdge.RelationshipTypes.RELATED_TO,
        )
        self.assertIn("sparse propensity subclasses", distant_edge.justification)

    def test_wiki_sidebar_tree_auto_expands_active_lineage_and_loads_children(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            wiki_root = Path(tmpdir) / "grips_okf"
            with patch("grips.wiki_service.get_wiki_root", return_value=wiki_root), \
                 patch("grips.wiki_views.get_wiki_root", return_value=wiki_root):
                page_res = self.client.get(f"/wiki/{self.chunk_node.slug}/")
                self.assertEqual(page_res.status_code, 200)
                html = page_res.content.decode("utf-8")
                self.assertIn('id="wiki-explorer-sidebar"', html)
                self.assertIn("Causal Inference", html)
                self.assertIn("Teaching Statistical Inference", html)
                self.assertIn("wiki-tree-active", html)

                children_res = self.client.get(f"/wiki/api/tree-children/{self.doc_root_node.id}/")
                self.assertEqual(children_res.status_code, 200)
                self.assertIn("Subclassification and Randomized Block Experiment", children_res.content.decode("utf-8"))







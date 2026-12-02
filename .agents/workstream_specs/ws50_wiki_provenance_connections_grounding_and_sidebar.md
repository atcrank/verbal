# WS50: Grips Wiki Source Provenance, Relational Scope Statements, Epistemic Grounding Inspector, Unified Connections, and Explorer Sidebar

**Date**: 2026-12-02  
**Branch**: `feat/ws50-wiki-provenance-connections-grounding-and-sidebar`  
**Status**: Completed  

## 1. Problem Statement & User Feedback Alignment

Inspection of `/wiki/doc-14-c9-subclassification-and-randomized-block-experiment-/` surfaced six UX, data-integrity, and epistemic-rigor issues:

1. **Misapplied Document Header & Missing PDF Verification (Point 1)**:
   - `re.search(r'doc-(\d+)', slug)` in `grips/wiki_service.py` matched Level-1 chunk concept slugs (`doc-14-c9-...`, `type: concept`), falsely setting `is_reference = True` and `is_full_document = True`, rendering a full Document/Author/PDF banner on a single-sentence concept page, and never checking `doc.file.storage.exists(doc.file.name)` (`DOC14`'s PDF was absent on disk).
   - **Agreed Design**: Keep a compact **Source Document** strip on Level-1 chunk concepts (Title + link to parent Document wiki page + Chunk/Section badge, hiding Author/Year/PDF controls there); show the full Document/Author/PDF card only on actual `document`/`reference` pages, checking `storage.exists()` and displaying a clear `⚠️ PDF File Missing on Disk` badge + Admin restore link when the file is absent.
2. **Focus Hint Prominence (Point 5)**:
   - Replace the full-width teal `🎯 Focus Hint` highlight banner with a compact `ℹ️ Origin & Scope` tooltip/popover disclosure chip in the header metadata row.
3. **Duplicate / Unclear Incoming Links & Missing Outgoing Symmetry (Points 2 & 3)**:
   - Duplicate backlinks on `doc-14-c9-...` arose from stale duplicate OKF `.md` files across `abstract/` and `derived/` plus raw Markdown snippet scraping instead of typed `KnowledgeEdge` metadata.
   - **Agreed Design**: Build a unified **`🔗 Concept Connections`** panel with symmetric **Outgoing** and **Incoming** groups, typed relationship badges (`DEPENDS_ON`, `INCLUDES`, `EXEMPLIFIES`, `RELATED_TO`), justification text, clear node-role / chunk badges (`📄 Document Root`, `§ Chunk c9`, `💡 Domain Concept`), and automatic deduplication of stale `abstract/` vs `derived/` OKF files during `export_okf` and read queries.
4. **Relational / Boundary Statements, Source Passage Popup & Neighbor-Grounded Elaboration (Point 4)**:
   - **Agreed Design**:
     - Keep the 4 canonical `KnowledgeEdge` types (`DEPENDS_ON`, `INCLUDES`, `EXEMPLIFIES`, `RELATED_TO`) without schema bloat, storing nuanced scope/contrast/misapplication phrasing in `structured_claims` and `KnowledgeEdge.justification`.
     - Render a collapsible `<details>` **`🧭 Concept Position & Scope Statements`** block beneath the narrative presenting natural-language, wiki-linked statements synthesized from `structured_claims` + `KnowledgeEdge`s, alongside a **`📖 Inspect Source Passage`** popup trigger.
     - **Epistemic Source Grounding Inspector (`GET /wiki/api/source-passage/<slug>/` + `POST /wiki/api/grounding/<slug>/`)**:
       - When `source_chunk` is present: display the verbatim `RAGChunk` passage and provenance metadata.
       - When `source_chunk` is `NULL`: explicitly admit the source passage link is missing (and whether the parent `Document` PDF is missing on disk), present the best-matching candidate `RAGChunk` (scoped to parent `Document` first, then domain/global PGVector/lexical match), and offer three explicit epistemic actions:
         1. **✅ Re-ground on this Chunk** (`reground`: binds `node.source_chunk`, clears `needs_citation` flag, syncs OKF markdown if present).
         2. **🗑️ Delete Unverified Concept** (`delete`: deletes `ConceptNode` + removes/commits `.md` file in `workspaces/grips_okf`).
         3. **⏸️ Suspend & Restore Source Document** (`flag_citation`: adds `needs_citation` to `node.issue_flags` and surfaces a direct Admin link to restore/upload the source document).
     - **On-Demand Neighbor-Grounded Elaboration (`POST /wiki/api/elaborate/<slug>/` -> `task_elaborate_and_distinguish_concept`)**:
       - Feeds the LLM the concept's grounded passage (or RAG context) **plus its top PGVector-nearest neighbor `ConceptNode`s** so thin 1-sentence chunk summaries are enriched with concrete distinctions, prerequisites, and misapplication boundaries against real concepts in the graph.
5. **Persistent Collapsible Left Navigation Sidebar Across `/wiki/` (Point 6)**:
   - Reuse `demo_ui`'s `Domain -> Root Concepts -> expandable INCLUDES children` tree in `templates/grips/wiki/base_wiki.html` (`GET /wiki/api/tree-children/<concept_id>/`):
     - Caret toggle expands/collapses `INCLUDES` sub-concepts lazily; clicking the concept title navigates directly to `/wiki/<slug>/`.
     - Auto-expands the active page's `Domain` and ancestor `INCLUDES` chain, highlighting the current page.

## 2. Implementation Plan

1. **Service & Task Layer (`grips/wiki_service.py`, `grips/tasks.py`, `grips/management/commands/export_okf.py`)**:
   - Fix `is_reference` / `is_full_document` classification and `storage.exists()` check in `get_page_content_and_sha()`; add `source_document` info for Level-1 chunk concepts (`doc-<id>-c<N>-...` or parent `Document` TOC edge).
   - Add `build_concept_connections(node_or_slug, backlinks)` returning deduplicated, typed `outgoing_connections` and `incoming_connections` with chunk/role badges, plus `build_relational_statements(node_or_frontmatter, connections)` producing readable linked statements.
   - Add `inspect_concept_source_grounding(slug)` and `apply_concept_grounding_decision(slug, action, chunk_pk=None, author_name=..., author_email=...)`.
   - Add `get_wiki_sidebar_tree(active_slug=None)` and `get_wiki_concept_children(concept_id, active_slug=None)`.
   - Add `@task def task_elaborate_and_distinguish_concept(concept_id: int)` in `grips/tasks.py` using PGVector nearest-neighbor `ConceptNode`s and the 4 canonical `RelationshipTypes`.
   - Deduplicate stale `abstract/` vs `derived/` `<slug>.md` files in `export_okf.py`.
2. **Views, URLs & Templates (`grips/wiki_views.py`, `grips/wiki_urls.py`, `templates/grips/wiki/base_wiki.html`, `templates/grips/wiki/page.html`, `templates/grips/wiki/partials/`)**:
   - Add sidebar context to all HTML wiki views (`wiki_index`, `wiki_page`, `wiki_history`, `wiki_activity`, `wiki_graph`, `wiki_reading_list`, `wiki_synthesis_matrix`).
   - Add endpoints: `wiki_tree_children`, `wiki_source_passage`, `wiki_grounding_action`, `wiki_elaborate_concept`.
   - Update `base_wiki.html` (collapsible left Domain/Concept Explorer sidebar) and `page.html` (compact Level-1 source card, `ℹ️ Origin & Scope` popover, `<details>` relational statements + `📖 Inspect Source Passage` modal with 3 epistemic actions, `✨ Elaborate & Distinguish` button, and unified 2-column `🔗 Concept Connections` panel).


## 3. Post-Review UX & Workflow Refinements

1. **User-Driven `💬 Question / Clarify` Input (Replacing Blind One-Click Elaboration)**:
   - Replace the fire-and-forget `Elaborate & Distinguish` trigger with a `💬 Question / Clarify` button that opens an input box pre-filled with a sensible default question (allowing immediate click-through) while letting readers ask specific questions about potential misunderstandings or distant concept connections.
   - Extend `POST /wiki/api/elaborate/<slug>/` (`{"question": "..."}`) and `task_elaborate_and_distinguish_concept(concept_id, user_question="")` to retrieve both local neighbors and cross-domain/keyword/PGVector matches for the reader's question so distant connections can be resolved and linked.
2. **Spatial Column Ordering in `🔗 Concept Connections`**:
   - Place `&larr; Incoming` in the **left** column and `&rarr; Outgoing` in the **right** column to match the directional arrow semantics.
3. **Wikipedia-Style Upper-Right Article Meta Infobox**:
   - Remove the raw `.md` file path breadcrumb (`Wiki / concepts/.../*.md`) and the redundant generic `Concept` badge.
   - Consolidate article metadata and controls into a compact upper-right floated `.wiki-infobox`:
     - Only genuine actions (`✏️ Edit Page`, `💬 Question / Clarify`) render as buttons.
     - Metadata items (`Domain`, `Source` + chunk label, `Origin & Scope` disclosure, Literature Reference fields/PDF links, and a unified `Revision` link combining commit SHA, timestamp, and revision history) render as compact text with hyperlinks.
4. **Non-Default Connection Provenance Badges & Emoji-Free `/wiki/` Typography**:
   - Remove noisy `💡 Concept` and pseudo-academic `§ c16` badges on Incoming/Outgoing connection cards and sidebar nodes.
   - Display a secondary badge on connection cards **only when non-default**:
     - Blank (`""`) for concepts in the same domain.
     - Cross-domain name when a linked concept belongs to a different domain.
     - Short source document citation/title (`Author (Year)` or concise document title, plus real Grobid section heading if present, appending `(chunk N)` only to disambiguate multiple readings from the same document in the same list).
     - Plain `Document` or `Reference` for whole-document roots and bibliography records.
   - Strip decorative pictographic emojis across `/wiki/` templates (`base_wiki.html`, `page.html`, `index.html`, `graph.html`, `activity.html`, `history.html`, `research_reading.html`, `synthesis_matrix.html`) in favor of clean typography.

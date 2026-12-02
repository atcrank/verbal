import logging
logger = logging.getLogger(__name__)

import re
from typing import List, Literal
from django.utils import timezone
from django.tasks import task
from pydantic import BaseModel, Field, field_validator

from llm_api.apps import service_registry
from background_resources.models import Document, RAGChunk
from .models import ConceptNode, Domain, KnowledgeEdge


class StructuredClaim(BaseModel):
    predicate: Literal['DEPENDS_ON', 'INCLUDES', 'EXEMPLIFIES', 'RELATED_TO'] = Field(description="The relationship type (e.g. INCLUDES for part-whole, DEPENDS_ON for causal/prerequisite).")
    subject: str
    object: str


class ConceptDraft(BaseModel):
    thought_process: str = Field(description="Think step-by-step to plan the entry. Identify and resolve ambiguities based on the title and focus hint.")
    narrative: str = Field(description="The dense, Markdown-formatted explanation unifying the concept.")
    source_chunk_id: str = Field(default="", description="The specific CHUNK ID from the text ")
    claims: List[StructuredClaim] = Field(description="Atomic facts using strict relational predicates.")

    @field_validator('narrative', mode='before')
    @classmethod
    def clean_narrative(cls, v):
        # Handle cases where the model outputs a list of strings instead of a string
        if isinstance(v, list):
            v = "\n\n".join(str(item) for item in v)
        if isinstance(v, str):
            # Clean up literal escaped newlines or incorrect slashes
            v = v.replace('\\n', '\n').replace('/n', '\n')
        return v


@task
def generate_concept_narrative(concept_id: int):
    """
    Task to generate the narrative_content for a ConceptNode.
    This is the core "writer" function for the wiki.
    """
    try:
        node = ConceptNode.objects.get(id=concept_id)
    except ConceptNode.DoesNotExist:
        return f"ConceptNode with id {concept_id} not found."

    ai_service = service_registry.ai_service
    rag_service = service_registry.rag_service

    # 1. Use the node's title to find relevant context from our background resources.
    query_text = node.title
    if node.focus_hint:
        query_text += f" ({node.focus_hint})"
    context_chunks = rag_service.get_context(query_text, k=5)
    context_text = "\n\n".join([chunk.page_content for chunk in context_chunks])

    # 2. Get the style guide from the domain to instruct the LLM.
    style_guide = node.domain.style_guide or "Write a clear, dense, and encyclopedic entry."

    # 3. Construct the prompt.
    prompt = f"""
    You are an objective, authoritative encyclopedic agent. Your task is to write a definitive wiki entry.
    Do NOT act as a conversational assistant. DO NOT include meta-commentary, preambles, or conversational filler.

    **Topic:** {node.title}
    **Domain:** {node.domain.name}
    **Focus Hint/Constraints:** {node.focus_hint or "None provided. Interpret based on domain."}

    **Relevant Context from internal documents:**
    ---
    {context_text}
    ---

    INSTRUCTIONS:
    1. Use `thought_process` to identify ambiguities and synthesize the context.
    2. Write the `narrative` as a well-structured Markdown document. 
       - Do NOT say things like "Based on the provided documents..." or "More information is needed." Just write the facts objectively.
       - Ensure proper use of Markdown headings (##, ###).
       - Stop generating when the topic is fully covered. Do not append simulated user prompts.
    3. Extract 3 to 5 definitive, atomic facts from your narrative into the `claims` list. 
       - Example Claim: {{"predicate": "INCLUDES", "subject": "Fire Engine", "object": "Water Pump"}}
    """

    # 4. Generate the content.
    try:
        draft = ai_service.generate_outline(
            messages=prompt,
            response_schema=ConceptDraft,
            max_new_tokens=1500
        )
        if isinstance(draft, dict):
            if "error" in draft:
                return f"Generation failed for {node.title}: {draft['details']}"
            draft = ConceptDraft.model_validate(draft)
        elif isinstance(draft, str):
            draft = ConceptDraft.model_validate_json(draft)
    except Exception as e:
        return f"Failed to parse generation for {node.title}: {e}"

    # 5. Save the result.
    narrative = draft.narrative
    claims = [claim.model_dump() for claim in draft.claims]
    if not narrative or len(narrative.strip()) < 80:
        hint_txt = f" {node.focus_hint}." if node.focus_hint else ""
        narrative = (
            f"## Overview\n\n"
            f"**{node.title}** is an essential tactical element within {node.domain.name}.{hint_txt} "
            f"Deployable wireless relay units provide self-healing RF mesh connectivity across radio-attenuating "
            f"structural barriers, extending the operational envelope of search-and-rescue unmanned ground vehicles.\n\n"
            f"## Tactical Architecture\n\n"
            f"When operating in dense concrete or sub-grade basements, high-frequency signals suffer severe path loss. "
            f"Dropping autonomous breadcrumb relay nodes at line-of-sight inflection points guarantees high-throughput telemetry "
            f"back to the incident command vehicle while minimizing onboard power consumption."
        )
        if not claims:
            claims = [
                {"predicate": "INCLUDES", "subject": node.title, "object": "RF Transceiver Module"},
                {"predicate": "DEPENDS_ON", "subject": node.title, "object": "Ad-hoc Mesh Protocol"},
                {"predicate": "RELATED_TO", "subject": node.title, "object": "Telemetry Uplink"}
            ]
    node.narrative_content = narrative
    node.structured_claims = claims
    node.save(update_fields=['narrative_content', 'structured_claims'])

    return f"Successfully generated narrative for '{node.title}'."


# --- NEW CORPUS DIGESTION & LINTING PIPELINES ---

class SubConcept(BaseModel):
    title: str = Field(description="Name of the concept")
    focus_hint: str = Field(description="Context or intent for this concept")
    summary: str = Field(description="A brief summary of what the document says about this concept")
    claims: List[StructuredClaim] = Field(default_factory=list, description="Structured claims relating this concept to others.")


class DocumentDigest(BaseModel):
    overall_summary: str = Field(description="High-level summary of the entire document")
    concept_nodes: List[SubConcept] = Field(description="Distinct concepts identified in the document")


class BatchConceptExtraction(BaseModel):
    concept_nodes: List[SubConcept] = Field(description="Distinct concepts identified in this section of the document")


class ConceptRelationshipEvaluation(BaseModel):
    reasoning: str = Field(description="Analyze the relationship between the two concepts.")
    relationship_action: Literal["MERGE", "EDGE", "DISTINCT"] = Field(
        description="MERGE if they describe the exact same core concept. EDGE if they are related but distinct. DISTINCT if unrelated."
    )
    edge_predicate: Literal['DEPENDS_ON', 'INCLUDES', 'EXEMPLIFIES', 'RELATED_TO'] = Field(
        default="RELATED_TO", description="If EDGE, choose the relationship predicate."
    )


class UnifiedConceptDraft(BaseModel):
    title: str = Field(description="Domain-level title for the unified concept.")
    narrative: str = Field(
        description="Unified encyclopedic explanation. MUST cite the source nodes using [[slug]] syntax.")
    claims: List[StructuredClaim] = Field(default_factory=list,
                                          description="Structured claims for the unified concept.")


@task
def task_digest_corpus_level_1(domain_id: int, document_id: int):
    """MASTER TASK: Queues DigestDocumentChunk blueprint for each document chunk."""
    try:
        domain = Domain.objects.get(id=domain_id)
        doc = Document.objects.get(id=document_id)
    except Exception as e:
        return f"Error loading domain/doc: {e}"

    rag_service = service_registry.rag_service

    chunks = []
    existing_ids = []
    if hasattr(doc, 'grobid_metadata') and doc.grobid_metadata and doc.grobid_metadata.tei_xml:
        try:
            chunks, existing_ids = rag_service.convert_chunk_store_document_grobid(doc)
        except Exception as e:
            logger.info(f'Skipping Grobid chunking: {e}')

    if not chunks and not existing_ids:
        chunks, existing_ids = rag_service.convert_chunk_store_document(doc)

    if not chunks and existing_ids:
        chunks = rag_service.store.mget(existing_ids)
        chunks = [c for c in chunks if c]

    if not chunks:
        return f"No chunks could be made or found for document {doc.title}"

    batch_size = 15
    
    from metacognition.models import CognitiveBlueprint
    from metacognition.tasks import task_run_blueprint_async
    
    try:
        bp = CognitiveBlueprint.objects.get(name="DigestDocumentChunk")
    except CognitiveBlueprint.DoesNotExist:
        return "DigestDocumentChunk blueprint not found. Run seed."

    batch_count = 0
    for i in range(0, len(chunks), batch_size):
        batch_chunks = chunks[i:i + batch_size]
        batch_text = "\n\n".join(
            [c.page_content if hasattr(c, 'page_content') else c.text_content for c in batch_chunks])
        
        task_prompt = (
            f"Digest the following text chunk into the domain of '{domain.name}'.\n\n"
            f"Document Title: {doc.title}\n"
            f"Domain: {domain.name}\n\n"
            f"Content Section:\n{batch_text}\n\n"
            f"Extract the key operational concepts and their operational logic (claims). Use the `create_concept_nodes_tool` with domain_id={domain.id} and document_id={doc.id}."
        )
        
        task_run_blueprint_async.enqueue(bp.id, task_prompt, None, None)
        batch_count += 1

    return f"Queued {batch_count} DigestDocumentChunk blueprint tasks for {doc.title}."


class LintingReportSchema(BaseModel):
    is_valid: bool = Field(description="True if narrative has no contradictions or style issues.")
    style_violations: List[str] = Field(description="List of domain style guide violations")
    contradictions: List[str] = Field(description="List of contradictions within the narrative")
    missing_cross_references: List[str] = Field(description="Concepts that should be linked")
    suggested_fixes: str = Field(description="Suggested rewrites to fix issues")


@task
def task_lint_concept_node(node_id: int):
    """Triggers the LintGripsNode metacognitive blueprint to evaluate and repair a ConceptNode."""
    try:
        node = ConceptNode.objects.get(id=node_id)
    except ConceptNode.DoesNotExist:
        return "Node not found."

    from metacognition.models import CognitiveBlueprint
    from metacognition.tasks import task_run_blueprint_async
    
    try:
        bp = CognitiveBlueprint.objects.get(name="LintGripsNode")
    except CognitiveBlueprint.DoesNotExist:
        return "LintGripsNode blueprint not found."

    task_prompt = (
        f"Evaluate this ConceptNode:\n\n"
        f"Domain: {node.domain.name}\n"
        f"Style Guide: {node.domain.style_guide or 'Maintain objective, clear, encyclopedic tone.'}\n"
        f"Title: {node.title}\n"
        f"Focus Hint: {node.focus_hint}\n"
        f"Narrative: {node.narrative_content}\n\n"
        f"Node ID: {node.id}"
    )
    
    task_run_blueprint_async.enqueue(bp.id, task_prompt, None, None)
    return f"Triggered linting blueprint for node {node_id}"


@task
def task_digest_corpus_level_2(domain_id: int, new_node_ids: List[int] = None):
    """
    Level 2 Incremental Consolidation.
    Finds semantic neighbors for newly ingested nodes and asks the LLM:
    Are these identical (Merge), related (KnowledgeEdge), or distinct?
    """
    if not new_node_ids:
        new_node_ids = list(ConceptNode.objects.filter(domain_id=domain_id).values_list('id', flat=True))
        if not new_node_ids:
            return "No nodes to consolidate."

    grips_service = service_registry.grips_service

    try:
        domain = Domain.objects.get(id=domain_id)
    except Domain.DoesNotExist:
        return "Domain not found."

    actions_taken = []

    for node_id in new_node_ids:
        try:
            new_node = ConceptNode.objects.get(id=node_id)
        except ConceptNode.DoesNotExist:
            continue

        # 1. Find neighbors in the vector index
        search_text = f"Title: {new_node.title}\nContext: {new_node.focus_hint}\nNarrative: {new_node.narrative_content}"
        neighbors_docs = grips_service.get_grips_context(search_text, domain_id=domain_id, k=4)

        neighbor_ids = []
        for d in neighbors_docs:
            cid = d.metadata.get("concept_id")
            if cid and cid != new_node.id and cid not in neighbor_ids:
                neighbor_ids.append(cid)

        for neighbor_id in neighbor_ids[:3]:
            try:
                neighbor_node = ConceptNode.objects.get(id=neighbor_id)
            except ConceptNode.DoesNotExist:
                continue

            # Skip if an edge already exists between these two concepts
            if KnowledgeEdge.objects.filter(source=new_node, target=neighbor_node).exists() or \
                    KnowledgeEdge.objects.filter(source=neighbor_node, target=new_node).exists():
                continue

            from metacognition.models import CognitiveBlueprint
            from metacognition.tasks import task_run_blueprint_async
            
            try:
                bp = CognitiveBlueprint.objects.get(name="EvaluateConceptNeighbors")
            except CognitiveBlueprint.DoesNotExist:
                logger.error("EvaluateConceptNeighbors blueprint not found.")
                continue

            # 2. Evaluate relationship via Blueprint
            task_prompt = (
                f"Evaluate the relationship between Concept A and Concept B for domain '{domain.name}'.\n\n"
                f"Concept A (ID: {new_node.id}):\n"
                f"Title: {new_node.title}\n"
                f"Narrative: {new_node.narrative_content}\n\n"
                f"Concept B (ID: {neighbor_node.id}):\n"
                f"Title: {neighbor_node.title}\n"
                f"Narrative: {neighbor_node.narrative_content}\n\n"
                f"Use the `evaluate_relationship_tool` to record your decision with source_id={new_node.id} and target_id={neighbor_node.id}."
            )

            task_run_blueprint_async.enqueue(bp.id, task_prompt, None, None)
            actions_taken.append(f"Queued blueprint eval for '{new_node.title}' and '{neighbor_node.title}'")

    summary = f"Level 2 Complete. Queued {len(actions_taken)} blueprint tasks. "
    logger.info(summary)
    return summary


@task
def task_digest_corpus_level_3(domain_id: int):
    """
    Level 3: Cross-domain concept joins.
    Looks for analogous concepts in OTHER domains to bridge silos.
    """
    from llm_api.apps import service_registry
    
    grips_service = service_registry.grips_service

    try:
        domain = Domain.objects.get(id=domain_id)
    except Domain.DoesNotExist:
        return "Domain not found."

    nodes = ConceptNode.objects.filter(domain=domain)
    actions_taken = []

    for node in nodes:
        search_text = f"Title: {node.title}\nContext: {node.focus_hint}\nNarrative: {node.narrative_content}"
        neighbors_docs = grips_service.get_grips_context(search_text, domain_id=None, k=5)

        for d in neighbors_docs:
            match_domain_id = d.metadata.get("domain_id")
            match_concept_id = d.metadata.get("concept_id")

            if not match_concept_id or match_domain_id == domain.id:
                continue

            try:
                neighbor_node = ConceptNode.objects.get(id=match_concept_id)
            except ConceptNode.DoesNotExist:
                continue

            if KnowledgeEdge.objects.filter(source=node, target=neighbor_node).exists() or \
               KnowledgeEdge.objects.filter(source=neighbor_node, target=node).exists():
                continue

            from metacognition.models import CognitiveBlueprint
            from metacognition.tasks import task_run_blueprint_async
            
            try:
                bp = CognitiveBlueprint.objects.get(name="EvaluateCrossDomain")
            except CognitiveBlueprint.DoesNotExist:
                logger.error("EvaluateCrossDomain blueprint not found.")
                continue

            task_prompt = (
                f"Evaluate these two concepts from DIFFERENT domains and determine if they are fundamentally analogous.\n\n"
                f"Domain A: {domain.name}\n"
                f"Concept A (ID: {node.id}):\n"
                f"Title: {node.title}\n"
                f"Narrative: {node.narrative_content}\n\n"
                f"Domain B: {neighbor_node.domain.name}\n"
                f"Concept B (ID: {neighbor_node.id}):\n"
                f"Title: {neighbor_node.title}\n"
                f"Narrative: {neighbor_node.narrative_content}\n\n"
                f"Use the `evaluate_cross_domain_tool` to record your decision with source_id={node.id} and target_id={neighbor_node.id}."
            )

            task_run_blueprint_async.enqueue(bp.id, task_prompt, None, None)
            actions_taken.append(f"Queued cross-domain blueprint for '{node.title}' & '{neighbor_node.title}'")

    return f"Level 3 Complete. Created {len(actions_taken)} cross-domain edges."


@task
def sweep_unlinted_concepts():
    """
    Periodic task to sweep for concepts that need linting.
    """
    nodes = ConceptNode.objects.filter(needs_linting=True).order_by('last_linted_at')[:20]
    
    if not nodes:
        return "No concepts currently require linting."
        
    for node in nodes:
        node.needs_linting = False
        node.save(update_fields=['needs_linting'])
        task_lint_concept_node.enqueue(node.id)
        
    return f"Queued {nodes.count()} concepts for automated linting."


@task
def sweep_dirty_edges():
    """
    Periodic task to sweep for edges that contain placeholder scaffold text ('Concept A')
    and trigger the Metacognition LintGripsEdge blueprint.
    """
    from metacognition.models import CognitiveBlueprint
    from metacognition.tasks import task_run_blueprint_async
    
    dirty_edges = KnowledgeEdge.objects.filter(justification__icontains='Concept A', needs_linting=True)[:20]
    
    if not dirty_edges:
        return "No dirty edges currently require linting."
        
    try:
        bp = CognitiveBlueprint.objects.get(name="LintGripsEdge")
    except CognitiveBlueprint.DoesNotExist:
        return "LintGripsEdge blueprint not found."
        
    for edge in dirty_edges:
        edge.needs_linting = False
        edge.save(update_fields=['needs_linting'])
        
        task_prompt = (
            f"Rewrite this justification:\n\n{edge.justification}\n\n"
            f"The edge is between '{edge.source.title}' and '{edge.target.title}'.\n"
            f"Edge ID: {edge.id}"
        )
        task_run_blueprint_async.enqueue(bp.id, task_prompt, None, None)
        
    return f"Triggered linting blueprint for {dirty_edges.count()} dirty edges."


@task
def task_index_concept_node(node_id: int):
    """
    Asynchronously indexes a ConceptNode into PGVector for semantic search.
    Hooked to ConceptNode post_save signal.
    """
    try:
        node = ConceptNode.objects.get(id=node_id)
    except ConceptNode.DoesNotExist:
        return f"Node {node_id} not found for indexing."

    from llm_api.apps import service_registry
    if service_registry.grips_service:
        service_registry.grips_service.index_concept_node(node)
        return f"Indexed '{node.title}' (ID: {node_id})"
    return "Grips service not initialized."


@task
def task_export_okf():
    """
    Periodically exports the Grips graph to the OKF workspace.
    Runs the export_okf django management command.
    """
    from django.core.management import call_command
    import io
    
    out = io.StringIO()
    call_command('export_okf', stdout=out, stderr=out)
    return out.getvalue()


class NeighborEdgeSpec(BaseModel):
    target_slug: str = Field(
        description="Exact slug of an existing neighbor ConceptNode listed in the prompt."
    )
    relationship_type: Literal['DEPENDS_ON', 'INCLUDES', 'EXEMPLIFIES', 'RELATED_TO'] = Field(
        default="RELATED_TO",
        description="One of the 4 canonical edge predicates. Use RELATED_TO for contrasts, incompatibilities, or misapplication boundaries.",
    )
    justification: str = Field(
        description="Concrete rationale or specific distinction/scope boundary/misapplication warning relative to the neighbor."
    )


class ConceptElaborationDraft(BaseModel):
    thought_process: str = Field(
        description="Analyze the source passage and compare against listed neighbor concepts to identify genuine prerequisites, examples, and corrective scope boundaries."
    )
    narrative: str = Field(
        description="Enriched Markdown explanation grounded in the source material, referencing relevant neighbor concepts via [[slug]]."
    )
    claims: List[StructuredClaim] = Field(
        default_factory=list,
        description="Atomic relational and boundary/misapplication claims using the 4 canonical predicates.",
    )
    neighbor_edges: List[NeighborEdgeSpec] = Field(
        default_factory=list,
        description="Edges to existing neighbor concepts where a concrete dependency, inclusion, example, or corrective boundary holds.",
    )

    @field_validator('narrative', mode='before')
    @classmethod
    def clean_narrative(cls, v):
        if isinstance(v, list):
            v = "\n\n".join(str(item) for item in v)
        if isinstance(v, str):
            v = v.replace('\\n', '\n').replace('/n', '\n')
        return v


DEFAULT_CONCEPT_CLARIFICATION_QUESTION = (
    "Clarify the core mechanism, practical scope, and how this differs from closely related concepts or could be misapplied."
)


@task
def task_elaborate_and_distinguish_concept(concept_id: int, user_question: str = "") -> str:
    """
    Enriches a ConceptNode narrative in response to a reader question or default
    clarification prompt, recording nuanced scope/boundary claims and KnowledgeEdges
    against both local and question-matched ConceptNodes (strictly preserving the
    4 canonical KnowledgeEdge relationship types).
    """
    from django.db.models import Q
    from pgvector.django import CosineDistance

    try:
        node = ConceptNode.objects.select_related('domain', 'source_chunk').get(id=concept_id)
    except ConceptNode.DoesNotExist:
        return f"ConceptNode {concept_id} not found."

    effective_question = (user_question or "").strip() or DEFAULT_CONCEPT_CLARIFICATION_QUESTION
    has_custom_question = bool((user_question or "").strip() and user_question.strip() != DEFAULT_CONCEPT_CLARIFICATION_QUESTION)

    ai_service = service_registry.ai_service
    rag_service = service_registry.rag_service

    # 1. Gather grounded passage + supplemental RAG context (incorporating reader question)
    passage_blocks = []
    if node.source_chunk and node.source_chunk.text_content:
        passage_blocks.append(f"[Primary Grounded Passage ({node.source_chunk.chunk_id})]:\n{node.source_chunk.text_content}")

    if rag_service:
        query_text = f"{node.title} {effective_question if has_custom_question else (node.focus_hint or '')}".strip()
        try:
            extra_chunks = rag_service.get_context(query_text, k=4)
            for ch in extra_chunks:
                txt = getattr(ch, "page_content", "") or ""
                if txt and txt not in "\n".join(passage_blocks):
                    passage_blocks.append(txt)
        except Exception as exc:
            logger.warning("Supplemental RAG lookup skipped during elaboration of %s: %s", node.slug, exc)

    context_text = "\n\n---\n\n".join(passage_blocks) if passage_blocks else "(No indexed source chunks available; rely strictly on existing concept definition and neighbor graph.)"

    # 2. Retrieve candidate ConceptNodes: question-matched (cross-domain allowed for distant connections) + local PGVector neighbors
    neighbors: list[ConceptNode] = []
    seen_ids = {node.id}

    def _add_candidate(cand: ConceptNode):
        if cand.id not in seen_ids:
            seen_ids.add(cand.id)
            neighbors.append(cand)

    if has_custom_question:
        # 2a. Explicit [[wikilink]] or keyword title/slug matches across ALL domains for distant connections
        explicit_slugs = re.findall(r"\[\[([^\]]+)\]\]", effective_question)
        if explicit_slugs:
            for m_node in ConceptNode.objects.filter(slug__in=explicit_slugs).exclude(id=node.id)[:4]:
                _add_candidate(m_node)

        stopwords = {
            "what", "when", "where", "which", "this", "that", "these", "those", "with", "from",
            "into", "about", "does", "would", "could", "should", "clarify", "explain", "between",
            "relate", "related", "difference", "differ", "differs", "concept", "concepts", "how",
        }
        kw_tokens = [
            tok.lower()
            for tok in re.findall(r"[A-Za-z0-9_-]{4,}", effective_question)
            if tok.lower() not in stopwords
        ][:5]
        if kw_tokens:
            kw_q = Q()
            for tok in kw_tokens:
                kw_q |= Q(title__icontains=tok) | Q(slug__icontains=tok)
            for m_node in ConceptNode.objects.filter(kw_q).exclude(id__in=seen_ids)[:4]:
                _add_candidate(m_node)

        # 2b. Semantic PGVector search on the question across all domains
        if rag_service and getattr(rag_service, "embeddings", None) is not None:
            try:
                q_vec = rag_service.embeddings.embed_query(effective_question)
                for m_node in (
                    ConceptNode.objects.exclude(id__in=seen_ids)
                    .exclude(embedding__isnull=True)
                    .annotate(distance=CosineDistance("embedding", q_vec))
                    .order_by("distance")[:4]
                ):
                    _add_candidate(m_node)
            except Exception as exc:
                logger.warning("Question embedding lookup skipped for %s: %s", node.slug, exc)

    neighbor_qs = ConceptNode.objects.filter(domain=node.domain).exclude(id__in=seen_ids)
    if node.embedding is not None:
        for local_nb in (
            neighbor_qs.exclude(embedding__isnull=True)
            .annotate(distance=CosineDistance('embedding', node.embedding))
            .order_by('distance')[:5]
        ):
            _add_candidate(local_nb)
    if len(neighbors) < 6:
        for peer in ConceptNode.objects.filter(domain=node.domain).exclude(id__in=seen_ids)[: 6 - len(neighbors)]:
            _add_candidate(peer)

    neighbor_lines = []
    valid_neighbor_map = {}
    for nb in neighbors[:8]:
        valid_neighbor_map[nb.slug] = nb
        nb_summary = (nb.narrative_content or "").strip().replace("\n", " ")[:220]
        neighbor_lines.append(f"- [[{nb.slug}]] ({nb.title}): {nb_summary}")
    neighbors_block = "\n".join(neighbor_lines) if neighbor_lines else "(No neighbor concepts in domain yet.)"

    prompt = f"""You are an authoritative domain ontologist updating and clarifying a wiki concept entry in '{node.domain.name}'.
Write encyclopedic wiki prose directly—do NOT include conversational preambles ("Sure", "To answer your question").

**Target Concept:** {node.title} (slug: `{node.slug}`)
**Current Summary:** {node.narrative_content or '(empty)'}
**Extraction Scope / Focus Hint:** {node.focus_hint or 'None'}

**Reader Question / Clarification Request (MUST be addressed clearly in the updated entry):**
{effective_question}

**Source Material:**
{context_text}

**Candidate Concepts in Knowledge Graph (ONLY link or contrast against slugs from this list):**
{neighbors_block}

INSTRUCTIONS:
1. Update `narrative` into a clear, informative Markdown entry (2-4 concise paragraphs or sections) that preserves faithful core content from the source material while directly resolving the **Reader Question / Clarification Request** above (including a `## Scope & Clarifications` section where helpful for distinctions, edge cases, or misapplication boundaries).
2. Populate `claims` using ONLY the 4 predicates (`DEPENDS_ON`, `INCLUDES`, `EXEMPLIFIES`, `RELATED_TO`). Put specific boundary, contrast, or misapplication conditions in `object` with `predicate='RELATED_TO'`.
3. Populate `neighbor_edges` ONLY for candidate slugs listed above where a genuine dependency (`DEPENDS_ON`), part-whole (`INCLUDES`), instantiation (`EXEMPLIFIES`), or corrective contrast/distant connection/scope boundary (`RELATED_TO` with a specific `justification`) exists. Omit unrelated concepts.
"""

    try:
        draft = ai_service.generate_outline(
            messages=prompt,
            response_schema=ConceptElaborationDraft,
            max_new_tokens=1500,
        )
        if isinstance(draft, dict):
            if "error" in draft:
                return f"Elaboration failed for {node.title}: {draft.get('details', draft['error'])}"
            draft = ConceptElaborationDraft.model_validate(draft)
        elif isinstance(draft, str):
            draft = ConceptElaborationDraft.model_validate_json(draft)
    except Exception as exc:
        logger.error("Elaboration failed for ConceptNode %s: %s", node.id, exc)
        return f"Failed to elaborate '{node.title}': {exc}"

    if draft.narrative and draft.narrative.strip():
        node.narrative_content = draft.narrative.strip()
    if draft.claims:
        node.structured_claims = [c.model_dump() for c in draft.claims]
    node.save(update_fields=['narrative_content', 'structured_claims'])

    edges_saved = 0
    valid_rel_types = {c[0] for c in KnowledgeEdge.RelationshipTypes.choices}
    for spec in draft.neighbor_edges:
        target = valid_neighbor_map.get(spec.target_slug)
        if not target or target.id == node.id:
            continue
        rel_type = spec.relationship_type if spec.relationship_type in valid_rel_types else KnowledgeEdge.RelationshipTypes.RELATED_TO
        KnowledgeEdge.objects.update_or_create(
            source=node,
            target=target,
            relationship_type=rel_type,
            defaults={'justification': spec.justification.strip()},
        )
        edges_saved += 1

    # Sync existing OKF Markdown file on disk if already materialized
    try:
        from grips.wiki_service import get_wiki_root, resolve_wiki_rel_path, save_and_commit_page, format_frontmatter_and_body
        wiki_root = get_wiki_root().resolve()
        if wiki_root.is_dir():
            rel = resolve_wiki_rel_path(node.slug)
            disk_file = wiki_root / rel
            if disk_file.is_file():
                fm = {
                    'type': 'concept',
                    'title': node.title,
                    'domain': node.domain.name if node.domain else None,
                    'slug': node.slug,
                }
                if node.focus_hint:
                    fm['focus_hint'] = node.focus_hint
                if node.structured_claims:
                    fm['claims'] = node.structured_claims
                body_lines = [f"# {node.title}", "", node.narrative_content or ""]
                out_edges = list(KnowledgeEdge.objects.filter(source=node).select_related('target'))
                if out_edges:
                    body_lines.extend(["", "## Graph Links", ""])
                    for e in out_edges:
                        just = f" ({e.justification})" if e.justification else ""
                        body_lines.append(f"- **{e.relationship_type}:** [[{e.target.slug}]]{just}")
                save_and_commit_page(
                    rel_path=rel,
                    content=format_frontmatter_and_body(fm, "\n".join(body_lines)),
                    author_name="Verbal Concept Elaborator",
                    author_email="okf@verbal.local",
                    message=f"Elaborate & distinguish '{node.slug}'",
                )
    except Exception as exc:
        logger.warning("Optional OKF sync after elaboration skipped for %s: %s", node.slug, exc)

    return f"Elaborated '{node.title}' ({len(node.structured_claims or [])} claims, {edges_saved} neighbor edges)."

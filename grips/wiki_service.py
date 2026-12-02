import os
import re
import yaml
import logging
import threading
import subprocess
from pathlib import Path
from typing import Any
from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)

_git_lock = threading.Lock()

WIKILINK_PATTERN = re.compile(r'\[\[([^\]\|]+)(?:\|([^\]]+))?\]\]')
GRAPH_EDGE_PATTERN = re.compile(
    r'^[ \t]*-[ \t]+\*\*(?P<rel>[A-Z_]+):\*\*[ \t]+\[\[(?P<target>[^\]\|]+)\]\](?:[ \t]+\((?P<just>[^\)]*)\))?',
    re.MULTILINE
)


def get_wiki_root() -> Path:
    """Returns the absolute Path to the workspaces/grips_okf wiki directory."""
    return Path(settings.BASE_DIR) / 'workspaces' / 'grips_okf'


def _run_wiki_git(
    args: list[str],
    *,
    check: bool = False,
    env: dict[str, str] | None = None,
    require_repo: bool = True,
) -> subprocess.CompletedProcess[str] | None:
    """
    Safely runs a Git command inside workspaces/grips_okf without writing to disk
    or raising FileNotFoundError when the workspace or .git repository does not
    exist yet (e.g. fresh Restricted-mode deployments or symlinked workspaces).
    """
    wiki_root = get_wiki_root().resolve()
    if not wiki_root.is_dir():
        return None
    if require_repo and not (wiki_root / '.git').exists():
        return None
    try:
        return subprocess.run(
            ['git', '-c', f'safe.directory={wiki_root}', *args],
            cwd=str(wiki_root),
            capture_output=True,
            text=True,
            check=check,
            env=env,
        )
    except OSError as exc:
        logger.warning("Git invocation unavailable in %s: %s", wiki_root, exc)
        return None


def assert_safe_path(rel_path: str) -> Path:
    """
    Ensures rel_path resolves strictly within workspaces/grips_okf.
    Rejects directory traversal attempts, absolute paths, or access to other workspaces.
    """
    if os.path.isabs(rel_path) or rel_path.strip().startswith('/'):
        raise PermissionError(f"Access denied: absolute path '{rel_path}' is not permitted.")

    wiki_root = get_wiki_root().resolve()
    clean_rel = os.path.normpath(rel_path.strip())
    if clean_rel == '.' or clean_rel == '':
        return wiki_root

    target_path = (wiki_root / clean_rel).resolve()
    try:
        common = os.path.commonpath([str(wiki_root), str(target_path)])
    except ValueError as exc:
        raise PermissionError(f"Access denied: path '{rel_path}' is outside the wiki root.") from exc

    if common != str(wiki_root):
        raise PermissionError(f"Access denied: path '{rel_path}' escapes the wiki jail.")

    return target_path


def resolve_wiki_rel_path(path: str) -> str:
    """
    Resolves a requested path or slug to a valid relative path within workspaces/grips_okf.
    Supports:
      - Direct path: 'concepts/oceanography/derived/deep-sea-mining.md'
      - Path without ext: 'concepts/oceanography/derived/deep-sea-mining'
      - Slug: 'deep-sea-mining' or 'concepts/deep-sea-mining'
    """
    wiki_root = get_wiki_root().resolve()
    clean = path.strip().lstrip('/')
    if not clean:
        return ""

    if wiki_root.is_dir():
        # 1. Exact file match
        candidate = wiki_root / clean
        if candidate.is_file():
            return str(candidate.relative_to(wiki_root))

        # 2. Append .md
        if not clean.endswith('.md'):
            candidate_md = wiki_root / f"{clean}.md"
            if candidate_md.is_file():
                return str(candidate_md.relative_to(wiki_root))

        # 3. Search by slug / stem
        target_slug = Path(clean).stem
        for p in wiki_root.rglob(f"{target_slug}.md"):
            if p.is_file():
                return str(p.relative_to(wiki_root))

    # Fallback to the requested path
    if not clean.endswith('.md'):
        clean = f"{clean}.md"
    return clean


_resolve_wiki_rel_path = resolve_wiki_rel_path


def parse_frontmatter_and_body(content: str) -> tuple[dict[str, Any], str]:
    """
    Splits YAML frontmatter (between --- and ---) from the rest of the markdown.
    """
    if content.startswith('---'):
        parts = content.split('---', 2)
        if len(parts) >= 3:
            try:
                fm = yaml.safe_load(parts[1]) or {}
                body = parts[2].lstrip('\r\n')
                return fm, body
            except Exception as e:
                logger.warning("Failed to parse YAML frontmatter: %s", e)
    return {}, content


def format_frontmatter_and_body(frontmatter: dict[str, Any], body: str) -> str:
    """
    Combines frontmatter dict and markdown body back into document string.
    """
    if not frontmatter:
        return body
    fm_str = yaml.dump(frontmatter, sort_keys=False)
    return f"---\n{fm_str}---\n\n{body.lstrip()}"


def clean_human_title(raw_title: str | None = None, slug: str | None = None) -> str:
    """
    Transforms raw or prefixed titles into clean, readable human titles.

    Strips technical document identifiers, category prefixes, and slug formatting.

    >>> clean_human_title('doc-11-c3-direct-vs--indirect-connections')
    'Direct vs. Indirect Connections'
    >>> clean_human_title('Doc: Neyman (1923) and Causal Inference')
    'Neyman (1923) and Causal Inference'
    >>> clean_human_title('doc-14-c9-subclassification-and-randomized-block-experiment-')
    'Subclassification and Randomized Block Experiment'
    >>> clean_human_title('unified-179-the-causal-inference-of-confounding-via-interventi')
    'The Causal Inference of Confounding via Interventi'
    >>> clean_human_title(', ')
    'Untitled Concept'
    """
    text = (raw_title or '').strip()
    if not text or re.match(r'^[\W_]+$', text):
        if slug and not re.match(r'^[\W_]+$', slug):
            text = slug
        else:
            return 'Untitled Concept'

    text = re.sub(r'^[Dd]oc:\s*', '', text)
    text = re.sub(r'^(?:doc-\d+(?:-c\d+)?|unified-\d+|ref-\d+)-', '', text, flags=re.IGNORECASE)

    if ' ' not in text and '-' in text:
        text = text.replace('--', ' - ')
        tokens = []
        for part in text.split(' '):
            if part == '-':
                if tokens and tokens[-1] in ('vs', 'vs.'):
                    continue
                tokens.append('-')
                continue
            subparts = part.split('-')
            for w in subparts:
                if not w:
                    continue
                lw = w.lower()
                if lw in {'vs', 'and', 'or', 'of', 'in', 'on', 'at', 'to', 'for', 'a', 'an', 'the', 'via'} and tokens:
                    tokens.append('vs.' if lw == 'vs' else lw)
                else:
                    tokens.append(w.capitalize())
        text = ' '.join(tokens)
    else:
        text = text.replace('--', ': ')

    text = re.sub(r'[\s\-:]+$', '', text).strip()
    return text or 'Untitled Concept'


REL_DISPLAY_META: dict[str, dict[str, str]] = {
    'DEPENDS_ON': {'label': 'Depends On', 'verb': 'depends on', 'inverse_verb': 'is a prerequisite for'},
    'INCLUDES': {'label': 'Includes', 'verb': 'comprises / includes', 'inverse_verb': 'is part of'},
    'EXEMPLIFIES': {'label': 'Exemplifies', 'verb': 'is an example of', 'inverse_verb': 'is exemplified by'},
    'RELATED_TO': {'label': 'Related / Boundary', 'verb': 'relates to', 'inverse_verb': 'relates to'},
    'WIKILINK': {'label': 'Referenced In Text', 'verb': 'references', 'inverse_verb': 'is referenced by'},
}

_CAUTION_KEYWORDS = (
    'incompatible', 'misapplied', 'contrasts', 'unlike', 'violat', 'fails',
    'invalid', 'cannot', 'not valid', 'avoid', 'caution', 'excluded', 'alternative',
)


def _document_pdf_status(doc) -> tuple[str | None, bool]:
    """Returns (pdf_url, exists_on_disk) verifying underlying storage availability."""
    if not doc or not getattr(doc, 'file', None) or not doc.file.name:
        return None, False
    try:
        exists = bool(doc.file.storage.exists(doc.file.name))
    except Exception:
        exists = False
    if not exists:
        return None, False
    try:
        return doc.file.url, True
    except Exception:
        return None, False


def _short_document_handle(doc) -> str:
    """Builds a concise, emoji-free provenance label ('Author (Year)' or short title) for a Document."""
    if doc is None:
        return "Source reading"

    ref = getattr(doc, 'grobid_metadata', None)
    raw_author = (ref.authors if (ref and getattr(ref, 'authors', None)) else None) or getattr(doc, 'author', None) or getattr(doc, 'organization', None)
    raw_year = (ref.year if (ref and getattr(ref, 'year', None)) else None) or getattr(doc, 'publication_year', None)
    if not raw_year and getattr(doc, 'publication_date', None):
        raw_year = str(doc.publication_date.year)

    if raw_author:
        auth_str = str(raw_author).strip()
        parts = [p.strip() for p in re.split(r';|\band\b|&', auth_str) if p.strip()]
        first_author = parts[0] if parts else auth_str
        if ',' in first_author:
            surname = first_author.split(',', 1)[0].strip()
        else:
            tokens = first_author.split()
            surname = tokens[-1] if tokens else first_author
        if len(parts) > 1:
            surname = f"{surname} et al."
        return f"{surname} ({raw_year})" if raw_year else surname

    clean_t = clean_human_title(getattr(doc, 'title', '') or '', '')
    if len(clean_t) > 32:
        clipped = clean_t[:30].rsplit(' ', 1)[0] or clean_t[:30]
        clean_t = f"{clipped}…"
    return f"{clean_t} ({raw_year})" if raw_year else clean_t


def _parse_slug_role(slug: str) -> dict[str, Any]:
    """Classifies a wiki slug as a chunk concept, document TOC root, reference, or domain concept."""
    s = (slug or '').strip()
    chunk_m = re.match(r'^doc-(?P<doc_id>\d+)-c(?P<chunk_idx>\d+)-', s, re.IGNORECASE)
    if chunk_m:
        c_idx = chunk_m.group('chunk_idx')
        return {
            'role': 'chunk_concept',
            'doc_id': int(chunk_m.group('doc_id')),
            'chunk_idx': int(c_idx),
            'chunk_label': f"chunk {c_idx}",
            'short_badge': '',
        }
    doc_m = re.match(r'^doc-(?P<doc_id>\d+)(?:-|$)', s, re.IGNORECASE)
    if doc_m:
        return {
            'role': 'document_root',
            'doc_id': int(doc_m.group('doc_id')),
            'chunk_idx': None,
            'chunk_label': None,
            'short_badge': 'Document',
        }
    ref_m = re.match(r'^ref-(?P<ref_id>\d+)(?:-|$)', s, re.IGNORECASE)
    if ref_m:
        return {
            'role': 'reference',
            'doc_id': None,
            'ref_id': int(ref_m.group('ref_id')),
            'chunk_idx': None,
            'chunk_label': None,
            'short_badge': 'Reference',
        }
    return {
        'role': 'domain_concept',
        'doc_id': None,
        'chunk_idx': None,
        'chunk_label': None,
        'short_badge': '',
    }


def _strip_graph_links_section(body: str) -> str:
    """Removes the raw '## Graph Links' tail from rendered body when structured connections are shown."""
    if "## Graph Links" in body:
        return body.split("## Graph Links", 1)[0].rstrip()
    return body


def build_concept_connections(
    slug: str,
    db_node,
    backlinks: list[dict[str, str]],
    markdown_text: str = "",
) -> dict[str, list[dict[str, Any]]]:
    """
    Builds deduplicated Outgoing and Incoming connection lists combining PostgreSQL
    KnowledgeEdges, Markdown Graph Links, and free-text [[wikilinks]], showing
    secondary provenance badges ONLY when non-default (cross-domain name, short
    source document citation/title for chunk readings, or 'Document'/'Reference').
    """
    outgoing: list[dict[str, Any]] = []
    incoming: list[dict[str, Any]] = []
    seen_out: set[tuple[str, str]] = set()
    seen_in: set[str] = set()
    current_domain = (db_node.domain.name if (db_node and getattr(db_node, 'domain', None)) else '').strip()

    doc_cache: dict[int, Any] = {}

    def _get_doc(doc_id: int | None):
        if not doc_id:
            return None
        if doc_id not in doc_cache:
            try:
                from background_resources.models import Document
                doc_cache[doc_id] = Document.objects.select_related('grobid_metadata').filter(id=doc_id).first()
            except Exception:
                doc_cache[doc_id] = None
        return doc_cache[doc_id]

    def _compute_badge(peer_slug: str, peer_node=None, peer_domain: str = "") -> tuple[str, int | None, int | None]:
        role_info = _parse_slug_role(peer_slug)
        role = role_info['role']
        if role in ('document_root', 'reference'):
            return role_info['short_badge'], role_info.get('doc_id'), None

        sc = getattr(peer_node, 'source_chunk', None) if peer_node is not None else None
        doc_id = role_info.get('doc_id')
        doc_obj = _get_doc(doc_id) if doc_id else (sc.document if sc is not None else None)
        if doc_obj is not None and doc_id is None:
            doc_id = doc_obj.id

        if role == 'chunk_concept' or doc_obj is not None:
            handle = _short_document_handle(doc_obj)
            sec = None
            if sc is not None and isinstance(getattr(sc, 'metadata', None), dict):
                sec = sc.metadata.get('section') or sc.metadata.get('section_title')
            if sec:
                sec_str = str(sec).strip()
                if len(sec_str) > 26:
                    sec_str = f"{sec_str[:24].rstrip()}…"
                return f"{handle} · {sec_str}", doc_id, None
            return handle, doc_id, role_info.get('chunk_idx')

        p_dom = (peer_domain or '').strip()
        if p_dom and current_domain and p_dom.lower() != current_domain.lower():
            return p_dom, None, None
        return '', None, None

    if db_node is not None:
        try:
            for edge in db_node.outgoing_edges.select_related('target', 'target__domain', 'target__source_chunk').all():
                tgt = edge.target
                key = (tgt.slug, edge.relationship_type)
                seen_out.add(key)
                tgt_dom = tgt.domain.name if tgt.domain else ''
                badge, d_id, c_idx = _compute_badge(tgt.slug, peer_node=tgt, peer_domain=tgt_dom)
                meta = REL_DISPLAY_META.get(edge.relationship_type, REL_DISPLAY_META['RELATED_TO'])
                just = (edge.justification or '').strip()
                outgoing.append({
                    'slug': tgt.slug,
                    'title': clean_human_title(tgt.title, tgt.slug),
                    'domain': tgt_dom,
                    'relationship_type': edge.relationship_type,
                    'rel_label': meta['label'],
                    'justification': just,
                    'short_badge': badge,
                    '_doc_id': d_id,
                    '_chunk_idx': c_idx,
                    'is_caution': any(k in just.lower() for k in _CAUTION_KEYWORDS),
                })

            for edge in db_node.incoming_edges.select_related('source', 'source__domain', 'source__source_chunk').all():
                src = edge.source
                seen_in.add(src.slug)
                src_dom = src.domain.name if src.domain else ''
                badge, d_id, c_idx = _compute_badge(src.slug, peer_node=src, peer_domain=src_dom)
                meta = REL_DISPLAY_META.get(edge.relationship_type, REL_DISPLAY_META['RELATED_TO'])
                just = (edge.justification or '').strip()
                incoming.append({
                    'slug': src.slug,
                    'title': clean_human_title(src.title, src.slug),
                    'domain': src_dom,
                    'relationship_type': edge.relationship_type,
                    'rel_label': meta['label'],
                    'justification': just,
                    'short_badge': badge,
                    '_doc_id': d_id,
                    '_chunk_idx': c_idx,
                    'is_caution': any(k in just.lower() for k in _CAUTION_KEYWORDS),
                })
        except Exception as exc:
            logger.debug("Edge lookup skipped in build_concept_connections for %s: %s", slug, exc)

    # Parse any extra outgoing Graph Links / inline [[wikilinks]] from markdown not in DB edges
    if markdown_text:
        for match in GRAPH_EDGE_PATTERN.finditer(markdown_text):
            rel_t = match.group('rel')
            tgt_slug = match.group('target').strip()
            just = (match.group('just') or '').strip()
            if tgt_slug != slug and (tgt_slug, rel_t) not in seen_out:
                seen_out.add((tgt_slug, rel_t))
                badge, d_id, c_idx = _compute_badge(tgt_slug)
                meta = REL_DISPLAY_META.get(rel_t, REL_DISPLAY_META['RELATED_TO'])
                outgoing.append({
                    'slug': tgt_slug,
                    'title': clean_human_title(tgt_slug, tgt_slug),
                    'domain': '',
                    'relationship_type': rel_t,
                    'rel_label': meta['label'],
                    'justification': just,
                    'short_badge': badge,
                    '_doc_id': d_id,
                    '_chunk_idx': c_idx,
                    'is_caution': any(k in just.lower() for k in _CAUTION_KEYWORDS),
                })

        already_linked_out = {item['slug'] for item in outgoing}
        body_without_graph = _strip_graph_links_section(markdown_text)
        for m in WIKILINK_PATTERN.finditer(body_without_graph):
            tgt_slug = m.group(1).strip()
            label = (m.group(2) or tgt_slug).strip()
            if tgt_slug and tgt_slug != slug and tgt_slug not in already_linked_out:
                already_linked_out.add(tgt_slug)
                badge, d_id, c_idx = _compute_badge(tgt_slug)
                outgoing.append({
                    'slug': tgt_slug,
                    'title': clean_human_title(label, tgt_slug),
                    'domain': '',
                    'relationship_type': 'WIKILINK',
                    'rel_label': 'Inline Reference',
                    'justification': '',
                    'short_badge': badge,
                    '_doc_id': d_id,
                    '_chunk_idx': c_idx,
                    'is_caution': False,
                })

    # Merge deduplicated backlinks not already covered by incoming KnowledgeEdges
    for bl in backlinks:
        bl_slug = bl.get('slug', '')
        if not bl_slug or bl_slug in seen_in:
            continue
        seen_in.add(bl_slug)
        badge, d_id, c_idx = _compute_badge(bl_slug)
        incoming.append({
            'slug': bl_slug,
            'title': bl.get('title') or clean_human_title(bl_slug, bl_slug),
            'domain': '',
            'relationship_type': 'WIKILINK',
            'rel_label': 'Referenced In Text',
            'justification': bl.get('snippet', ''),
            'short_badge': badge,
            '_doc_id': d_id,
            '_chunk_idx': c_idx,
            'is_caution': False,
        })

    # Disambiguate chunk readings ONLY when 2+ cards in the same list share an identical source handle
    for conn_list in (incoming, outgoing):
        counts: dict[tuple[str, int], int] = {}
        for item in conn_list:
            d_id = item.get('_doc_id')
            c_idx = item.get('_chunk_idx')
            if item.get('short_badge') and d_id is not None and c_idx is not None:
                counts[(item['short_badge'], d_id)] = counts.get((item['short_badge'], d_id), 0) + 1
        for item in conn_list:
            d_id = item.pop('_doc_id', None)
            c_idx = item.pop('_chunk_idx', None)
            if item.get('short_badge') and d_id is not None and c_idx is not None:
                if counts.get((item['short_badge'], d_id), 0) > 1:
                    item['short_badge'] = f"{item['short_badge']} (chunk {c_idx})"

    return {'outgoing': outgoing, 'incoming': incoming}


def build_relational_statements(
    clean_title: str,
    frontmatter: dict[str, Any],
    connections: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """
    Synthesizes readable, human-oriented relational and boundary/caution statements
    from structured_claims and KnowledgeEdges so readers see how the concept situates
    and where it applies or breaks.
    """
    statements: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for item in connections.get('outgoing', []):
        rel = item['relationship_type']
        if rel == 'WIKILINK':
            continue
        just = item.get('justification', '')
        meta = REL_DISPLAY_META.get(rel, REL_DISPLAY_META['RELATED_TO'])
        is_caution = bool(item.get('is_caution'))
        verb = 'boundary / contrast with' if (rel == 'RELATED_TO' and is_caution) else meta['verb']
        dedup_key = (verb, item['slug'], just[:60])
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        statements.append({
            'subject': clean_title,
            'verb': verb,
            'target_slug': item['slug'],
            'target_title': item['title'],
            'detail': just,
            'is_caution': is_caution,
        })

    for item in connections.get('incoming', []):
        rel = item['relationship_type']
        if rel == 'WIKILINK':
            continue
        just = item.get('justification', '')
        if just == 'Level 1 Extended TOC Extraction' and rel == 'INCLUDES':
            verb = 'extracted as a component concept of'
        else:
            meta = REL_DISPLAY_META.get(rel, REL_DISPLAY_META['RELATED_TO'])
            verb = meta['inverse_verb']
        is_caution = bool(item.get('is_caution'))
        dedup_key = (verb, item['slug'], just[:60])
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        statements.append({
            'subject': clean_title,
            'verb': verb,
            'target_slug': item['slug'],
            'target_title': item['title'],
            'detail': '' if just == 'Level 1 Extended TOC Extraction' else just,
            'is_caution': is_caution,
        })

    for claim in frontmatter.get('claims') or []:
        if isinstance(claim, dict):
            subj = str(claim.get('subject') or clean_title).strip()
            pred = str(claim.get('predicate') or 'RELATED_TO').strip()
            obj = str(claim.get('object') or '').strip()
            if not obj:
                continue
            meta = REL_DISPLAY_META.get(pred.upper(), None)
            verb = meta['verb'] if meta else pred.replace('_', ' ').lower()
            is_caution = any(k in obj.lower() or k in verb.lower() for k in _CAUTION_KEYWORDS)
            if pred.upper() == 'RELATED_TO' and is_caution:
                verb = 'scope / caution:'
            dedup_key = (verb, '', obj[:60])
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            statements.append({
                'subject': subj,
                'verb': verb,
                'target_slug': None,
                'target_title': obj,
                'detail': '',
                'is_caution': is_caution,
            })

    return statements


def _enrich_concept_page_metadata(page_dict: dict[str, Any]) -> dict[str, Any]:
    """Attaches DB ConceptNode metadata, compact Level-1 source_document info, connections, and relational statements."""
    slug = page_dict.get('slug') or Path(page_dict.get('rel_path', '')).stem
    role_info = _parse_slug_role(slug)
    page_dict['role_info'] = role_info

    db_node = None
    try:
        from grips.models import ConceptNode
        db_node = (
            ConceptNode.objects.select_related('domain', 'source_chunk')
            .filter(slug__iexact=slug)
            .first()
        )
    except Exception:
        db_node = None

    page_dict['concept_id'] = db_node.id if db_node else None
    page_dict['issue_flags'] = list(db_node.issue_flags or []) if db_node else []
    page_dict['is_grounded'] = bool(db_node and db_node.source_chunk_id)

    # Resolve source_document for Level-1 chunk concepts (or concepts grounded on a Document chunk)
    source_document = None
    try:
        from background_resources.models import Document
        from grips.models import ConceptNode as CN

        doc = None
        if role_info['role'] == 'chunk_concept' and role_info.get('doc_id'):
            doc = Document.objects.filter(id=role_info['doc_id']).first()
        elif db_node and db_node.source_chunk:
            doc = db_node.source_chunk.document
        elif db_node:
            parent_toc_edge = (
                db_node.incoming_edges.filter(relationship_type='INCLUDES', source__slug__startswith='doc-')
                .select_related('source')
                .first()
            )
            if parent_toc_edge:
                p_info = _parse_slug_role(parent_toc_edge.source.slug)
                if p_info.get('doc_id'):
                    doc = Document.objects.filter(id=p_info['doc_id']).first()

        if doc is not None and role_info['role'] != 'document_root':
            _, pdf_exists = _document_pdf_status(doc)
            parent_toc = (
                CN.objects.filter(slug__startswith=f"doc-{doc.id}-")
                .exclude(slug__regex=rf"^doc-{doc.id}-c\d+-")
                .first()
            )
            parent_wiki_slug = parent_toc.slug if parent_toc else f"doc-{doc.id}"
            chunk_label = None
            if db_node and db_node.source_chunk and isinstance(db_node.source_chunk.metadata, dict):
                chunk_label = db_node.source_chunk.metadata.get('section') or db_node.source_chunk.metadata.get('section_title')
            if not chunk_label:
                chunk_label = role_info.get('chunk_label')
            source_document = {
                'doc_id': doc.id,
                'title': clean_human_title(doc.title, parent_wiki_slug),
                'wiki_slug': parent_wiki_slug,
                'chunk_label': chunk_label,
                'pdf_exists': pdf_exists,
                'admin_url': f"/admin/background_resources/document/{doc.id}/change/",
            }
    except Exception as exc:
        logger.debug("Source document enrichment skipped for %s: %s", slug, exc)

    page_dict['source_document'] = source_document

    if db_node and db_node.structured_claims and not page_dict['frontmatter'].get('claims'):
        page_dict['frontmatter'] = {**page_dict['frontmatter'], 'claims': db_node.structured_claims}
    if db_node and db_node.focus_hint and not page_dict['frontmatter'].get('focus_hint'):
        page_dict['frontmatter'] = {**page_dict['frontmatter'], 'focus_hint': db_node.focus_hint}
    if db_node and db_node.domain and not page_dict['frontmatter'].get('domain'):
        page_dict['frontmatter'] = {**page_dict['frontmatter'], 'domain': db_node.domain.name}

    connections = build_concept_connections(
        slug=slug,
        db_node=db_node,
        backlinks=page_dict.get('backlinks', []),
        markdown_text=page_dict.get('markdown', ''),
    )
    page_dict['connections'] = connections
    page_dict['relational_statements'] = build_relational_statements(
        clean_title=page_dict.get('clean_title') or page_dict.get('title') or slug,
        frontmatter=page_dict.get('frontmatter', {}),
        connections=connections,
    )
    if connections['outgoing'] or connections['incoming']:
        page_dict['body'] = _strip_graph_links_section(page_dict.get('body', ''))

    return page_dict


def get_page_content_and_sha(rel_path: str) -> dict[str, Any]:
    """
    Reads a wiki markdown page, extracts frontmatter, markdown, and current Git SHA.
    Enriches documents and references with full document status and Grobid citation data.
    """
    file_path = assert_safe_path(rel_path)
    wiki_root = get_wiki_root().resolve()

    if not file_path.is_file():
        raw_title = Path(rel_path).stem
        try:
            from grips.models import ConceptNode, KnowledgeEdge
            db_node = (
                ConceptNode.objects.select_related('domain', 'source_chunk')
                .filter(slug__iexact=raw_title)
                .first()
            )
        except Exception:
            db_node = None

        if db_node is not None:
            domain_name = db_node.domain.name if db_node.domain else None
            frontmatter: dict[str, Any] = {
                'type': 'concept',
                'title': db_node.title,
                'domain': domain_name,
                'slug': db_node.slug,
            }
            if db_node.focus_hint:
                frontmatter['focus_hint'] = db_node.focus_hint
            if db_node.structured_claims:
                frontmatter['claims'] = db_node.structured_claims

            body_parts = [f"# {db_node.title}"]
            if db_node.narrative_content:
                body_parts.append(db_node.narrative_content)

            edges = list(KnowledgeEdge.objects.filter(source=db_node).select_related('target'))
            if edges or db_node.source_chunk:
                link_lines = ["## Graph Links", ""]
                if db_node.source_chunk and isinstance(db_node.source_chunk.metadata, dict):
                    fn_meta = db_node.source_chunk.metadata.get('filename')
                    if fn_meta:
                        link_lines.append(f"- **Derived From:** {fn_meta}")
                for edge in edges:
                    suffix = f" ({edge.justification})" if edge.justification else ""
                    link_lines.append(f"- **{edge.relationship_type}:** [[{edge.target.slug}]]{suffix}")
                body_parts.append("\n".join(link_lines))

            synthesized_body = "\n\n".join(body_parts)
            synthesized_md = format_frontmatter_and_body(frontmatter, synthesized_body)
            clean_t = clean_human_title(db_node.title, db_node.slug)
            return _enrich_concept_page_metadata({
                'exists': True,
                'rel_path': rel_path,
                'slug': db_node.slug,
                'title': db_node.title,
                'clean_title': clean_t,
                'frontmatter': frontmatter,
                'markdown': synthesized_md,
                'body': synthesized_body,
                'commit_sha': None,
                'last_modified': None,
                'backlinks': get_backlinks_for_slug(db_node.slug),
                'is_reference': False,
                'is_full_document': False,
                'pdf_missing': False,
                'document_id': None,
                'pdf_url': None,
                'authors': None,
                'year': None,
                'doi': None,
                'incoming_citations': [],
                'outgoing_citations': [],
            })

        # Fallback for unexported Document (doc-<id>) or Reference (ref-<id>) records in PostgreSQL
        try:
            from background_resources.models import Document
            from grobid_client.models import Citation, Reference

            doc_m = re.match(r'^doc-(\d+)', raw_title)
            ref_m = re.match(r'^ref-(\d+)', raw_title)
            db_doc = Document.objects.filter(id=int(doc_m.group(1))).first() if doc_m else None
            db_ref = (
                getattr(db_doc, 'grobid_metadata', None)
                if db_doc is not None
                else (Reference.objects.select_related('document').filter(id=int(ref_m.group(1))).first() if ref_m else None)
            )
            if db_ref is not None and db_doc is None and db_ref.document:
                db_doc = db_ref.document

            if db_doc is not None or db_ref is not None:
                doc_title = (db_doc.title if db_doc else (db_ref.title if db_ref else raw_title)) or raw_title
                clean_doc_title = clean_human_title(doc_title, raw_title)
                authors_val = (db_ref.authors if db_ref and db_ref.authors else (db_doc.author if db_doc else None))
                year_val = db_ref.year if db_ref else None
                doi_val = db_ref.doi if db_ref else None
                pdf_url_val, pdf_exists = _document_pdf_status(db_doc)

                doc_fm: dict[str, Any] = {
                    'type': 'document' if db_doc else 'reference',
                    'title': doc_title,
                    'is_full_document': bool(db_doc),
                }
                if authors_val:
                    doc_fm['authors'] = authors_val
                if year_val:
                    doc_fm['year'] = year_val
                if doi_val:
                    doc_fm['doi'] = doi_val

                doc_body_parts = [f"# {doc_title}"]
                if db_ref and db_ref.abstract:
                    doc_body_parts.append(f"## Abstract\n\n{db_ref.abstract}")

                in_citations = []
                out_citations = []
                if db_ref is not None:
                    for cit in Citation.objects.filter(target_reference=db_ref).select_related('source_reference__document')[:30]:
                        src_ref = cit.source_reference
                        src_doc = getattr(src_ref, 'document', None)
                        src_slug = f"doc-{src_doc.id}" if src_doc else f"ref-{src_ref.id}"
                        in_citations.append({
                            'source_title': clean_human_title(src_ref.title or (src_doc.title if src_doc else 'Unknown Source')),
                            'source_slug': src_slug,
                            'is_full_document': bool(src_doc),
                            'context_text': cit.context_text,
                            'raw_reference_string': cit.raw_reference_string,
                        })
                    cit_lines = []
                    for cit in Citation.objects.filter(source_reference=db_ref).select_related('target_reference__document')[:30]:
                        tgt_ref = cit.target_reference
                        if tgt_ref:
                            tgt_doc = getattr(tgt_ref, 'document', None)
                            tgt_slug = f"doc-{tgt_doc.id}" if tgt_doc else f"ref-{tgt_ref.id}"
                            tgt_title = clean_human_title(tgt_ref.title or 'Unknown Target')
                            out_citations.append({
                                'target_title': tgt_title,
                                'target_slug': tgt_slug,
                                'is_full_document': bool(tgt_doc),
                                'raw_reference_string': cit.raw_reference_string,
                            })
                            cit_lines.append(f"- [[{tgt_slug}|{tgt_title}]]")
                    if cit_lines:
                        doc_body_parts.append("## Citations\n\n" + "\n".join(cit_lines))

                doc_body = "\n\n".join(doc_body_parts)
                return {
                    'exists': True,
                    'rel_path': rel_path,
                    'slug': raw_title,
                    'title': doc_title,
                    'clean_title': clean_doc_title,
                    'frontmatter': doc_fm,
                    'markdown': format_frontmatter_and_body(doc_fm, doc_body),
                    'body': doc_body,
                    'commit_sha': None,
                    'last_modified': None,
                    'backlinks': get_backlinks_for_slug(raw_title),
                    'is_reference': True,
                    'is_full_document': bool(db_doc and pdf_exists),
                    'pdf_missing': bool(db_doc and not pdf_exists),
                    'document_id': db_doc.id if db_doc else None,
                    'pdf_url': pdf_url_val,
                    'authors': authors_val,
                    'year': year_val,
                    'doi': doi_val,
                    'incoming_citations': in_citations,
                    'outgoing_citations': out_citations,
                    'connections': {'outgoing': [], 'incoming': []},
                    'relational_statements': [],
                    'source_document': None,
                    'concept_id': None,
                    'issue_flags': [],
                    'is_grounded': True,
                }
        except Exception as exc:
            logger.warning("Database fallback for literature page %s skipped: %s", raw_title, exc)

        return {
            'exists': False,
            'rel_path': rel_path,
            'slug': raw_title,
            'title': clean_human_title(raw_title, raw_title),
            'clean_title': clean_human_title(raw_title, raw_title),
            'frontmatter': {},
            'markdown': '',
            'body': '',
            'commit_sha': None,
            'last_modified': None,
            'backlinks': [],
            'is_reference': False,
            'is_full_document': False,
            'pdf_missing': False,
            'document_id': None,
            'pdf_url': None,
            'authors': None,
            'year': None,
            'doi': None,
            'incoming_citations': [],
            'outgoing_citations': [],
            'connections': {'outgoing': [], 'incoming': []},
            'relational_statements': [],
            'source_document': None,
            'concept_id': None,
            'issue_flags': [],
            'is_grounded': False,
        }

    with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
        markdown = f.read()

    frontmatter, body = parse_frontmatter_and_body(markdown)
    title = frontmatter.get('title')
    if not title or re.match(r'^[\W_]+$', str(title)):
        # Fallback to first H1
        h1_match = re.search(r'^#[ \t]+(.+)$', body, re.MULTILINE)
        title = h1_match.group(1).strip() if h1_match else file_path.stem

    slug = frontmatter.get('slug') or file_path.stem
    clean_title = clean_human_title(title, slug)

    # Get latest commit SHA for this file
    commit_sha = None
    last_modified = None
    try:
        git_rel = str(file_path.relative_to(wiki_root))
        res = _run_wiki_git(['log', '-n', '1', '--format=%h|%ad', '--date=iso', '--', git_rel])
        if res and res.stdout.strip():
            parts = res.stdout.strip().split('|', 1)
            commit_sha = parts[0]
            if len(parts) > 1:
                last_modified = parts[1]
    except Exception as e:
        logger.warning("Error fetching git sha for %s: %s", rel_path, e)

    backlinks = get_backlinks_for_slug(slug)

    # Literature & Reference Enrichment (ONLY for actual document/reference pages, NEVER chunk concepts!)
    page_type = str(frontmatter.get('type') or '').lower().strip()
    role_info = _parse_slug_role(slug)
    is_concept_page = (
        page_type == 'concept'
        or rel_path.startswith('concepts/')
        or role_info['role'] == 'chunk_concept'
    )

    is_reference = False
    is_full_document = False
    pdf_missing = False
    document_id = None
    pdf_url = None
    authors = frontmatter.get('author') or frontmatter.get('authors') if not is_concept_page else None
    year = frontmatter.get('year') if not is_concept_page else None
    doi = frontmatter.get('doi') if not is_concept_page else None
    incoming_citations = []
    outgoing_citations = []

    if not is_concept_page:
        try:
            from background_resources.models import Document
            from grobid_client.models import Reference, Citation

            ref = None
            doc = None

            ref_id_m = re.match(r'^ref-(\d+)(?:-|$)', slug, re.IGNORECASE)
            doc_id_m = re.match(r'^doc-(\d+)(?:-|$)', slug, re.IGNORECASE)

            if ref_id_m:
                ref_id = int(ref_id_m.group(1))
                ref = Reference.objects.filter(id=ref_id).select_related('document').first()
                if ref:
                    is_reference = True
                    if ref.document:
                        doc = ref.document
            elif doc_id_m:
                doc_id = int(doc_id_m.group(1))
                doc = Document.objects.filter(id=doc_id).first()
                if doc:
                    is_reference = True
                    ref = getattr(doc, 'grobid_metadata', None)
            elif rel_path.startswith('references'):
                is_reference = True
                ref = Reference.objects.filter(title__iexact=title).select_related('document').first()
                if ref and ref.document:
                    doc = ref.document
            elif rel_path.startswith('documents'):
                is_reference = True
                doc = Document.objects.filter(title__iexact=title).first()
                if doc:
                    ref = getattr(doc, 'grobid_metadata', None)

            if doc:
                document_id = doc.id
                pdf_url, pdf_exists = _document_pdf_status(doc)
                is_full_document = pdf_exists
                pdf_missing = not pdf_exists

            if ref:
                authors = ref.authors or authors
                year = ref.year or year
                doi = ref.doi or doi

                in_cits = Citation.objects.filter(target_reference=ref).select_related('source_reference__document')[:30]
                for cit in in_cits:
                    src_ref = cit.source_reference
                    src_doc = getattr(src_ref, 'document', None)
                    src_slug = (
                        f"doc-{src_doc.id}-{re.sub(r'[^a-zA-Z0-9]', '-', src_doc.title.lower())[:40]}"
                        if src_doc
                        else f"ref-{src_ref.id}-{re.sub(r'[^a-zA-Z0-9]', '-', (src_ref.title or 'ref').lower())[:40]}"
                    )
                    incoming_citations.append({
                        'source_title': clean_human_title(src_ref.title or (src_doc.title if src_doc else 'Unknown Source')),
                        'source_slug': src_slug,
                        'is_full_document': bool(src_doc),
                        'context_text': cit.context_text,
                        'raw_reference_string': cit.raw_reference_string,
                    })

                out_cits = Citation.objects.filter(source_reference=ref).select_related('target_reference__document')[:30]
                for cit in out_cits:
                    tgt_ref = cit.target_reference
                    if tgt_ref:
                        tgt_doc = getattr(tgt_ref, 'document', None)
                        tgt_slug = (
                            f"doc-{tgt_doc.id}-{re.sub(r'[^a-zA-Z0-9]', '-', tgt_doc.title.lower())[:40]}"
                            if tgt_doc
                            else f"ref-{tgt_ref.id}-{re.sub(r'[^a-zA-Z0-9]', '-', (tgt_ref.title or 'ref').lower())[:40]}"
                        )
                        outgoing_citations.append({
                            'target_title': clean_human_title(tgt_ref.title or 'Unknown Target'),
                            'target_slug': tgt_slug,
                            'is_full_document': bool(tgt_doc),
                            'raw_reference_string': cit.raw_reference_string,
                        })
        except Exception as e:
            logger.warning("Error fetching literature reference metadata for %s: %s", slug, e)

    result_page = {
        'exists': True,
        'rel_path': str(file_path.relative_to(wiki_root)),
        'slug': slug,
        'title': title,
        'clean_title': clean_title,
        'frontmatter': frontmatter,
        'markdown': markdown,
        'body': body,
        'commit_sha': commit_sha,
        'last_modified': last_modified,
        'backlinks': backlinks,
        'is_reference': is_reference,
        'is_full_document': is_full_document,
        'pdf_missing': pdf_missing,
        'document_id': document_id,
        'pdf_url': pdf_url,
        'authors': authors,
        'year': year,
        'doi': doi,
        'incoming_citations': incoming_citations,
        'outgoing_citations': outgoing_citations,
        'connections': {'outgoing': [], 'incoming': []},
        'relational_statements': [],
        'source_document': None,
        'concept_id': None,
        'issue_flags': [],
        'is_grounded': True,
    }
    if is_concept_page:
        return _enrich_concept_page_metadata(result_page)
    return result_page


def save_and_commit_page(
    rel_path: str,
    content: str,
    author_name: str = "Wiki User",
    author_email: str = "wiki@verbal.local",
    message: str = "",
    base_sha: str | None = None
) -> dict[str, Any]:
    """
    Saves content to workspaces/grips_okf/<rel_path>, commits to Git,
    and synchronizes with PostgreSQL (ConceptNode, KnowledgeEdge).
    
    If base_sha is given and differs from current HEAD for that file,
    performs a 3-way merge using git merge-file.
    """
    file_path = assert_safe_path(rel_path)
    wiki_root = get_wiki_root().resolve()
    try:
        os.makedirs(file_path.parent, exist_ok=True)
    except OSError as exc:
        logger.error("Cannot create wiki directory %s: %s", file_path.parent, exc)
        return {
            'success': False,
            'error': f"Wiki workspace is not writable in the current deployment mode: {exc}",
        }
    git_rel = str(file_path.relative_to(wiki_root))

    conflict_detected = False
    merged_content = content

    with _git_lock:
        # Check concurrency / 3-way merge if file already existed and base_sha was supplied
        if file_path.exists() and base_sha:
            curr_sha_res = _run_wiki_git(['log', '-n', '1', '--format=%h', '--', git_rel])
            curr_sha = curr_sha_res.stdout.strip() if curr_sha_res else ""
            if curr_sha and base_sha != curr_sha:
                # Concurrent edit detected! Extract base version for 3-way merge
                base_content_res = _run_wiki_git(['show', f"{base_sha}:{git_rel}"])
                if base_content_res and base_content_res.returncode == 0:
                    base_text = base_content_res.stdout
                    with open(file_path, 'r', encoding='utf-8') as f:
                        curr_head_text = f.read()

                    # Write temporary files for git merge-file
                    import tempfile
                    with tempfile.NamedTemporaryFile('w', delete=False) as f_user, \
                         tempfile.NamedTemporaryFile('w', delete=False) as f_base, \
                         tempfile.NamedTemporaryFile('w', delete=False) as f_head:
                        f_user.write(content)
                        f_base.write(base_text)
                        f_head.write(curr_head_text)
                        user_tmp, base_tmp, head_tmp = f_user.name, f_base.name, f_head.name

                    try:
                        merge_res = subprocess.run(
                            ['git', 'merge-file', '-p', user_tmp, base_tmp, head_tmp],
                            capture_output=True,
                            text=True,
                            check=False
                        )
                        merged_content = merge_res.stdout
                        if merge_res.returncode != 0:
                            conflict_detected = True
                    finally:
                        for p in (user_tmp, base_tmp, head_tmp):
                            if os.path.exists(p):
                                os.remove(p)

        # Write file
        try:
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(merged_content)
        except OSError as exc:
            logger.error("Cannot write wiki file %s: %s", file_path, exc)
            return {
                'success': False,
                'error': f"Wiki workspace is not writable in the current deployment mode: {exc}",
            }

        # Git commit (lazily initializing workspaces/grips_okf/.git if absent)
        if not message:
            stem = file_path.stem
            message = f"Update wiki page '{stem}'"

        commit_env = os.environ.copy()
        commit_env['GIT_AUTHOR_NAME'] = author_name
        commit_env['GIT_AUTHOR_EMAIL'] = author_email
        commit_env['GIT_COMMITTER_NAME'] = author_name
        commit_env['GIT_COMMITTER_EMAIL'] = author_email

        if not (wiki_root / '.git').exists():
            _run_wiki_git(['init'], require_repo=False)

        _run_wiki_git(['add', git_rel], check=False)
        _run_wiki_git(['commit', '-m', message], env=commit_env, check=False)

        # Retrieve new commit sha
        sha_res = _run_wiki_git(['rev-parse', '--short', 'HEAD'])
        new_sha = sha_res.stdout.strip() if sha_res and sha_res.returncode == 0 else None

    # Sync to database outside git lock
    db_sync_result = sync_markdown_to_database(git_rel, merged_content)

    return {
        'success': True,
        'rel_path': git_rel,
        'commit_sha': new_sha,
        'conflict': conflict_detected,
        'merged_content': merged_content,
        'db_sync': db_sync_result,
    }


def sync_markdown_to_database(rel_path: str, content: str) -> dict[str, Any]:
    """
    Parses frontmatter and body, updating ConceptNode and KnowledgeEdge in PostgreSQL.
    """
    frontmatter, body = parse_frontmatter_and_body(content)
    slug = frontmatter.get('slug') or Path(rel_path).stem
    node_type = frontmatter.get('type', 'concept')

    if node_type != 'concept':
        return {'synced': False, 'reason': f"Non-concept type: {node_type}"}

    from grips.models import ConceptNode, KnowledgeEdge, Domain

    title = frontmatter.get('title')
    if not title:
        h1 = re.search(r'^#[ \t]+(.+)$', body, re.MULTILINE)
        title = h1.group(1).strip() if h1 else slug.replace('-', ' ').title()

    focus_hint = frontmatter.get('focus_hint', '')
    claims = frontmatter.get('claims') or []

    # Separate narrative content from ## Graph Links
    narrative = body
    links_section = ""
    if "## Graph Links" in body:
        parts = body.split("## Graph Links", 1)
        narrative = parts[0].strip()
        links_section = parts[1]

    # Clean out the # Title from narrative_content
    narrative_lines = []
    for line in narrative.splitlines():
        if line.startswith('# ') and title in line:
            continue
        narrative_lines.append(line)
    clean_narrative = "\n".join(narrative_lines).strip()

    try:
        with transaction.atomic():
            node = ConceptNode.objects.filter(slug=slug).first()
            if not node:
                # Create or assign domain
                domain_name = frontmatter.get('domain') or 'General'
                domain, _ = Domain.objects.get_or_create(name=domain_name)
                node = ConceptNode(domain=domain, slug=slug, title=title)

            node.title = title
            node.focus_hint = focus_hint
            node.structured_claims = claims
            node.narrative_content = clean_narrative
            node.save()

            # Parse and sync KnowledgeEdge connections
            # Form: - **RELATIONSHIP:** [[target-slug]] (justification)
            edges_found = []
            for match in GRAPH_EDGE_PATTERN.finditer(links_section):
                rel_type = match.group('rel')
                target_slug = match.group('target').strip()
                justification = (match.group('just') or '').strip()

                # Validate relationship type
                valid_types = {c[0] for c in KnowledgeEdge.RelationshipTypes.choices}
                if rel_type not in valid_types:
                    rel_type = KnowledgeEdge.RelationshipTypes.RELATED_TO

                target_node = ConceptNode.objects.filter(slug=target_slug).first()
                if target_node and target_node.id != node.id:
                    edges_found.append((rel_type, target_node, justification))

            # Sync edges: update or create current ones
            active_edge_ids = []
            for rel_type, target_node, just in edges_found:
                edge, _ = KnowledgeEdge.objects.update_or_create(
                    source=node,
                    target=target_node,
                    relationship_type=rel_type,
                    defaults={'justification': just}
                )
                active_edge_ids.append(edge.id)

            # Prune removed outgoing edges that were managed under Graph Links
            node.outgoing_edges.exclude(id__in=active_edge_ids).delete()

        return {'synced': True, 'node_id': node.id, 'edges_count': len(active_edge_ids)}

    except Exception as e:
        logger.error("Error syncing wiki page %s to database: %s", rel_path, e, exc_info=True)
        return {'synced': False, 'error': str(e)}


def get_page_history(rel_path: str, limit: int = 20) -> list[dict[str, str]]:
    """Returns the git commit log for a specific wiki file."""
    file_path = assert_safe_path(rel_path)
    wiki_root = get_wiki_root().resolve()
    git_rel = str(file_path.relative_to(wiki_root))

    if not file_path.exists():
        return []

    res = _run_wiki_git(['log', f'-n{limit}', '--format=%h|%an|%ad|%s', '--date=short', '--', git_rel])
    if not res:
        return []
    history = []
    for line in res.stdout.strip().splitlines():
        if line.strip():
            parts = line.split('|', 3)
            if len(parts) == 4:
                history.append({
                    'sha': parts[0],
                    'author': parts[1],
                    'date': parts[2],
                    'message': parts[3],
                })
    return history


def get_page_diff(rel_path: str, commit_a: str, commit_b: str | None = None) -> str:
    """Returns the unified git diff for a wiki file."""
    file_path = assert_safe_path(rel_path)
    wiki_root = get_wiki_root().resolve()
    git_rel = str(file_path.relative_to(wiki_root))

    diff_range = f"{commit_a}..{commit_b}" if commit_b else f"{commit_a}^..{commit_a}"
    res = _run_wiki_git(['diff', diff_range, '--', git_rel])
    return res.stdout if res else ""


def get_wiki_reflog(limit: int = 50) -> list[dict[str, Any]]:
    """
    Returns the workspace activity log showing commit hash, author, date,
    commit message, and the list of affected files with change status.
    """
    res = _run_wiki_git(['log', f'-n{limit}', '--name-status', '--format=COMMIT:%h|%an|%ad|%s', '--date=short'])
    if not res:
        return []

    commits = []
    current_commit = None

    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith('COMMIT:'):
            if current_commit:
                commits.append(current_commit)
            raw = line[len('COMMIT:'):]
            parts = raw.split('|', 3)
            current_commit = {
                'sha': parts[0] if len(parts) > 0 else '',
                'author': parts[1] if len(parts) > 1 else '',
                'date': parts[2] if len(parts) > 2 else '',
                'message': parts[3] if len(parts) > 3 else '',
                'files': []
            }
        elif current_commit and '\t' in line:
            parts = line.split('\t', 1)
            current_commit['files'].append({
                'status': parts[0],
                'path': parts[1]
            })

    if current_commit:
        commits.append(current_commit)

    return commits


def search_wiki_links(query: str, limit: int = 15) -> list[dict[str, Any]]:
    """
    Searches available concepts, references, and documents for autocompletion.
    """
    wiki_root = get_wiki_root().resolve()
    q = query.lower().strip()
    results = []
    seen_slugs: set[str] = set()

    if wiki_root.is_dir():
        for path in wiki_root.rglob('*.md'):
            if not path.is_file():
                continue
            slug = path.stem
            seen_slugs.add(slug)
            rel = str(path.relative_to(wiki_root))

            # Check slug and path match
            score = 0
            if slug.lower().startswith(q):
                score = 4
            elif q in slug.lower():
                score = 3
            elif q in rel.lower():
                score = 1

            # Fast read title from frontmatter or first lines
            try:
                with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                    header = "".join([f.readline() for _ in range(12)])
                title_m = re.search(r'title:\s*[\'"]?([^\'"\n]+)[\'"]?', header)
                raw_title = title_m.group(1) if title_m else slug
                title = clean_human_title(raw_title, slug)
                if title.lower().startswith(q):
                    score = max(score, 5)
                elif q in title.lower():
                    score = max(score, 2)
            except Exception:
                title = clean_human_title(slug, slug)

            if score > 0 or not q:
                doc_type = 'concept'
                if rel.startswith('references'):
                    doc_type = 'reference'
                elif rel.startswith('documents'):
                    doc_type = 'document'

                results.append({
                    'slug': slug,
                    'title': title,
                    'type': doc_type,
                    'rel_path': rel,
                    'score': score
                })

    try:
        from grips.models import ConceptNode
        for node in ConceptNode.objects.select_related('domain').all():
            if node.slug in seen_slugs:
                continue
            title = clean_human_title(node.title, node.slug)
            score = 0
            if title.lower().startswith(q):
                score = 5
            elif node.slug.lower().startswith(q):
                score = 4
            elif q in node.slug.lower():
                score = 3
            elif q in title.lower():
                score = 2
            if score > 0 or not q:
                safe_domain = re.sub(r'[^a-zA-Z0-9]', '-', (node.domain.name if node.domain else 'general').lower())
                results.append({
                    'slug': node.slug,
                    'title': title,
                    'type': 'concept',
                    'rel_path': f"concepts/{safe_domain}/abstract/{node.slug}.md",
                    'score': score,
                })
    except Exception as exc:
        logger.debug("Database fallback in search_wiki_links skipped: %s", exc)

    # Sort results by score descending, then title ascending
    results.sort(key=lambda x: (-x['score'], x['title']))
    return results[:limit]


def get_backlinks_for_slug(slug: str) -> list[dict[str, str]]:
    """
    Finds all Markdown files that contain [[slug]].
    Extracts an excerpt of the context around the link, deduplicating by source slug.
    """
    wiki_root = get_wiki_root().resolve()
    if not wiki_root.is_dir():
        return []
    by_slug: dict[str, dict[str, str]] = {}
    target_pattern = re.compile(rf'\[\[{re.escape(slug)}(?:\|[^\]]+)?\]\]', re.IGNORECASE)

    for path in sorted(wiki_root.rglob('*.md')):
        if not path.is_file() or path.stem == slug:
            continue
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                text = f.read()
            match = target_pattern.search(text)
            if match:
                rel = str(path.relative_to(wiki_root))
                # Extract surrounding sentence / snippet
                start = max(0, match.start() - 60)
                end = min(len(text), match.end() + 60)
                snippet = text[start:end].replace('\n', ' ').strip()
                if start > 0:
                    snippet = f"...{snippet}"
                if end < len(text):
                    snippet = f"{snippet}..."

                # Read title
                fm, _ = parse_frontmatter_and_body(text)
                raw_title = fm.get('title') or path.stem
                title = clean_human_title(raw_title, path.stem)

                entry = {
                    'rel_path': rel,
                    'slug': path.stem,
                    'title': title,
                    'snippet': snippet,
                }
                # Prefer canonical derived/ path for doc-* slugs if stale abstract/ duplicate also exists
                existing = by_slug.get(path.stem)
                if existing is None or ('/derived/' in rel and '/derived/' not in existing['rel_path']):
                    by_slug[path.stem] = entry
        except Exception as e:
            logger.debug("Could not inspect backlink in %s: %s", path, e)

    return list(by_slug.values())


def cleanup_defective_concepts(dry_run: bool = True) -> dict[str, Any]:
    """
    Finds and cleans up defective concept entries in the database and OKF workspace.

    Defective entries include:
    - Domains with punctuation/empty names (e.g. ', ')
    - Concepts with empty, whitespace, or punctuation-only titles (e.g. ', ')
    - Stub concept nodes with uninformative UUID slugs and placeholder narratives
    """
    from grips.models import Domain, ConceptNode, KnowledgeEdge
    from django.db.models import Q
    import shutil

    wiki_root = get_wiki_root()
    report = {
        'dry_run': dry_run,
        'deleted_concepts': [],
        'deleted_domains': [],
        'deleted_files': [],
        'git_commit': None,
    }

    # 1. Identify defective concepts
    defective_nodes = []
    for node in ConceptNode.objects.select_related('domain').all():
        is_defective = False
        if not node.title or re.match(r'^[\W_]+$', node.title.strip()):
            is_defective = True
        elif node.domain and re.match(r'^[\W_]+$', node.domain.name.strip()):
            is_defective = True
        elif node.narrative_content and 'Awaiting the original narrative to perform the review and revision' in node.narrative_content:
            is_defective = True
        elif re.match(r'^concept-[a-f0-9]{8}$', node.slug) and (not node.narrative_content or len(node.narrative_content.strip()) < 80):
            is_defective = True

        if is_defective:
            defective_nodes.append(node)
            report['deleted_concepts'].append({
                'id': node.id,
                'slug': node.slug,
                'title': node.title,
                'domain': node.domain.name if node.domain else None
            })

    # 2. Identify defective domains
    defective_domains = []
    for d in Domain.objects.all():
        if not d.name or re.match(r'^[\W_]+$', d.name.strip()):
            defective_domains.append(d)
            report['deleted_domains'].append({'id': d.id, 'name': d.name})

    if not dry_run:
        with transaction.atomic():
            if defective_nodes:
                node_ids = [n.id for n in defective_nodes]
                KnowledgeEdge.objects.filter(Q(source_id__in=node_ids) | Q(target_id__in=node_ids)).delete()
                for n in defective_nodes:
                    n.delete()

            for d in defective_domains:
                if not d.concepts.exists():
                    d.delete()

        # 3. Clean up defective files in workspaces/grips_okf
        bad_dir = wiki_root / 'concepts' / '--'
        if bad_dir.exists() and bad_dir.is_dir():
            for f in bad_dir.rglob('*.md'):
                report['deleted_files'].append(str(f.relative_to(wiki_root)))
            shutil.rmtree(bad_dir, ignore_errors=True)

        concepts_dir = wiki_root / 'concepts'
        if concepts_dir.exists():
            for f in concepts_dir.rglob('*.md'):
                if f.is_file():
                    try:
                        with open(f, 'r', encoding='utf-8', errors='ignore') as fp:
                            txt = fp.read()
                        if 'Awaiting the original narrative' in txt or re.match(r'^concept-[a-f0-9]{8}$', f.stem):
                            report['deleted_files'].append(str(f.relative_to(wiki_root)))
                            f.unlink()
                    except Exception:
                        pass

        # 4. Git commit in workspaces/grips_okf
        try:
            with _git_lock:
                subprocess.run(['git', 'add', '-A'], cwd=str(wiki_root), check=True, capture_output=True)
                status = subprocess.run(['git', 'status', '--porcelain'], cwd=str(wiki_root), capture_output=True, text=True)
                if status.stdout.strip():
                    commit_res = subprocess.run(
                        ['git', 'commit', '-m', 'chore(wiki): cleanup defective concepts and empty domains'],
                        cwd=str(wiki_root),
                        capture_output=True,
                        text=True,
                        check=True
                    )
                    report['git_commit'] = commit_res.stdout.strip()
        except Exception as e:
            logger.warning("Git commit after cleanup failed: %s", e)

    return report


def get_graph_data(mode: str = 'knowledge') -> dict[str, Any]:
    """
    Constructs graph nodes and edges for Vis-Network and generates Mermaid code.
    Modes:
      - 'knowledge': ConceptNodes and KnowledgeEdges
      - 'citation': Literature References and Citations
      - 'hybrid': Concepts connected to their source Document/Reference
    """
    from grips.models import ConceptNode, KnowledgeEdge
    from grobid_client.models import Reference, Citation
    from background_resources.models import Document

    nodes = []
    edges = []
    mermaid_lines = ["graph TD"]

    if mode == 'knowledge':
        domain_colors = {
            'Causal Statistics': '#6366f1',
            'Oceanography': '#06b6d4',
            'Firefighting Robotics': '#f97316',
            'Fire prevention': '#ef4444',
            'Verbal Architecture': '#8b5cf6',
        }
        concepts = ConceptNode.objects.select_related('domain').all()
        edge_counts = {}
        for edge in KnowledgeEdge.objects.all():
            edge_counts[edge.source_id] = edge_counts.get(edge.source_id, 0) + 1
            edge_counts[edge.target_id] = edge_counts.get(edge.target_id, 0) + 1

        for c in concepts:
            dom_name = c.domain.name if c.domain else "Uncategorized"
            clean_title = clean_human_title(c.title, c.slug)
            color = domain_colors.get(dom_name, '#a855f7')
            deg = edge_counts.get(c.id, 0)
            nodes.append({
                'id': f"c_{c.id}",
                'label': clean_title[:28] + ('...' if len(clean_title) > 28 else ''),
                'title': f"<b>{clean_title}</b><br>Domain: {dom_name}<br>Connections: {deg}",
                'group': dom_name,
                'slug': c.slug,
                'color': color,
                'value': max(10, 10 + deg * 3),
                'shape': 'dot',
            })
            clean_mermaid_label = re.sub(r'["\'\[\]\(\)\{\}<>]', '', clean_title)[:35]
            mermaid_lines.append(f'    c_{c.id}["{clean_mermaid_label}"]')

        for edge in KnowledgeEdge.objects.select_related('source', 'target').all():
            edges.append({
                'from': f"c_{edge.source_id}",
                'to': f"c_{edge.target_id}",
                'label': edge.relationship_type,
                'title': edge.justification or edge.relationship_type,
                'arrows': 'to',
                'color': {'color': '#64748b', 'highlight': '#a5b4fc'}
            })
            mermaid_lines.append(f'    c_{edge.source_id} -->|{edge.relationship_type}| c_{edge.target_id}')

    elif mode == 'citation':
        refs = Reference.objects.select_related('document').all()
        in_counts = {}
        for cit in Citation.objects.filter(target_reference__isnull=False):
            in_counts[cit.target_reference_id] = in_counts.get(cit.target_reference_id, 0) + 1

        for r in refs:
            is_full = bool(r.document)
            clean_title = clean_human_title(r.title or f"Reference {r.id}")
            in_deg = in_counts.get(r.id, 0)
            group = "Full Document" if is_full else "Cited Reference"
            color = '#10b981' if is_full else '#6366f1'
            shape = 'diamond' if is_full else 'dot'
            slug = f"doc-{r.document.id}" if is_full else f"ref-{r.id}"

            nodes.append({
                'id': f"r_{r.id}",
                'label': clean_title[:28] + ('...' if len(clean_title) > 28 else ''),
                'title': f"<b>{clean_title}</b><br>Year: {r.year or 'N/A'}<br>Status: {group}<br>Citations: {in_deg}",
                'group': group,
                'slug': slug,
                'color': color,
                'shape': shape,
                'value': max(12, 12 + in_deg * 4),
            })
            clean_mermaid_label = re.sub(r'["\'\[\]\(\)\{\}<>]', '', clean_title)[:35]
            mermaid_lines.append(f'    r_{r.id}["{clean_mermaid_label}"]')

        for cit in Citation.objects.filter(target_reference__isnull=False).select_related('source_reference', 'target_reference').all():
            edges.append({
                'from': f"r_{cit.source_reference_id}",
                'to': f"r_{cit.target_reference_id}",
                'arrows': 'to',
                'title': cit.context_text[:100] if cit.context_text else 'Citation',
                'color': {'color': '#475569', 'highlight': '#38bdf8'}
            })
            mermaid_lines.append(f'    r_{cit.source_reference_id} --> r_{cit.target_reference_id}')

    else:  # hybrid
        concepts = ConceptNode.objects.select_related('domain', 'source_chunk').all()
        doc_ids_seen = set()
        for c in concepts:
            clean_title = clean_human_title(c.title, c.slug)
            nodes.append({
                'id': f"c_{c.id}",
                'label': clean_title[:25] + ('...' if len(clean_title) > 25 else ''),
                'title': f"<b>Concept: {clean_title}</b>",
                'group': 'Concept',
                'color': '#8b5cf6',
                'shape': 'dot',
                'slug': c.slug,
            })
            if c.source_chunk and c.source_chunk.document:
                d = c.source_chunk.document
                d_node_id = f"d_{d.id}"
                if d.id not in doc_ids_seen:
                    doc_ids_seen.add(d.id)
                    nodes.append({
                        'id': d_node_id,
                        'label': clean_human_title(d.title)[:25] + ('...' if len(d.title) > 25 else ''),
                        'title': f"<b>Document: {d.title}</b>",
                        'group': 'Document',
                        'color': '#10b981',
                        'shape': 'square',
                        'slug': f"doc-{d.id}",
                    })
                edges.append({
                    'from': d_node_id,
                    'to': f"c_{c.id}",
                    'label': 'SOURCES',
                    'arrows': 'to',
                    'color': {'color': '#14b8a6'}
                })

    mermaid_code = "\n".join(mermaid_lines) if len(mermaid_lines) > 1 else "graph TD\n    A[No Data Available]"
    return {
        'mode': mode,
        'nodes': nodes,
        'edges': edges,
        'mermaid_code': mermaid_code,
        'node_count': len(nodes),
        'edge_count': len(edges),
    }


def get_reading_list_analytics() -> dict[str, Any]:
    """
    Computes literature citation centrality, missing PDF wishlist, and concept coverage gaps.
    """
    from django.db.models import Count
    from grobid_client.models import Reference, Citation
    from background_resources.models import Document
    from grips.models import ConceptNode

    # 1. Seminal Papers (most cited within library)
    seminal_refs = (
        Reference.objects.annotate(in_degree=Count('incoming_citations'))
        .filter(in_degree__gt=0)
        .order_by('-in_degree')[:25]
    )
    seminal_papers = []
    for r in seminal_refs:
        is_full = bool(r.document)
        slug = f"doc-{r.document.id}" if is_full else f"ref-{r.id}"
        seminal_papers.append({
            'id': r.id,
            'title': clean_human_title(r.title or 'Unknown Title'),
            'authors': r.authors or 'Unknown Authors',
            'year': r.year or 'Unknown',
            'citations_count': r.in_degree,
            'is_full_document': is_full,
            'pdf_url': r.document.file.url if is_full and r.document.file else None,
            'slug': slug,
        })

    # 2. Acquisition Wishlist (most cited papers that do not have a full PDF)
    wishlist_refs = (
        Reference.objects.filter(document__isnull=True)
        .annotate(in_degree=Count('incoming_citations'))
        .filter(in_degree__gt=0)
        .order_by('-in_degree')[:20]
    )
    wishlist = []
    for r in wishlist_refs:
        citing_docs = [
            clean_human_title(c.source_reference.title)
            for c in Citation.objects.filter(target_reference=r).select_related('source_reference')[:3]
        ]
        wishlist.append({
            'id': r.id,
            'title': clean_human_title(r.title or 'Unknown Title'),
            'authors': r.authors or 'Unknown Authors',
            'year': r.year or 'Unknown',
            'citations_count': r.in_degree,
            'doi': r.doi,
            'citing_sample': citing_docs,
            'slug': f"ref-{r.id}",
        })

    total_concepts = ConceptNode.objects.count()
    concepts_with_source = ConceptNode.objects.filter(source_chunk__isnull=False).count()
    coverage_percentage = round((concepts_with_source / total_concepts * 100), 1) if total_concepts else 0

    return {
        'seminal_papers': seminal_papers,
        'acquisition_wishlist': wishlist,
        'stats': {
            'total_documents': Document.objects.count(),
            'total_references': Reference.objects.count(),
            'full_documents': Reference.objects.filter(document__isnull=False).count(),
            'cited_only_references': Reference.objects.filter(document__isnull=True).count(),
            'total_citations': Citation.objects.count(),
            'total_concepts': total_concepts,
            'coverage_percentage': coverage_percentage,
        }
    }


def get_synthesis_matrix_data() -> dict[str, Any]:
    """
    Builds a literature synthesis cross-tabulation:
    Rows = Ingested Documents, Columns = Core Concepts.
    Cells = Relation / Mentions / Claims.
    """
    from background_resources.models import Document
    from grips.models import ConceptNode

    docs = Document.objects.all().order_by('id')[:10]
    concepts = ConceptNode.objects.select_related('domain', 'source_chunk').order_by('-id')[:12]

    concept_headers = [
        {'id': c.id, 'title': clean_human_title(c.title, c.slug), 'slug': c.slug, 'domain': c.domain.name if c.domain else ''}
        for c in concepts
    ]

    concept_doc_map = {}
    for c in concepts:
        if c.source_chunk and c.source_chunk.document:
            concept_doc_map[c.id] = c.source_chunk.document.id

    rows = []
    for d in docs:
        row_cells = []
        for c in concepts:
            is_sourced = (concept_doc_map.get(c.id) == d.id)
            has_mention = False
            if d.title and c.title.lower() in d.title.lower():
                has_mention = True

            status = 'sourced' if is_sourced else ('mentioned' if has_mention else 'none')
            row_cells.append({
                'concept_id': c.id,
                'status': status,
                'has_link': is_sourced or has_mention
            })
        rows.append({
            'document': {
                'id': d.id,
                'title': clean_human_title(d.title),
                'author': d.author or 'Unknown',
                'slug': f"doc-{d.id}",
                'file_url': _document_pdf_status(d)[0]
            },
            'cells': row_cells
        })

    return {
        'concept_headers': concept_headers,
        'rows': rows,
    }


def _serialize_chunk_for_grounding(chunk, match_basis: str = "verified") -> dict[str, Any]:
    meta = chunk.metadata if isinstance(chunk.metadata, dict) else {}
    try:
        citation = chunk.get_citation()
    except Exception:
        citation = chunk.chunk_id
    return {
        'id': chunk.id,
        'chunk_id': chunk.chunk_id,
        'text_content': chunk.text_content or '',
        'section': meta.get('section') or meta.get('section_title') or meta.get('filename') or '',
        'citation': citation,
        'match_basis': match_basis,
    }


def inspect_concept_source_grounding(slug: str) -> dict[str, Any]:
    """
    Inspects whether a ConceptNode is grounded on a verified RAGChunk.
    When source_chunk is NULL, honestly admits the missing link, checks parent
    Document storage status, and proposes the best-matching RAGChunk candidate
    so the user can re-ground, flag/restore the document, or delete the entry.
    """
    from background_resources.models import Document, RAGChunk
    from grips.models import ConceptNode
    from pgvector.django import CosineDistance

    node = ConceptNode.objects.select_related('domain', 'source_chunk').filter(slug__iexact=slug).first()
    if node is None:
        return {
            'exists': False,
            'is_grounded': False,
            'status_message': f"No database ConceptNode found for '{slug}'.",
            'grounded_chunk': None,
            'candidate_chunk': None,
            'document': None,
            'issue_flags': [],
        }

    # Resolve parent Document if derivable
    role_info = _parse_slug_role(node.slug)
    doc = None
    if node.source_chunk:
        doc = node.source_chunk.document
    if doc is None and role_info.get('doc_id'):
        doc = Document.objects.filter(id=role_info['doc_id']).first()
    if doc is None:
        parent_edge = (
            node.incoming_edges.filter(relationship_type='INCLUDES', source__slug__startswith='doc-')
            .select_related('source')
            .first()
        )
        if parent_edge:
            p_info = _parse_slug_role(parent_edge.source.slug)
            if p_info.get('doc_id'):
                doc = Document.objects.filter(id=p_info['doc_id']).first()

    doc_info = None
    if doc is not None:
        _, pdf_exists = _document_pdf_status(doc)
        doc_info = {
            'id': doc.id,
            'title': clean_human_title(doc.title),
            'pdf_exists': pdf_exists,
            'admin_url': f"/admin/background_resources/document/{doc.id}/change/",
        }

    if node.source_chunk is not None:
        return {
            'exists': True,
            'concept_id': node.id,
            'slug': node.slug,
            'title': clean_human_title(node.title, node.slug),
            'is_grounded': True,
            'status_message': "This concept is explicitly grounded on a linked RAGChunk.",
            'grounded_chunk': _serialize_chunk_for_grounding(node.source_chunk, match_basis="linked_fk"),
            'candidate_chunk': None,
            'document': doc_info,
            'issue_flags': list(node.issue_flags or []),
        }

    # Missing source_chunk: search for best candidate chunk
    missing_notes = ["The primary source_chunk link is missing on this concept entry."]
    if doc_info and not doc_info['pdf_exists']:
        missing_notes.append(
            f"The underlying source file for '{doc_info['title']}' is also missing from media storage."
        )

    base_qs = RAGChunk.objects.exclude(text_content__isnull=True).exclude(text_content='')
    scoped_qs = RAGChunk.objects.none()
    match_scope = "corpus"
    if doc is not None:
        from django.db.models import Q
        q_doc = Q(metadata__document_id=doc.id) | Q(metadata__document_id=str(doc.id))
        if doc.indexed_hash:
            q_doc |= Q(metadata__indexed_hash=doc.indexed_hash)
        if doc.file and doc.file.name:
            q_doc |= Q(metadata__filename=doc.file.name)
        scoped_qs = base_qs.filter(q_doc)
        if scoped_qs.exists():
            match_scope = "parent_document"

    search_pool = scoped_qs if scoped_qs.exists() else base_qs
    candidate = None
    basis_label = ""

    if node.embedding is not None:
        vec_pool = search_pool.exclude(embedding__isnull=True)
        if vec_pool.exists():
            candidate = (
                vec_pool.annotate(distance=CosineDistance('embedding', node.embedding))
                .order_by('distance')
                .first()
            )
            if candidate is not None:
                dist = getattr(candidate, 'distance', None)
                sim_pct = f"{max(0.0, (1.0 - float(dist)) * 100):.0f}%" if dist is not None else "vector"
                basis_label = f"Best semantic match ({sim_pct}, scope: {match_scope})"

    if candidate is None and search_pool.exists():
        # Lexical token overlap fallback
        target_tokens = {
            t for t in re.findall(r'[a-z0-9]{4,}', f"{node.title} {node.narrative_content or ''}".lower())
        }
        best_score = -1
        for ch in search_pool[:200]:
            ch_tokens = set(re.findall(r'[a-z0-9]{4,}', (ch.text_content or '').lower()))
            overlap = len(target_tokens & ch_tokens)
            if overlap > best_score:
                best_score = overlap
                candidate = ch
        if candidate is not None:
            basis_label = f"Best lexical match ({max(0, best_score)} shared terms, scope: {match_scope})"

    if candidate is None:
        missing_notes.append("No indexed RAGChunks are currently available in PostgreSQL to compare against.")

    return {
        'exists': True,
        'concept_id': node.id,
        'slug': node.slug,
        'title': clean_human_title(node.title, node.slug),
        'is_grounded': False,
        'status_message': " ".join(missing_notes),
        'grounded_chunk': None,
        'candidate_chunk': _serialize_chunk_for_grounding(candidate, match_basis=basis_label) if candidate else None,
        'document': doc_info,
        'issue_flags': list(node.issue_flags or []),
        'restore_library_url': doc_info['admin_url'] if doc_info else '/admin/background_resources/document/',
    }


def apply_concept_grounding_decision(
    slug: str,
    action: str,
    chunk_id: str | None = None,
    author_name: str = "Wiki Reviewer",
    author_email: str = "wiki@verbal.local",
) -> dict[str, Any]:
    """
    Executes one of the 3 epistemic grounding decisions on a ConceptNode:
    - 'reground': binds node.source_chunk to the selected RAGChunk and clears needs_citation.
    - 'flag_citation': suspends judgment by flagging 'needs_citation' and returning the Document restore URL.
    - 'delete': deletes the unverified/hallucinated ConceptNode and cleans up any OKF .md file.
    """
    from background_resources.models import RAGChunk
    from grips.models import ConceptNode

    node = ConceptNode.objects.select_related('domain').filter(slug__iexact=slug).first()
    if node is None:
        return {'success': False, 'error': f"ConceptNode '{slug}' not found.", 'status_code': 404}

    if action == "reground":
        if not chunk_id:
            return {'success': False, 'error': "chunk_id is required to re-ground a concept.", 'status_code': 400}
        chunk = RAGChunk.objects.filter(chunk_id=str(chunk_id)).first()
        if chunk is None and str(chunk_id).isdigit():
            chunk = RAGChunk.objects.filter(id=int(chunk_id)).first()
        if chunk is None:
            return {'success': False, 'error': f"RAGChunk '{chunk_id}' not found.", 'status_code': 404}

        flags = [f for f in (node.issue_flags or []) if f != ConceptNode.ConceptNodeFlags.NEEDS_CITATION]
        node.source_chunk = chunk
        node.issue_flags = flags
        node.save(update_fields=['source_chunk', 'issue_flags'])
        return {
            'success': True,
            'action': 'reground',
            'message': f"Re-grounded '{node.title}' on chunk {chunk.chunk_id}.",
            'chunk_id': chunk.chunk_id,
        }

    if action == "flag_citation":
        flags = list(node.issue_flags or [])
        if ConceptNode.ConceptNodeFlags.NEEDS_CITATION not in flags:
            flags.append(ConceptNode.ConceptNodeFlags.NEEDS_CITATION)
            node.issue_flags = flags
            node.save(update_fields=['issue_flags'])
        info = inspect_concept_source_grounding(node.slug)
        return {
            'success': True,
            'action': 'flag_citation',
            'message': "Flagged concept as 'Needs Citation' pending source document restoration.",
            'restore_url': info.get('restore_library_url', '/admin/background_resources/document/'),
            'issue_flags': flags,
        }

    if action == "delete":
        # Determine sensible redirect target before deleting
        redirect_url = "/wiki/"
        parent_edge = (
            node.incoming_edges.filter(relationship_type='INCLUDES')
            .select_related('source')
            .first()
        )
        if parent_edge:
            redirect_url = f"/wiki/{parent_edge.source.slug}/"

        wiki_root = get_wiki_root().resolve()
        if wiki_root.is_dir():
            removed_rels = []
            for md_file in wiki_root.rglob(f"{node.slug}.md"):
                try:
                    rel = str(md_file.relative_to(wiki_root))
                    md_file.unlink()
                    removed_rels.append(rel)
                except OSError:
                    pass
            if removed_rels and (wiki_root / '.git').exists():
                commit_env = os.environ.copy()
                commit_env['GIT_AUTHOR_NAME'] = author_name
                commit_env['GIT_AUTHOR_EMAIL'] = author_email
                commit_env['GIT_COMMITTER_NAME'] = author_name
                commit_env['GIT_COMMITTER_EMAIL'] = author_email
                for rel in removed_rels:
                    _run_wiki_git(['rm', '-f', '--ignore-unmatch', rel])
                _run_wiki_git(['commit', '-m', f"Delete unverified concept '{node.slug}'"], env=commit_env)

        deleted_title = node.title
        node.delete()
        return {
            'success': True,
            'action': 'delete',
            'message': f"Deleted unverified concept '{deleted_title}'.",
            'redirect_url': redirect_url,
        }

    return {'success': False, 'error': f"Unsupported grounding action '{action}'.", 'status_code': 400}


def _serialize_tree_node(
    node,
    children_by_parent: dict[int, list],
    active_id: int | None,
    expanded_ids: set[int],
    visited: set[int] | None = None,
) -> dict[str, Any]:
    visited = set(visited or set())
    visited.add(node.id)
    direct_children = [c for c in children_by_parent.get(node.id, []) if c.id not in visited]
    is_expanded = node.id in expanded_ids
    role_info = _parse_slug_role(node.slug)
    return {
        'id': node.id,
        'slug': node.slug,
        'title': clean_human_title(node.title, node.slug),
        'short_badge': role_info['short_badge'] if role_info['role'] != 'domain_concept' else '',
        'has_children': len(direct_children) > 0,
        'is_active': node.id == active_id,
        'is_expanded': is_expanded,
        'children': [
            _serialize_tree_node(ch, children_by_parent, active_id, expanded_ids, visited)
            for ch in direct_children
        ] if is_expanded else [],
    }


def get_wiki_sidebar_tree(active_slug: str | None = None) -> dict[str, Any]:
    """
    Builds the Domain -> Root ConceptNodes -> expandable INCLUDES children hierarchy
    for the persistent /wiki/ navigation sidebar, pre-expanding the active concept's
    domain and INCLUDES ancestor chain.
    """
    try:
        from grips.models import ConceptNode, Domain, KnowledgeEdge
    except Exception:
        return {'domains': [], 'active_slug': active_slug}

    all_domains = list(Domain.objects.all().order_by('name'))
    all_nodes = list(ConceptNode.objects.select_related('domain').all().order_by('title'))
    nodes_by_id = {n.id: n for n in all_nodes}

    includes_edges = list(
        KnowledgeEdge.objects.filter(relationship_type='INCLUDES').values_list('source_id', 'target_id')
    )
    children_by_parent: dict[int, list] = {}
    parents_by_child: dict[int, list[int]] = {}
    included_child_ids: set[int] = set()

    for src_id, tgt_id in includes_edges:
        if src_id in nodes_by_id and tgt_id in nodes_by_id and src_id != tgt_id:
            children_by_parent.setdefault(src_id, []).append(nodes_by_id[tgt_id])
            parents_by_child.setdefault(tgt_id, []).append(src_id)
            included_child_ids.add(tgt_id)

    for p_id in children_by_parent:
        children_by_parent[p_id].sort(key=lambda n: clean_human_title(n.title, n.slug))

    active_node = None
    if active_slug:
        s_lower = active_slug.lower()
        active_node = next((n for n in all_nodes if n.slug.lower() == s_lower), None)

    active_id = active_node.id if active_node else None
    active_domain_id = active_node.domain_id if active_node else None
    expanded_ids: set[int] = set()

    if active_id is not None:
        # Walk up INCLUDES parents so the active node is visible immediately on load
        stack = list(parents_by_child.get(active_id, []))
        seen_anc: set[int] = {active_id}
        while stack:
            anc_id = stack.pop()
            if anc_id in seen_anc:
                continue
            seen_anc.add(anc_id)
            expanded_ids.add(anc_id)
            stack.extend(parents_by_child.get(anc_id, []))

    nodes_by_domain: dict[int, list] = {}
    for n in all_nodes:
        nodes_by_domain.setdefault(n.domain_id, []).append(n)

    domain_trees = []
    for dom in all_domains:
        dom_nodes = nodes_by_domain.get(dom.id, [])
        roots = [n for n in dom_nodes if n.id not in included_child_ids]
        if not roots and dom_nodes:
            roots = dom_nodes
        roots.sort(key=lambda n: clean_human_title(n.title, n.slug))
        is_dom_open = (dom.id == active_domain_id) or (active_domain_id is None and len(all_domains) == 1)
        domain_trees.append({
            'id': dom.id,
            'name': dom.name,
            'concept_count': len(dom_nodes),
            'is_expanded': is_dom_open,
            'roots': [
                _serialize_tree_node(r, children_by_parent, active_id, expanded_ids)
                for r in roots
            ],
        })

    return {
        'domains': domain_trees,
        'active_slug': active_slug,
    }


def get_wiki_concept_children(concept_id: int, active_slug: str | None = None) -> list[dict[str, Any]]:
    """Returns serialized INCLUDES child ConceptNodes for lazy sidebar expansion."""
    from grips.models import ConceptNode, KnowledgeEdge

    child_edges = list(
        KnowledgeEdge.objects.filter(source_id=concept_id, relationship_type='INCLUDES')
        .select_related('target')
    )
    children = [e.target for e in child_edges if e.target_id != concept_id]
    if not children:
        return []

    child_ids = [c.id for c in children]
    grandchild_sources = set(
        KnowledgeEdge.objects.filter(source_id__in=child_ids, relationship_type='INCLUDES')
        .values_list('source_id', flat=True)
    )
    active_lower = (active_slug or '').lower()

    items = []
    for ch in children:
        role_info = _parse_slug_role(ch.slug)
        items.append({
            'id': ch.id,
            'slug': ch.slug,
            'title': clean_human_title(ch.title, ch.slug),
            'short_badge': role_info['short_badge'] if role_info['role'] != 'domain_concept' else '',
            'has_children': ch.id in grandchild_sources,
            'is_active': ch.slug.lower() == active_lower,
            'is_expanded': False,
            'children': [],
        })
    items.sort(key=lambda x: x['title'])
    return items


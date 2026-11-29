import logging
logger = logging.getLogger(__name__)

import os
import torch
from llm_api.torch_compat import apply_torch_compatibility_shims
apply_torch_compatibility_shims()

from uuid import uuid4
import json
import zipfile
import re
from django.conf import settings
from django.db import models
from django.db.models import Count
from django.utils import timezone

# You will need to have these libraries installed:
# pip install langchain langchain-community langchain-postgres sentence-transformers
from langchain_text_splitters import CharacterTextSplitter, RecursiveCharacterTextSplitter
from langchain_core.documents import Document as LangchainDocument
from langchain_community.document_loaders import (PyPDFLoader, Docx2txtLoader, UnstructuredPowerPointLoader, RecursiveUrlLoader, DirectoryLoader, BSHTMLLoader, NotebookLoader)
from bs4 import BeautifulSoup as Soup
from langchain_huggingface import HuggingFaceEmbeddings
from pgvector.django import CosineDistance
from pydantic import BaseModel, Field
import outlines
from typing import TYPE_CHECKING, Optional, List, Tuple, Literal

from background_resources.models import (Document as DjangoDocument, 
                                         RAGChunk as DjangoChunk,
                                        StrategyChunkUsage,
                                         ReadingStrategy as DjangoReadingStrategy,
                                         GrobidReadingStrategy,
                                         RAGQueryLog, 
                                         PromptStrategy, 
                                         RegexStrategy, 
                                         AbbreviationsReadingStrategy) 



class DocumentHandles(BaseModel):
    long_form: str = Field(max_length=1000)
    short_form: str = Field(max_length=300)
    keywords: List[str] = Field(max_length=3)

class GlossaryItem(BaseModel):
    term: str = Field(..., description="The acronym or defined term")
    definition: str = Field(..., description="The full explanation or definition of the term")

class GlossaryExtraction(BaseModel):
    items: List[GlossaryItem]


OUTPUT_TYPES = {"DocumentHandles": DocumentHandles,
                "GlossaryItem": GlossaryItem,
                "GlossaryExtraction": GlossaryExtraction}


class DjangoChunkStore:
    """Seamlessly replaces LocalFileStore by reading/writing directly to the RAGChunk Django model."""
    def mget(self, keys):
        # Coerce all keys to strings to prevent UUID object hash mismatch in dict lookups!
        str_keys = [str(k) for k in keys]
        logger.info(str_keys)
        chunks = DjangoChunk.objects.filter(chunk_id__in=str_keys)
        chunk_dict = {str(c.chunk_id): LangchainDocument(page_content=c.text_content or "", metadata=c.metadata) for c in chunks}
        logger.info(chunk_dict)
        chunk_list = [chunk_dict.get(k) for k in str_keys]
        logger.info(chunk_list)
        return chunk_list

    def mset(self, kv_pairs):
        for k, v in kv_pairs:
            raw_type = (v.metadata.get('chunk_type') or 'TEXT').upper()
            chunk_type = raw_type if raw_type in DjangoChunk.ChunkType.values else DjangoChunk.ChunkType.TEXT
            DjangoChunk.objects.update_or_create(
                chunk_id=str(k),
                defaults={
                    'text_content': v.page_content,
                    'metadata': v.metadata,
                    'chunk_type': chunk_type,
                    'in_byte_store': True
                }
            )
            
    def mdelete(self, keys):
        str_keys = [str(k) for k in keys]
        DjangoChunk.objects.filter(chunk_id__in=str_keys).update(in_byte_store=False)
        
    def yield_keys(self):
        return [str(i) for i in DjangoChunk.objects.filter(in_byte_store=True).values_list('chunk_id', flat=True)]

def get_embedding_model_name() -> str:
    """
    Returns the configured embedding model name or local directory path.
    Resolves from settings.EMBEDDING_MODEL_NAME, REASON_EMBEDDING_MODEL, or defaults
    to 'sentence-transformers/all-MiniLM-L6-v2'.
    """
    from django.conf import settings
    model_name = getattr(settings, "EMBEDDING_MODEL_NAME", None)
    if not model_name:
        model_name = os.environ.get("REASON_EMBEDDING_MODEL") or os.environ.get("EMBEDDING_MODEL_NAME")
    return model_name or "sentence-transformers/all-MiniLM-L6-v2"


def _describe_import_failure(pkg_name: str, exc: BaseException) -> str:
    """
    Formats a clear diagnostic for `sentence_transformers` import failures.

    Note: `langchain_huggingface.HuggingFaceEmbeddings` wraps `import sentence_transformers`
    inside `except ImportError` and replaces the message with:
      "Could not import sentence_transformers python package..."
    even when `sentence_transformers` IS installed and a transitive sub-dependency
    (e.g., `torchao`, `torchvision`, `scipy`, or ABI-mismatched C++ extensions) threw the
    actual `ImportError`. Unwrapping `__cause__` / `__context__` and checking disk presence
    exposes the real culprit immediately in worker logs.
    """
    import importlib.metadata
    import sys

    cause = exc.__cause__ or exc.__context__
    try:
        dist_ver = importlib.metadata.version(pkg_name)
        installed_note = f"{pkg_name}=={dist_ver} IS installed in {sys.executable}"
    except importlib.metadata.PackageNotFoundError:
        installed_note = f"{pkg_name} is NOT installed in interpreter {sys.executable}"

    if cause is not None:
        return (
            f"{installed_note}, but a transitive dependency failed during import -> "
            f"{type(cause).__name__}: {cause} (outer message: {exc})"
        )
    return f"{installed_note} -> {type(exc).__name__}: {exc}"


def verify_sentence_transformers_import() -> None:
    """
    Pre-imports `sentence_transformers` directly outside `langchain_huggingface` so any
    transitive C++/ABI `ImportError` logs its genuine module traceback instead of being
    disguised as a missing `sentence-transformers` installation.
    """
    apply_torch_compatibility_shims()
    try:
        import sentence_transformers  # noqa: F401
    except ImportError as imp_err:
        detail = _describe_import_failure("sentence-transformers", imp_err)
        logger.error(f"❌ Embedding runtime import failure: {detail}", exc_info=True)
        raise


def load_huggingface_embeddings(model_name: str, device: str | None = None) -> HuggingFaceEmbeddings:
    """
    Loads HuggingFaceEmbeddings with strict local-cache-first resolution.
    Attempts ``local_files_only=True`` first for both local directories and Hub IDs
    to eliminate uncommanded network polling on service restarts. Falls back to remote
    download only when the snapshot is absent from disk and ``model_name`` is not a local path.
    """
    verify_sentence_transformers_import()

    base_kwargs = {"device": device} if device else {}
    is_local_dir = os.path.isdir(model_name)
    if is_local_dir:
        logger.info(f"RAG Service initializing embeddings from local directory: {model_name}")
    else:
        logger.info(f"RAG Service initializing embeddings with model identifier (cache-first): {model_name}")

    try:
        return HuggingFaceEmbeddings(
            model_name=model_name,
            model_kwargs={**base_kwargs, "local_files_only": True},
        )
    except ImportError as imp_err:
        # Never mistake a Python/ABI ImportError for a Hugging Face Hub model cache miss!
        detail = _describe_import_failure("sentence-transformers", imp_err)
        logger.error(f"❌ Embedding package import error for '{model_name}': {detail}", exc_info=True)
        raise
    except Exception as local_err:
        allow_remote = bool(getattr(settings, "ALLOW_UNCOMMANDED_HF_DOWNLOADS", False))
        if is_local_dir or not allow_remote:
            if not is_local_dir:
                logger.error(
                    f"❌ Embedding model '{model_name}' not found in local Hugging Face cache ({local_err}). "
                    "Pre-populate HF_HOME (via Model Admin or 'fab provision-models') or set "
                    "VERBAL_ALLOW_UNCOMMANDED_HF_DOWNLOADS=true."
                )
            raise
        logger.info(f"Embedding model '{model_name}' not cached locally ({local_err}); attempting remote fetch...")
        return HuggingFaceEmbeddings(model_name=model_name, model_kwargs=base_kwargs)


class RAGService:

    embeddings = None
    hashes_indexed = {}
    store = None
    retriever = None
    chain = None

    def __init__(self, collection_name="verbal_background_resources", model_name=None):
        self.collection_name = collection_name
        self.model_name = model_name or get_embedding_model_name()
        # Core Architectural Invariant 4: systemd roles ('web', 'worker', 'scheduler', 'inference')
        # allocate zero GPU VRAM for auxiliary embeddings unless REASON_EMBEDDING_DEVICE is explicitly
        # set, preserving 100% of GPU VRAM on 'inference' for the primary LLM (e.g. Gemma 4 12B NF4).
        active_role = getattr(settings, "VERBAL_ROLE", None) or os.environ.get("VERBAL_ROLE", "standalone")
        explicit_device = (os.environ.get("REASON_EMBEDDING_DEVICE") or "").strip() or None
        embed_device = explicit_device or ("cpu" if active_role in ("web", "worker", "scheduler", "inference") else None)
        self.embeddings = load_huggingface_embeddings(self.model_name, device=embed_device)
        self.reading_ids = set()  # reading_ids
        self.store = DjangoChunkStore()
        self.id_key = "chunk_id"
        self.hashes_indexed = {}
        
        # Pre-populate indexed hashes from Django
        for chunk in DjangoChunk.objects.filter(in_vector_index=True):
            scheme = chunk.metadata.get('indexed_hash')
            if scheme:
                if scheme not in self.hashes_indexed:
                    self.hashes_indexed[scheme] = []
                self.hashes_indexed[scheme].append(chunk.chunk_id)

        logger.info('RAG Service initialized with native pgvector.django backend.')

    def force_reindex_all(self):
        """Resets the vector index status and re-indexes all chunks. Useful for test fixture loads."""
        DjangoChunk.objects.all().update(in_vector_index=False, embedding=None)
        self.hashes_indexed = {}
        self.index_unindexed_chunks()

    def index_unindexed_chunks(self):
        """Indexes any RAGChunks in Postgres that do not yet have vector embeddings."""
        unindexed = list(DjangoChunk.objects.filter(in_vector_index=False, text_content__isnull=False).exclude(text_content=""))
        if not unindexed:
            return 0
            
        logger.info(f'Embedding {len(unindexed)} chunks into RAGChunk.embedding in batches...')
        batch_size = 250
        for i in range(0, len(unindexed), batch_size):
            batch = unindexed[i:i + batch_size]
            texts = [c.text_content or "" for c in batch]
            embeddings = self.embeddings.embed_documents(texts)
            for chunk, emb in zip(batch, embeddings):
                chunk.embedding = emb
                chunk.in_vector_index = True
                
                scheme = chunk.metadata.get('indexed_hash')
                if scheme:
                    if scheme not in self.hashes_indexed:
                        self.hashes_indexed[scheme] = []
                    if str(chunk.chunk_id) not in self.hashes_indexed[scheme]:
                        self.hashes_indexed[scheme].append(str(chunk.chunk_id))
                        
            DjangoChunk.objects.bulk_update(batch, fields=['embedding', 'in_vector_index'])
            
        logger.info('Indexing complete.')
        return len(unindexed)

    def save_db(self):
        pass # Postgres persists automatically

    def load_db(self):
        pass # Postgres persists automatically

    def disconnect(self):
        pass # No persistent external connection pools to dispose

    def delete_document_from_vectorstore(self, document):
        reading_list = document.readingstrategy_set.all()
        for reading in reading_list:
            self.delete_reading_from_vectorstore(reading)

    def delete_reading_from_vectorstore(self, readingstrategy):
        # Only delete chunks if they are not used by any OTHER reading strategy
        # The post_delete signal on StrategyChunkUsage will handle the reference counting
        # and delete the RAGChunk + Store content if orphaned.
        readingstrategy.usages.all().delete()
        logger.info(f'Deleted readings of {readingstrategy.document.title}.')

    def audit_stores(self):
        """
        Finds documents that have not been ingested.
        """
        unindexed_docs = DjangoDocument.objects.annotate(
            chunk_count=Count('readingstrategy__usages')
        ).filter(chunk_count=0).distinct()
        
        return {
            "unindexed_docs": unindexed_docs,
            "has_issues": unindexed_docs.exists()
        }

    def similarity_search_with_score(self, query: str, k: int = 4, filter: dict = None) -> List[Tuple[LangchainDocument, float]]:
        """Performs cosine distance search directly over RAGChunk embeddings."""
        query_vector = self.embeddings.embed_query(query)
        qs = DjangoChunk.objects.annotate(distance=CosineDistance("embedding", query_vector)).filter(embedding__isnull=False)
        if filter:
            for key, val in filter.items():
                qs = qs.filter(**{f"metadata__{key}": val})
        chunks = list(qs.order_by("distance")[:k])
        return [
            (LangchainDocument(page_content=c.text_content or "", metadata=c.metadata), float(c.distance))
            for c in chunks
        ]

    def get_direct_context(self, query, k=1):
        results = self.similarity_search_with_score(query, k=k)
        doc_cards = [f"file {i}:" + doc.metadata.get("filename", "unknown") + ": " + doc.page_content for i, (doc, _) in enumerate(results)]
        logger.info(f'Retrieved context: {doc_cards}')
        retrieved_context = "Also, this is an arguably relevant excerpt from my document library:" + "\n".join(doc_cards)
        return retrieved_context

    def get_chunk_from_store(self, chunk_id):
        return self.store.mget([chunk_id])[0]

    def get_context(self, query: str, k: int = 4, max_distance: float = 1.5) -> List[LangchainDocument]:
        """
        Retrieves relevant documents by searching the vector index and fetching parent chunks.

        Uses PGVector distance (lower = better). Results beyond max_distance are
        dropped before the lexical relevance check to eliminate noise.
        """
        docs_and_scores = self.similarity_search_with_score(query, k=k*2)

        if not docs_and_scores:
            logger.info('Matches: []')
            return []

        # Gate out results that exceed the distance threshold
        matches = [(doc, score) for doc, score in docs_and_scores if score <= max_distance]
        if not matches:
            logger.info(f'All {len(docs_and_scores)} results exceeded max_distance={max_distance}')
            return []

        logger.info(f'Matches: {len(matches)}/{len(docs_and_scores)} passed distance gate (max={max_distance})')

        parent_ids = []
        seen_ids = set()

        for doc, _score in matches:
            meta = doc.metadata or {}
            # Safely extract chunk_id from metadata or fallback to document ID
            p_id = meta.get(self.id_key) or meta.get("id") or getattr(doc, 'id', None)

            if p_id:
                p_id = str(p_id)
                if p_id not in seen_ids:
                    parent_ids.append(p_id)
                    seen_ids.add(p_id)

            if len(parent_ids) >= k * 2:
                break
        logger.info(" ".join([str(x) for x in ['ParentIDs', parent_ids]]))

        final_docs = []
        if parent_ids:
            try:
                results = self.store.mget(parent_ids)
                final_docs = [doc for doc in results if doc is not None]
            except Exception as e:
                logger.info(f'Error during manual store retrieval: {e}')

        scored_results = self.verify_rag_relevance(query, final_docs)
        
        top_results = scored_results[:k]
        sorted_docs = [doc for doc, score in top_results]

        final_parent_ids = [str(doc.metadata.get(self.id_key)) for doc in sorted_docs if doc.metadata and doc.metadata.get(self.id_key)]
        logger.info(" ".join([str(x) for x in ['Final Parent IDs', final_parent_ids]]))
        if final_parent_ids:
            DjangoChunk.objects.filter(chunk_id__in=final_parent_ids)\
                .update(hit_count=models.F('hit_count') + 1, last_accessed=timezone.now())

        if sorted_docs:
            response_preview = "\n\n".join([f"[{i+1}] {d.page_content[:300]}..." for i, d in enumerate(sorted_docs)])
            RAGQueryLog.objects.create(
                query_text=query,
                response_generated=response_preview
            )

        return sorted_docs


    def load_models(self):
        """
        Syncs the vector store with the database and saves it to disk.
        Creates an empty store if one doesn't exist and no documents are found.
        """
        from llm_api.apps import service_registry
        ai_service = service_registry.ai_service

        logger.info(f'RAG Service Models Loaded.')

    @staticmethod
    def is_likely_toc(text_chunk: str) -> bool:
        lines = text_chunk.split('\n')
        if not lines:
            return False

        # Filter empty lines to avoid skewing percentages
        non_empty_lines = [line.strip() for line in lines if line.strip()]
        if not non_empty_lines:
            return False

        # 1. "Dots" pattern: Looks for "...... 12" common in old school PDFs
        # Added check that it must match at least 2 distinct lines to avoid a fluke
        dot_pattern = re.compile(r'\.{3,}\s*\d+$')
        dot_matches = sum(1 for line in non_empty_lines if dot_pattern.search(line))

        if dot_matches > 2:
            return True

        # 2. Header Check: Look for variations of "Contents", "Index", "Figures"
        # We limit this to the first 5 non-empty lines
        header_pattern = re.compile(r'^\s*(table of|list of)?\s*(contents|index|figures|tables)\b', re.IGNORECASE)
        has_structural_header = any(header_pattern.match(line) for line in non_empty_lines[:5])

        # 3. Page Number Heuristic
        # Refined Regex: \s\d{1,3}$
        # Matches " 5", " 102". Ignores " 2024" (Year) or " 10000" (Data)
        page_num_pattern = re.compile(r'\s\d{1,3}$')
        lines_ending_in_page_num = sum(1 for line in non_empty_lines if page_num_pattern.search(line))

        # Calculate ratio based on non-empty lines
        ratio = lines_ending_in_page_num / len(non_empty_lines)

        # Decision: Requires BOTH a header AND a pattern of numbers
        if has_structural_header and ratio > 0.25:
            return True

        # Special Case: If NO header, but massive signal (e.g., > 60% of lines look like TOC), toss it.
        # This catches TOCs that span multiple pages where the "Contents" header was on the previous page.
        if ratio > 0.6:
            return True

        return False

    def convert_chunk_store_document(self, document: DjangoDocument, chunk_size=None, chunk_overlap=None) -> Tuple[List[LangchainDocument], List[str]]:
        # ... inside the loop for docs_to_add ...
        
        # Determine effective chunking parameters
        eff_size = chunk_size if chunk_size is not None else document.chunk_size
        eff_overlap = chunk_overlap if chunk_overlap is not None else document.chunk_overlap
        
        current_scheme = document.chunking_scheme(eff_size, eff_overlap)
        
        if current_scheme in self.hashes_indexed:
            # Check if the chunks actually exist in the store (integrity check)
            existing_ids = self.hashes_indexed[current_scheme]
            if existing_ids and self.store.mget([existing_ids[0]])[0] is not None:
                logger.info(f'Reusing {len(existing_ids)} existing chunks for scheme {current_scheme}')
                return [], existing_ids
            else:
                logger.info(f'Scheme {current_scheme} found in index but chunks missing from store. Re-indexing.')

        raw_docs = []
        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=eff_size,
            chunk_overlap=eff_overlap,
            separators=["\n\n", "\n", " ", ""]) # Tries to split by paragraph, then line, then word)

        file_path = document.file.path
        _, file_extension = os.path.splitext(file_path)
        if file_extension.lower() in ['.txt', '.md']:
            with document.file.open('r') as f:
                # Wrap raw text in a Document object to match Loader outputs
                raw_docs = [LangchainDocument(page_content=f.read(), metadata={"source": file_path})]

        elif file_extension.lower() == '.pdf':
            # PyPDFLoader returns 1 Document per page
            loader = PyPDFLoader(file_path)
            raw_docs = loader.load()
            for doc in raw_docs:
                if 'page' in doc.metadata:
                    doc.metadata['page_number'] = doc.metadata['page'] + 1

        elif file_extension.lower() == '.docx':
            # Docx2txtLoader usually returns 1 Document for the WHOLE file and pagination is not available
            loader = Docx2txtLoader(file_path)
            raw_docs = loader.load()

        elif file_extension.lower() == '.pptx':
            loader = UnstructuredPowerPointLoader(file_path)
            raw_docs = loader.load()
            # Unstructured often provides 'page_number', but let's ensure it exists
            for i, doc in enumerate(raw_docs):
                if 'page_number' not in doc.metadata:
                    doc.metadata['page_number'] = i + 1

        elif file_extension.lower() == '.zip':
            # 1. Define Extraction Path: media/corpora/<hash>
            extract_path = os.path.join(settings.MEDIA_ROOT, "corpora", document.indexed_hash)
            
            # 2. Unzip if not already there (Idempotency check)
            if not os.path.exists(extract_path):
                logger.info(f'Unzipping corpus to {extract_path}...')
                with zipfile.ZipFile(file_path, 'r') as zip_ref:
                    zip_ref.extractall(extract_path)
            
            # 3. Load using DirectoryLoader (Iterates all HTML files)
            # We use BSHTMLLoader to parse the HTML into text
            loader = DirectoryLoader(
                extract_path, 
                glob="**/*.html", 
                loader_cls=BSHTMLLoader,
                loader_kwargs={"open_encoding": "utf-8"}
            )
            raw_docs = loader.load()

        elif file_extension.lower() == '.ipynb':
            # Native parsing preserves code vs markdown cells perfectly for LLMs
            loader = NotebookLoader(
                file_path,
                include_outputs=True,       # Includes cell outputs (prints, errors)
                max_output_length=500,      # Truncates massive outputs (like giant matrices)
                remove_newline=False
            )
            raw_docs = loader.load()
            for i, doc in enumerate(raw_docs):
                if 'page_number' not in doc.metadata:
                    doc.metadata['page_number'] = i + 1

        else:
            logger.info('Unsupported file type.')
            
        # Normalize line endings for all loaded docs to ensure splitters and regexes work safely
        for doc in raw_docs:
            doc.page_content = doc.page_content.replace('\r\n', '\n').replace('\r', '\n')

        final_chunks = [chunk for chunk in text_splitter.split_documents(raw_docs)
                        if not self.is_likely_toc(chunk.page_content)]

        total_chunks = len(final_chunks)
        for index, vec_doc in enumerate(final_chunks):
            # A. Merge Global Metadata (e.g., indexed_hash, filename)
            # We copy to avoid mutating the class reference
            global_meta = document.metadata.copy() if document.metadata else {}
            vec_doc.metadata.update(global_meta)

            # B. Calculate Relative Location (The "Universal" Metric)
            # "chunk_index": 0, "total_chunks": 10
            vec_doc.metadata["chunk_index"] = index
            vec_doc.metadata["total_chunks"] = total_chunks

            # "location_percent": 25 (integer for easy filtering/display)
            if total_chunks > 0:
                vec_doc.metadata["location_percent"] = int(((index + 1) / total_chunks) * 100)
            else:
                vec_doc.metadata["location_percent"] = 0

            # C. Fallback for Page Numbers
            # If a file format didn't provide a page number, we can use the location
            # to give a rough estimate or simply default to 1.
            if "page_number" not in vec_doc.metadata:
                # Optional: Estimate page number for TXT if you didn't do the line-count trick
                # vec_doc.metadata["page_number"] = 1
                vec_doc.metadata["page_number"] = f"{vec_doc.metadata['location_percent']}%"

        chunk_ids = [str(uuid4()) for _ in range(len(final_chunks))]
        #  PREPPED CHUNKS COMPLETE. Load them to
        chunks = final_chunks
        chunks_to_store = []
        lc_docs_to_add = []

        for i, (chunk, chunk_id) in enumerate(zip(chunks, chunk_ids)):
            # Update the chunk's metadata in place so the Store copy gets the ID
            chunk.metadata[self.id_key] = chunk_id
            chunk.metadata["filename"] = document.file.name
            chunk.metadata["chunk_number"] = f"{str(i + 1)}/{str(len(chunks))}"
            chunk.metadata["indexed_hash"] = current_scheme
            
            chunks_to_store.append((chunk_id, chunk))
            
        self.store.mset(chunks_to_store)
        self.hashes_indexed[current_scheme] = chunk_ids
        
        self.index_unindexed_chunks()
        if not document.currently_indexed:
            if not document.metadata:
                document.metadata = {}
            document.metadata["chunking_scheme"] = current_scheme
            document.currently_indexed = True
            document.save(update_fields=['currently_indexed', 'metadata'])
        return chunks, chunk_ids

    def convert_chunk_store_document_grobid(self, document: DjangoDocument, force: bool = False) -> Tuple[List[LangchainDocument], List[str]]:
        """
        Uses the cached TEI XML from the Grobid client to split the document cleanly by semantic sections.
        """
        current_scheme = f"{document.indexed_hash}-grobid_semantic"
        
        if not force and current_scheme in self.hashes_indexed:
            existing_ids = self.hashes_indexed[current_scheme]
            if existing_ids and self.store.mget([existing_ids[0]])[0] is not None:
                logger.info(f'Reusing {len(existing_ids)} existing Grobid chunks for scheme {current_scheme}')
                if not document.currently_indexed:
                    document.currently_indexed = True
                    document.save(update_fields=['currently_indexed'])
                return [], existing_ids

        if not hasattr(document, 'grobid_metadata') or not document.grobid_metadata or not document.grobid_metadata.tei_xml:
            # Check if Grobid container is available and document is a PDF
            from grobid_client.api import is_grobid_available
            if is_grobid_available() and document.file and hasattr(document.file, 'name') and document.file.name.lower().endswith('.pdf'):
                from grobid_client.tasks import task_extract_grobid_metadata
                logger.info(f"Grobid TEI XML missing for '{document.title}'. Triggering on-demand extraction...")
                task_extract_grobid_metadata.func(document.id)
                document.refresh_from_db()

            if not hasattr(document, 'grobid_metadata') or not document.grobid_metadata or not document.grobid_metadata.tei_xml:
                raise ValueError(f"Document '{document.title}' does not have cached Grobid TEI XML. Run Grobid extraction first.")

        ref = document.grobid_metadata
        tei_xml = ref.tei_xml

        # Quality check: Reject files that Grobid failed to structure (e.g., PowerPoint PDFs)
        meaningful_fields = [
            getattr(ref, 'authors', ''), getattr(ref, 'abstract', ''),
            getattr(ref, 'journal', ''), getattr(ref, 'publisher', ''),
            getattr(ref, 'year', ''), getattr(ref, 'publication_date', ''),
            getattr(ref, 'volume', ''), getattr(ref, 'issue', ''),
            getattr(ref, 'pages', ''), getattr(ref, 'doi', '')
        ]
        
        has_meta = any(str(field).strip() for field in meaningful_fields if field is not None)
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(tei_xml, "xml")
        has_body_content = bool(soup.find("body") and (soup.find("body").find("div") or soup.find("body").find("p")))

        if not has_meta and not has_body_content:
            logger.info(f"Skipping Grobid chunking for '{document.title}': No meaningful metadata or body sections extracted. Falling back to default splitters.")
            return [], []

        from grobid_client.tasks import grobid_tei_to_semantic_chunks
        pdf_path = document.file.path if (document.file and hasattr(document.file, 'path') and os.path.exists(document.file.path)) else None
        final_chunks = grobid_tei_to_semantic_chunks(tei_xml, document_title=document.title, pdf_path=pdf_path, document_id=document.id)
        
        total_chunks = len(final_chunks)
        ref = getattr(document, 'grobid_metadata', None)
        for index, vec_doc in enumerate(final_chunks):
            chunk_specific_meta = vec_doc.metadata.copy() if vec_doc.metadata else {}
            meta = document.metadata.copy() if document.metadata else {}
            meta.update(chunk_specific_meta)
            meta["document_id"] = str(document.id)
            if ref:
                if getattr(ref, 'authors', None): meta["authors"] = ref.authors
                if getattr(ref, 'year', None): meta["year"] = str(ref.year)
                if getattr(ref, 'doi', None): meta["doi"] = ref.doi
                if getattr(ref, 'journal', None): meta["journal"] = ref.journal
                if getattr(ref, 'title', None): meta["paper_title"] = ref.title
            meta["chunk_index"] = index
            meta["total_chunks"] = total_chunks
            meta["location_percent"] = int(((index + 1) / total_chunks) * 100) if total_chunks > 0 else 0
            if "page_number" not in meta:
                meta["page_number"] = f"{meta['location_percent']}%"
            vec_doc.metadata = meta

        chunk_ids = [str(uuid4()) for _ in range(len(final_chunks))]
        
        chunks_to_store = []
        lc_docs_to_add = []

        for i, (chunk, chunk_id) in enumerate(zip(final_chunks, chunk_ids)):
            chunk.metadata[self.id_key] = chunk_id
            chunk.metadata["filename"] = document.file.name
            chunk.metadata["chunk_number"] = f"{str(i + 1)}/{str(len(final_chunks))}"
            chunk.metadata["indexed_hash"] = current_scheme
            chunk.metadata["document_id"] = str(document.id)
            if ref:
                if getattr(ref, 'authors', None): chunk.metadata["authors"] = ref.authors
                if getattr(ref, 'year', None): chunk.metadata["year"] = str(ref.year)
                if getattr(ref, 'doi', None): chunk.metadata["doi"] = ref.doi
                if getattr(ref, 'journal', None): chunk.metadata["journal"] = ref.journal
                if getattr(ref, 'title', None): chunk.metadata["paper_title"] = ref.title
            
            chunks_to_store.append((chunk_id, chunk))
            
        if chunks_to_store:
            self.store.mset(chunks_to_store)
            self.hashes_indexed[current_scheme] = chunk_ids
            self.index_unindexed_chunks()
            if not document.currently_indexed:
                if not document.metadata:
                    document.metadata = {}
                document.metadata["chunking_scheme"] = current_scheme
                document.currently_indexed = True
                document.save(update_fields=['currently_indexed', 'metadata'])
            
        return final_chunks, chunk_ids

    def complete_reading(self, reading_strategy: DjangoReadingStrategy|PromptStrategy|RegexStrategy| AbbreviationsReadingStrategy|GrobidReadingStrategy):
        # Polymorphic call to the consolidated strategy method
        reading_strategy.apply_strategy(self)

    def ingest_queryset_documents(self, queryset=None):
        """This is to be the top function for ingestion and assumes a queryset of our Django Document models.
        It might be worthwhile in other examples to split the queryset by filtering on indexing_strategy"""

        if queryset is None:
            return

        for document in queryset:
            # On-demand Grobid extraction if PDF, Grobid is online, and TEI XML is missing
            if not hasattr(document, 'grobid_metadata') or not document.grobid_metadata or not document.grobid_metadata.tei_xml:
                if document.file and hasattr(document.file, 'name') and document.file.name.lower().endswith('.pdf'):
                    from grobid_client.api import is_grobid_available
                    if is_grobid_available():
                        from grobid_client.tasks import task_extract_grobid_metadata
                        logger.info(f"Ingestion: Triggering on-demand Grobid extraction for '{document.title}'...")
                        task_extract_grobid_metadata.func(document.id)
                        document.refresh_from_db()

            # Safely ensure a default chunking strategy exists without crashing on legacy duplicates
            if not DjangoReadingStrategy.objects.filter(document=document, strategy_description="Default Chunking").exists():
                DjangoReadingStrategy.objects.create(document=document, strategy_description="Default Chunking")
            
            # Auto-create Grobid Semantic Chunking strategy if meaningful TEI XML exists
            if hasattr(document, 'grobid_metadata') and document.grobid_metadata and document.grobid_metadata.tei_xml:
                ref = document.grobid_metadata
                meaningful_fields = [
                    getattr(ref, 'authors', ''), getattr(ref, 'abstract', ''),
                    getattr(ref, 'journal', ''), getattr(ref, 'publisher', ''),
                    getattr(ref, 'year', ''), getattr(ref, 'publication_date', ''),
                    getattr(ref, 'volume', ''), getattr(ref, 'issue', ''),
                    getattr(ref, 'pages', ''), getattr(ref, 'doi', '')
                ]
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(document.grobid_metadata.tei_xml, "xml")
                has_body_content = bool(soup.find("body") and (soup.find("body").find("div") or soup.find("body").find("p")))
                if any(str(field).strip() for field in meaningful_fields if field is not None) or has_body_content:
                    # Safely ensure Grobid strategy exists without crashing or double-enqueueing
                    if not GrobidReadingStrategy.objects.filter(document=document, strategy_description="Grobid Semantic Chunking").exists():
                        g_strat = GrobidReadingStrategy(
                            document=document,
                            strategy_description="Grobid Semantic Chunking"
                        )
                        g_strat._skip_auto_enqueue = True
                        g_strat.save()

            # Ingest all types of strategies
            self.ingest_queryset_reading_strategies(document.readingstrategy_set.all())
            self.ingest_queryset_reading_strategies(document.promptstrategy_set.all())
            self.ingest_queryset_reading_strategies(document.regexstrategy_set.all())
            self.ingest_queryset_reading_strategies(document.abbreviationsreadingstrategy_set.all())
            self.ingest_queryset_reading_strategies(document.grobidreadingstrategy_set.all())


    def ingest_queryset_reading_strategies(self, queryset=None, force: bool = False, strict: bool = False):
        """This is to be the top function for ingestion and assumes a queryset of our Django ReadingStrategy models."""

        if queryset is None:
            return

        for readingstrategy in queryset:
            if isinstance(readingstrategy, GrobidReadingStrategy):
                readingstrategy.apply_strategy(self, force=force, strict=strict)
            elif hasattr(readingstrategy, 'apply_strategy'):
                readingstrategy.apply_strategy(self, force=force)
            else:
                self.complete_reading(readingstrategy)


    def get_chunk_summary(self, chunk_text, custom_prompt=None):
        """This function provides more diverse index options - you can use it to generate hypothetical questions answered in the chunk text, or a summary of the text, or any other response.  Significant danger of hallucination - instead of summaries, you could get the models general knowledge that the chunk "reminded it" of, which is unsourced and potentially false. You may also get summaries that are just wrong. There are also significant reliability issues - the summary output is a longform, a shortform and then keywords, but one or more may be empty, the longform can be shorter than the shortform and so on."""

        if custom_prompt:
            prompt = f"{custom_prompt}\n Chunk: {chunk_text[:2000]}"
        else:
            prompt = f"You are a data ingestion agent. Analyze the following document chunk. \n 1. If it is a Table of Contents, Index, or Copyright page, it is structural noise and no summary is needed.\n 2. A longform response is at least several sentences, and covers many or all of the ideas in the chunk. A shortform response is a sentence or two, covering the key ideas.\n Chunk: {chunk_text[:2000]}" # Truncate for speed if needed

        from llm_api.apps import service_registry
        ai_service = service_registry.ai_service
        
        try:
            summary_result = ai_service.generate_outline(
                messages=prompt,
                response_schema=DocumentHandles,
                max_new_tokens=1500
            )
            if isinstance(summary_result, dict):
                if "error" in summary_result:
                    raise ValueError(summary_result["details"])
                summary = DocumentHandles.model_validate(summary_result)
            elif isinstance(summary_result, str):
                summary = DocumentHandles.model_validate_json(summary_result)
            else:
                summary = summary_result
        except Exception as e:
            logger.info(f'Error generating chunk summary: {e}')
            summary = None

        if summary:
            logger.info(" ".join([str(x) for x in ['Summary obj', summary]]))
            if len(summary.long_form) < len(summary.short_form):
                summary.long_form, summary.short_form = summary.short_form, summary.long_form
            return summary
        return DocumentHandles(long_form=chunk_text[:500], short_form=chunk_text[:100], keywords=["summarisation failed",])

    def is_hallucination(self, term: str, chunk_text: str) -> bool:
        """
        Returns True if the term is NOT found in the source text.
        Uses case-insensitive matching to be forgiving of capitalization.
        """
        # 1. Clean both inputs
        clean_term = term.strip().lower()
        clean_text = chunk_text.lower()

        # 2. Strict Check: Term must appear in the text
        if clean_term not in clean_text:
            return True

        return False

    def check_definition_grounding(self, definition: str, chunk_text: str) -> bool:
        def_words = set(definition.lower().split())
        chunk_words = set(chunk_text.lower().split())

        # Calculate intersection (common words)
        common = def_words.intersection(chunk_words)

        # Remove stopwords to be accurate (the, a, is, etc.)
        stopwords = {'the', 'a', 'an', 'is', 'are', 'of', 'to', 'in'}
        meaningful_overlap = common - stopwords

        # If the definition has ZERO meaningful words from the text, it's likely an external hallucination
        return len(meaningful_overlap) > 0

    def get_glossary_terms(self, raw_text, regex):
        try:
            # Security Warning: User-supplied regexes can cause ReDoS (Regular Expression Denial of Service).
            # Ensure that only trusted administrators can modify the extraction_regex field.
            regex = re.compile(regex)
            matches = regex.findall(raw_text)
            if matches:
                valid_definitions = []
                for match in matches:
                    # Expecting (term, definition) tuple from regex groups
                    if len(match) >= 2:
                        term = match[0].strip()
                        definition = match[1].strip()
                        valid_definitions.append(GlossaryItem(term=term, definition=definition))

                glossary_extraction = valid_definitions
                return glossary_extraction
        except re.error as e:
            logger.info(f'Invalid regex {regex}: {e}')
            # Fallback to LLM if regex fails? Or just log error?
            pass

        # GlossaryExtraction is a LIST of GlossaryEntry items, so it handles multiple terms per page
    def glossary_generator(self, raw_text):
        """This code attempts to use a Language Model to yield glossary terms and definitions. Slow and pretty unreliable."""
        from llm_api.apps import service_registry
        ai_service = service_registry.ai_service

        prompt = f"""
        You are a strict data extraction engine. 
        Your job is to extract definitions explicitly stated in the text below.
        
        RULES:
        1. ONLY extract terms that are defined in the provided text.
        2. If a term is mentioned but not defined, IGNORE it.
        3. Do NOT use your own knowledge. If the text says "Apple is a fruit", extract it. If it just says "Apple", do not invent a definition.
        4. Return an empty list if no definitions are found.
        
        Usually the separator is a colon (:), but a dash (-) is also used. 
        Ignore standard filler text, such as headings, footers, page numbers. Do precise data extraction by transcribing - limit yourself to the text itself. 
        You may correct typographical errors in the source.

        TEXT TO ORGANIZE INTO DEFINITIONS:
        {raw_text[:1000]}
        """

        # 2. Generate
        try:
            result = ai_service.generate_outline(
                messages=prompt,
                response_schema=GlossaryExtraction,
                max_new_tokens=1024
            )
            if isinstance(result, dict):
                if "error" in result:
                    raise ValueError(result["details"])
                glossary_entries = GlossaryExtraction.model_validate(result)
            elif isinstance(result, str):
                glossary_entries = GlossaryExtraction.model_validate_json(result)
            else:
                glossary_entries = result
        except Exception as e:
            logger.info(f'Error generating glossary: {e}')
            glossary_entries = None

        logger.info(" ".join([str(x) for x in ['Glossary from chunks:', result]]))

        if glossary_entries:
            valid_definitions = []
            for item in glossary_entries.items:
                if self.is_hallucination(item.term, raw_text):
                    logger.info(" ".join([str(x) for x in ['Hallucination detected:', item.term, ' not in', raw_text]]))
                if not self.check_definition_grounding(item.definition, raw_text):
                    logger.info(" ".join([str(x) for x in ['Definition not grounding:', item.definition, ' not found in', raw_text]]))
                if not self.is_hallucination(item.term, raw_text) and self.check_definition_grounding(item.definition, raw_text):
                    valid_definitions.append(item)

            return valid_definitions
        return []

    def verify_rag_relevance(self, user_query, retrieved_chunks, min_overlap=0.1):
        from llm_api.apps import service_registry
        nlp_service = service_registry.nlp_service

        # 1. Get core concepts from query
        # Lowercase lemmas to ensure case-insensitive matching
        query_lemmas = set([t.lower() for t in nlp_service.get_lemmatized_tokens(user_query)])
        
        # Detect explicit request for definitions/terminology
        query_lower = user_query.lower()
        is_definition_query = any(phrase in query_lower for phrase in [
            "what is", "what are", "define", "definition", "meaning of", "stands for", "acronym"
        ])
        
        # Domain stop-concepts: generic domain unigrams that should NOT trigger glossary definition priority
        DOMAIN_STOPWORDS = {
            "fire", "smoke", "system", "water", "foam", "test", "device", "equipment", 
            "operation", "datum", "data", "model", "use", "method", "result", "paper", 
            "study", "research", "area", "scene", "unit", "level", "flow", "rate"
        }

        scored_results = []
        total_retrieved = len(retrieved_chunks)
        for i, chunk in enumerate(retrieved_chunks):
            # 2. Get concepts from the chunk
            content_to_check = chunk.page_content
            original_term = chunk.metadata.get("original_term")
            if original_term:
                content_to_check = original_term + ": " + content_to_check

            chunk_lemmas_list = [t.lower() for t in nlp_service.get_lemmatized_tokens(content_to_check)]
            chunk_lemmas_set = set(chunk_lemmas_list)

            # 3. Calculate query concept coverage
            if len(query_lemmas) == 0:
                base_overlap = 0.0
                lexical_score = 0.0
            else:
                intersection = query_lemmas.intersection(chunk_lemmas_set)
                base_overlap = len(intersection) / len(query_lemmas)

                # Concept Concentration / Bounded Length Factor:
                # To prevent small local models (e.g. Gemma-4-E2B-it) from being overwhelmed by massive
                # text blocks, we apply a gentle density curve. Chunks under 300 lemmas incur no penalty.
                # Longer research sections receive a soft bounded scaling (not the severe 100/len penalty
                # that previously slashed 500-lemma empirical papers by 80%).
                if len(chunk_lemmas_list) <= 300:
                    density_factor = 1.0
                else:
                    density_factor = max(0.65, (300.0 / len(chunk_lemmas_list)) ** 0.3)
                
                lexical_score = base_overlap * density_factor

            # 4. Discriminative Term Matching for Definitions:
            # Glossary leapfrogging was originally added for token efficiency, but coarse single-word matches
            # on generic domain terms (like "smoke" or "fire") allowed airport glossaries to crowd out peer-reviewed
            # research. Prioritize definitions ONLY when:
            #   (a) The query explicitly asks for a definition, OR
            #   (b) The term is a multi-word compound sharing query concepts, OR
            #   (c) The term is a specific, rare technical term (not in DOMAIN_STOPWORDS, length >= 3).
            is_relevant_definition = 0
            if original_term:
                term_clean = original_term.strip().lower()
                term_lemmas = set([t.lower() for t in nlp_service.get_lemmatized_tokens(original_term)])
                term_overlap = term_lemmas.intersection(query_lemmas)
                
                is_multiword = len(term_clean.split()) > 1
                is_specific_term = any(t not in DOMAIN_STOPWORDS and len(t) >= 3 for t in term_lemmas)
                
                if term_overlap and (is_definition_query or is_multiword or is_specific_term):
                    is_relevant_definition = 1

            # 5. Continuous Composite Score:
            # Instead of a rigid tuple sort that acts as an absolute glass ceiling, combine lexical concept
            # coverage, semantic search rank, and an appropriate definition bonus.
            # Normalised semantic score: 1.0 for first retrieved chunk, decreasing down to 0.5.
            semantic_score = max(0.5, 1.0 - (0.5 * (i / max(1, total_retrieved))))
            definition_bonus = 0.25 if (is_relevant_definition and is_definition_query) else (0.10 if is_relevant_definition else 0.0)
            
            composite_score = (0.55 * lexical_score) + (0.35 * semantic_score) + definition_bonus

            # Acceptance filter
            if lexical_score >= min_overlap or is_relevant_definition or (base_overlap > 0.0 and semantic_score >= 0.8):
                scored_results.append((chunk, composite_score, lexical_score, is_relevant_definition, i))

        # HYBRID SEARCH SORTING:
        # Sort continuously by composite_score, preserving semantic tie-breaker (-i)
        sorted_results = sorted(scored_results, key=lambda x: (x[1], -x[4]), reverse=True)
        return [(item[0], item[1]) for item in sorted_results]


    def dump_index_to_file(self, output_filename="index_dump.txt", comparison_doc_id=None):
        """
        Writes the entire contents of the vector store + byte store to a text file.
        Format:
        [TERM/SUMMARY] -> [FULL CONTENT] (Source)
        """
        from background_resources.models import Document
        indexed_false_positives = []  # hallucinated entries
        indexed_misses = []           #  entries not found in index

        deterministic_glossary_dict = {}
        if comparison_doc_id:
            try:
                d = Document.objects.get(id=comparison_doc_id)
                deterministic_glossary_dict = self.parse_glossary_deterministic(d)
                with open("glossary_read_dump.txt", "w", encoding="utf-8") as f:
                    f.write(f"--- DUMP OF {len(deterministic_glossary_dict.keys())} Deterministic Glossary Dict ITEMS ---\n\n")

                    for i, (key, value) in enumerate(deterministic_glossary_dict.items()):
                        f.write(f"Entry #{i + 1}--------------------------------------------\n")
                        f.write(f"Index Key (Term): {key}")
                        f.write(f"\nDefinition: {value}\n")
                logger.info('dumped dict')
            except Document.DoesNotExist:
                logger.info(f'Comparison document with ID {comparison_doc_id} not found.')

        logger.info(f'Dumping index to {output_filename}...')
        index_docs = DjangoChunk.objects.filter(in_vector_index=True)
        index_dict = {}
        with open(output_filename, "w", encoding="utf-8") as f:
            f.write(f"--- DUMP OF {index_docs.count()} INDEXED ITEMS ---\n\n")

            for i, index_doc in enumerate(index_docs):
                # The text used for searching (e.g. The Glossary Term)
                search_term = (index_doc.text_content or "").replace("\n", " ")

                # The ID pointing to the full content
                chunk_id = index_doc.chunk_id

                # Retrieve the full content (e.g. The Definition)
                # We use the store directly
                docs = self.store.mget([chunk_id])
                full_content_doc = docs[0] if docs else None

                if full_content_doc:
                    body_text = full_content_doc.page_content.strip()
                    source = full_content_doc.metadata.get("filename", "Unknown Source")
                    page = full_content_doc.metadata.get("page_number", "?")
                    index_dict.update({search_term: body_text})
                    if deterministic_glossary_dict.get(search_term) is None:
                        indexed_false_positives.append(search_term)

                else:
                    body_text = "[MISSING IN STORE - ORPHANED INDEX]"
                    source = "N/A"
                    page = "N/A"

                # Write to file
                f.write(f"Entry #{i + 1}\n")
                f.write(f"Index Key (Term): {search_term}\n")
                f.write(f"Content:          {body_text}\n")
                f.write(f"Source:           {source} (Page {page})\n")
                f.write("-" * 60 + "\n")

        logger.info('Dumped vector_store.')

        if deterministic_glossary_dict:
            for key, value in deterministic_glossary_dict.items():
                if index_dict.get(key) is None:
                    indexed_misses.append(key)

            logger.info(f'Found {len(indexed_misses)} misses / {len(deterministic_glossary_dict.keys())} and ')
            logger.info(f'{len(indexed_false_positives)} hallucinations / {len(index_dict)} total.')
            logger.info(" ".join([str(x) for x in ['Index Misses:', '\n-'.join(indexed_misses)]]))
            logger.info(" ".join([str(x) for x in ['Index Hallucinations:', '\n-'.join(indexed_false_positives)]]))
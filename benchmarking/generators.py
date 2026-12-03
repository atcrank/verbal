import logging
import re
from typing import List, Literal

import outlines  # noqa: F401
from pydantic import BaseModel, Field, ValidationError, field_validator

from background_resources.models import RAGChunk, ReadingStrategy
from benchmarking.models import BenchmarkScenario, ScenarioGroup
from llm_api.apps import service_registry

logger = logging.getLogger(__name__)

# Patterns matching leading Outlines BPE / Markdown label prefixes on unconstrained JSON strings
_LEADING_ARTIFACT_RE = re.compile(
    r"^(?:"
    r"[\s\]\[,:;.#*\->`]+"
    r"|(?:factoid|reasoning|text|question|ideal\s+answer|answer|prompt|query)\s*(?:question|answer)?\s*[:\-]+\s*"
    r")+",
    re.IGNORECASE,
)

# Pure placeholder / header labels that contain no actual question or answer content
_VOID_PLACEHOLDER_RE = re.compile(
    r"^(?:the\s+)?"
    r"(?:factoid|reasoning)?\s*"
    r"(?:question|ideal\s+answer|answer|text|placeholder|none|n/a)s?$",
    re.IGNORECASE,
)


def sanitize_scenario_text(raw: str, kind: Literal["question", "answer"] = "question") -> str:
    """
    Strips leading Outlines token-boundary punctuation and echoed prompt labels from a
    generated scenario question or ideal answer, rejecting void placeholder strings.

    >>> sanitize_scenario_text("]Factoid: What is the primary purpose of regression adjustments?", "question")
    'What is the primary purpose of regression adjustments?'
    >>> sanitize_scenario_text(",,Five propensity score subclasses remove over 90% of bias.", "answer")
    'Five propensity score subclasses remove over 90% of bias.'
    >>> sanitize_scenario_text(":# Factoid Question", "question")
    Traceback (most recent call last):
        ...
    ValueError: Void or placeholder scenario question rejected: ':# Factoid Question'
    """
    if not isinstance(raw, str):
        raise ValueError(f"Expected string for scenario {kind}, got {type(raw).__name__}.")

    cleaned = _LEADING_ARTIFACT_RE.sub("", raw.strip()).strip()
    cleaned = re.sub(r"^[\s\]\[,:;.#*\->`]+", "", cleaned).strip()

    if not cleaned or _VOID_PLACEHOLDER_RE.match(cleaned.rstrip("?.!:")):
        raise ValueError(f"Void or placeholder scenario {kind} rejected: {raw!r}")

    alpha_words = re.findall(r"[A-Za-z]{2,}", cleaned)
    if len(cleaned) < 12 or len(alpha_words) < 3:
        raise ValueError(f"Scenario {kind} lacks substantive content after sanitization: {raw!r}")

    return cleaned


class SyntheticQA(BaseModel):
    type: Literal["Factoid", "Reasoning"] = Field(
        description="Category of evaluation question ('Factoid' or 'Reasoning')."
    )
    question: str = Field(
        min_length=12,
        description="Self-contained evaluation question sentence with no prefix labels.",
    )
    answer: str = Field(
        min_length=12,
        description="Concise ground-truth answer sentence derived strictly from the source passage.",
    )
    keywords: List[str] = Field(
        min_length=1,
        description="3 to 5 distinct key terms from the passage required for retrieval grounding.",
    )

    @field_validator("question")
    @classmethod
    def validate_question(cls, v: str) -> str:
        return sanitize_scenario_text(v, "question")

    @field_validator("answer")
    @classmethod
    def validate_answer(cls, v: str) -> str:
        return sanitize_scenario_text(v, "answer")

    @field_validator("keywords", mode="before")
    @classmethod
    def clean_keywords(cls, v):
        if not isinstance(v, list):
            return v
        cleaned = []
        for item in v:
            kw = re.sub(r"^[\s\]\[,:;.#*\->`]+", "", str(item or "")).strip()
            if kw and len(kw) >= 2:
                cleaned.append(kw)
        return cleaned


class SyntheticQABatch(BaseModel):
    items: List[SyntheticQA] = Field(min_length=1, description="Generated benchmark scenario items.")


class ScenarioEvaluation(BaseModel):
    reasoning: str = Field(
        min_length=8,
        description="Step-by-step check that the question is specific, non-trivial, and explicitly answered by the text.",
    )
    passed: bool = Field(
        description="True only if both question and answer are substantive and strictly supported by the text."
    )


def generate_scenarios_for_document(document, stride=5, group_name=None, log_callback=print):
    rag_service = service_registry.rag_service
    ai_service = service_registry.ai_service

    readings = ReadingStrategy.objects.filter(
        document=document,
        strategy_description="Default Chunking",
    )
    if len(readings) > 1:
        strategy = readings.first()
        created = False
    else:
        strategy, created = ReadingStrategy.objects.get_or_create(
            document=document,
            strategy_description="Default Chunking",
        )
    if created or strategy.usages.count() == 0:
        log_callback("Reading document (Default Strategy)...")
        strategy.read_document(rag_service)

    chunk_ids = list(strategy.get_chunk_ids())
    total_chunks = len(chunk_ids)
    log_callback(f"Found {total_chunks} chunks. Processing every {stride}th chunk.")

    scenarios = []

    for i in range(0, total_chunks, stride):
        batch_ids = chunk_ids[i : i + stride]
        chunks = rag_service.store.mget(batch_ids)
        valid_chunks = [c for c in chunks if c]
        if not valid_chunks:
            continue

        text = "\n\n".join([c.page_content for c in valid_chunks])
        if len(text) < 100:
            continue

        log_callback(f"Generating from chunk block {i + 1} to {min(i + stride, total_chunks)} of {total_chunks}...")

        prompt = (
            "You are an expert technical examiner creating benchmark evaluation pairs strictly from the source passage.\n\n"
            f"SOURCE PASSAGE:\n{text[:4000]}\n\n"
            "Return JSON matching the schema with an `items` list containing two entries: "
            "one with `type`='Factoid' and one with `type`='Reasoning'.\n"
            "Rules for every item:\n"
            "- `question` must be a complete, natural English question ending in '?' with NO prefix labels "
            "(never start with 'Factoid:', 'Reasoning:', '# Question', or punctuation).\n"
            "- `answer` must be a direct, complete factual explanation supported strictly by the source passage "
            "with NO prefix labels (never start with 'Ideal Answer:' or punctuation).\n"
            "- `keywords` must list 3 to 5 specific domain terms appearing verbatim in the passage."
        )

        messages = [{"role": "user", "content": prompt}]

        try:
            batch = ai_service.generate_outline(
                messages=messages,
                response_schema=SyntheticQABatch,
                max_new_tokens=1024,
                temperature=0.4,
            )
            logger.info("SyntheticQABatch result: %s", batch)
            try:
                if isinstance(batch, dict):
                    if "error" in batch:
                        batch = None
                    else:
                        batch = SyntheticQABatch.model_validate(batch)
                elif isinstance(batch, str):
                    batch = SyntheticQABatch.model_validate_json(batch)
                elif isinstance(batch, list) and len(batch) > 0:
                    first = batch[0]
                    batch = (
                        SyntheticQABatch.model_validate(first)
                        if isinstance(first, dict)
                        else (SyntheticQABatch.model_validate_json(first) if isinstance(first, str) else first)
                    )
            except ValidationError as ve:
                batch = None
                logger.info("Rejected malformed SyntheticQABatch: %s", ve)
            except Exception as exc:
                batch = None
                logger.info("Error validating SyntheticQABatch: %s", exc)

            if batch and getattr(batch, "items", None):
                primary_chunk_id = chunk_ids[i]
                rag_chunk = RAGChunk.objects.filter(chunk_id=primary_chunk_id).first()
                for item in batch.items:
                    eval_prompt = (
                        "Verify this candidate benchmark question and answer against the source passage.\n\n"
                        f"SOURCE PASSAGE:\n{text[:4000]}\n\n"
                        f"CANDIDATE QUESTION: {item.question}\n"
                        f"CANDIDATE ANSWER: {item.answer}\n\n"
                        "First write `reasoning`, then set `passed` to true ONLY if the question is specific, "
                        "free of formatting artifacts, and the answer is explicitly supported by the source passage."
                    )

                    try:
                        eval_res = ai_service.generate_outline(
                            messages=[{"role": "user", "content": eval_prompt}],
                            response_schema=ScenarioEvaluation,
                            max_new_tokens=300,
                            temperature=0.2,
                        )
                        if isinstance(eval_res, dict):
                            if "error" in eval_res:
                                continue
                            eval_res = ScenarioEvaluation.model_validate(eval_res)
                        elif isinstance(eval_res, str):
                            eval_res = ScenarioEvaluation.model_validate_json(eval_res)
                        elif isinstance(eval_res, list) and len(eval_res) > 0:
                            first_ev = eval_res[0]
                            eval_res = (
                                ScenarioEvaluation.model_validate(first_ev)
                                if isinstance(first_ev, dict)
                                else (ScenarioEvaluation.model_validate_json(first_ev) if isinstance(first_ev, str) else first_ev)
                            )

                        if eval_res.passed:
                            scenarios.append(
                                BenchmarkScenario(
                                    question=item.question,
                                    ideal_answer=item.answer,
                                    expected_keywords=item.keywords,
                                    source_doc=document,
                                    source_chunk=rag_chunk,
                                )
                            )
                        else:
                            log_callback(f"Filtered low-quality scenario: {item.question} - {eval_res.reasoning}")
                    except Exception as exc:
                        logger.warning("Failed to evaluate scenario '%s': %s", item.question, exc)

        except Exception as exc:
            import traceback
            log_callback(f"Failed to generate for chunk {i}: {exc}\n{traceback.format_exc()}")

    if scenarios:
        name = group_name or f"Synthetic - {document.title}"
        group, _ = ScenarioGroup.objects.get_or_create(name=name)

        saved_scenarios = BenchmarkScenario.objects.bulk_create(scenarios)
        group.scenarios.add(*saved_scenarios)
        log_callback(f"Created {len(saved_scenarios)} scenarios in group '{name}'")
        return len(saved_scenarios)

    return 0

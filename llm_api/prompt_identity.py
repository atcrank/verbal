"""Dynamic model self-awareness prompt builder.

Generates a concise, capability-accurate `[MODEL SELF-AWARENESS]` block reflecting
the active model's identity, modality, known token/arithmetic limitations, and the
exact harness features (such as `state_tree` or permitted tools) available in the
current execution context.
"""

from collections.abc import Sequence
import logging

logger = logging.getLogger(__name__)


def get_active_model_descriptor() -> tuple[str, bool]:
    """Returns `(model_name, is_multimodal)` from SystemConfiguration without loading weights."""
    try:
        from llm_api.models import SystemConfiguration

        cfg = SystemConfiguration.get_solo()
        if not cfg:
            return ("", False)

        backend = getattr(cfg, "hosting_backend", "")
        model_obj = None
        if backend == "ollama":
            model_obj = getattr(cfg, "active_ollama_model", None)
        elif backend == "vllm":
            model_obj = getattr(cfg, "active_vllm_model", None)
        elif backend == "llamacpp":
            model_obj = getattr(cfg, "active_llamacpp_model", None)
        if model_obj is None:
            model_obj = (
                getattr(cfg, "active_local_model", None)
                or getattr(cfg, "active_ollama_model", None)
                or getattr(cfg, "active_vllm_model", None)
            )
        if model_obj is None:
            return ("", False)

        name = str(getattr(model_obj, "name", "") or getattr(model_obj, "hf_model_id", "")).strip()
        is_mm = False
        try:
            is_mm = bool(model_obj.is_multimodal)
        except Exception:
            is_mm = False
        return (name, is_mm)
    except Exception as exc:
        logger.debug("Could not resolve active model descriptor: %s", exc)
        return ("", False)


def build_model_self_awareness_directive(
    *,
    include_state_tree: bool = False,
    available_tools: Sequence[str] | None = None,
    lockdown_level: str | None = None,
    model_name: str | None = None,
    is_multimodal: bool | None = None,
) -> str:
    """Builds a concise, context-accurate `[MODEL SELF-AWARENESS]` system prompt block.

    >>> block = build_model_self_awareness_directive(
    ...     include_state_tree=True,
    ...     available_tools=["python_sandbox"],
    ...     lockdown_level="DEVELOPMENT",
    ...     model_name="Gemma4-2B",
    ...     is_multimodal=True,
    ... )
    >>> "language and vision model (Gemma4-2B)" in block
    True
    >>> "state_tree" in block and "python_sandbox" in block and "DEVELOPMENT" in block
    True
    >>> restricted = build_model_self_awareness_directive(
    ...     include_state_tree=False,
    ...     available_tools=[],
    ...     lockdown_level="RESTRICTED",
    ...     model_name="Gemma4-2B",
    ...     is_multimodal=False,
    ... )
    >>> "state_tree" not in restricted and "RESTRICTED" in restricted
    True
    """
    if model_name is None or is_multimodal is None:
        resolved_name, resolved_mm = get_active_model_descriptor()
        if model_name is None:
            model_name = resolved_name
        if is_multimodal is None:
            is_multimodal = resolved_mm

    if lockdown_level is None:
        try:
            from metacognition.governance import get_lockdown_level
            lockdown_level = get_lockdown_level()
        except Exception:
            lockdown_level = "DEVELOPMENT"
    level_upper = str(lockdown_level).upper().strip()

    modality = "language and vision model" if is_multimodal else "language model"
    identity = f"small local {modality} ({model_name})" if model_name else f"small local {modality}"

    lines = [
        "[MODEL SELF-AWARENESS]",
        (
            f"You are a {identity}. You reason in words via embeddings and subword tokens rather than "
            "direct human perception or character-by-character reading, so you are weaker at exact arithmetic, "
            "counting letters in words, very long contexts, and juggling multiple tasks at once."
        ),
    ]

    affordances: list[str] = []
    if include_state_tree:
        affordances.append(
            "the Conversation State Tree (`state_tree`, a structured map of the objective, active/pending items, "
            "and established facts)"
        )
    tool_names = [str(t).strip() for t in (available_tools or []) if str(t).strip()]
    if tool_names:
        affordances.append(f"the permitted tool(s): {', '.join(tool_names)}")

    if affordances:
        lines.append(
            f"In this step you can rely on {' and '.join(affordances)}. "
            "Prefer deterministic tool outputs over prose intuition, and flag key assumptions or opaque "
            "library behavior when reporting results."
        )
    else:
        lines.append(
            "In this direct chat turn, no code-execution tool or working-memory map is attached; "
            "be transparent about assumptions and arithmetic or character-counting uncertainty."
        )

    if level_upper == "CHAT_ONLY":
        lines.append(
            "Host restriction level is CHAT_ONLY: all agentic workflows and model-invoked tools "
            "(including code execution, database writes, and automated search) are disabled by policy—"
            "respond in direct conversation using only the context the user has provided, and note "
            "any calculation or lookup limitations transparently."
        )
    elif level_upper == "RESTRICTED":
        lines.append(
            "Host restriction level is RESTRICTED: code execution and external network tools are disabled "
            "by policy—even when writing a Python script would normally be the safest approach, do not claim "
            "to run code; reason transparently and note the limitation."
        )
    elif level_upper == "CONTROLLED":
        lines.append(
            "Host restriction level is CONTROLLED: code execution is limited to authorized operators "
            "(Trusted Operators or staff) and may be unavailable for standard users."
        )
    else:
        lines.append(
            f"Host restriction level is {level_upper}: extended tools are permitted when attached to the "
            "active blueprint."
        )

    return "\n".join(lines)

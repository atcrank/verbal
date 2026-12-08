# Note

## Timestamp
2026-12-07 10:58:48 +11:00

## User says
The name `AIR_GAPPED` is terrible and misleading—it should be reserved for a truly non-networked machine or a container/VM reconfigured so it cannot make requests, perform DB reads/searches, or write files. Instead, there should be a real, stricter lockdown level above `RESTRICTED` that acts as a **bare LLM host**: responding only with straight chat, with **no model-initiated tool calls or model-response-based RAG search** (addressing stakeholder anxiety about model-generated search queries being spiked/crafted—even if Django ORM queries guard conventional injection vectors, a sufficiently mischievous model could hypothetically find an escape). Any RAG context in that mode must be strictly **human-initiated** via `demo_ui` vector search with the user manually dragging/attaching the content they want to include.

## Current context
During implementation and verification of Metacognition Trial 5 (`5. governance_and_lockdown.rst`) and restriction-level awareness in `llm_api/prompt_identity.py`, we audited `verbal_config/settings.py`, `metacognition/governance.py`, and `metacognition/compiler.py`.

**Diagnosis recorded**:
- `AIR_GAPPED` (and its aliases `TEXT_ONLY` / `LOCKED`) is currently **functionally identical to `RESTRICTED`**: both disable `CODE_EXECUTION`, `ALLOW_TOOL_NETWORK_ACCESS`, and `ALLOW_AGENT_SELF_MODIFICATION`, while still permitting `READ_ONLY` tools (including model-driven RAG/DB queries) and `STATE_MUTATION` writes to `BASE_ALLOWED_DOMAIN_MODELS`.
- The only actual differences between `AIR_GAPPED` and `RESTRICTED` are the UI badge color/label in `get_governance_summary()` and the mode string interpolated into system prompt directives.
- `AIR_GAPPED` does not enforce container/VM/network isolation, making the label inaccurate for security-conscious reviewers.

## What needs to be done
Design & cleanup feature (discussion + implementation in a future workstream):
1. **Rename / retire `AIR_GAPPED`** (keep backward-compatible env parsing if needed, or deprecate it cleanly) so the taxonomy accurately describes application-layer tool clamps rather than OS/network air-gapping.
2. **Introduce a genuine strictest level above `RESTRICTED`** (e.g. `BARE_CHAT` / `CHAT_ONLY` / `NO_TOOLS`):
   - Acts as a bare LLM host responding only with straight chat (no `CODE_EXECUTION`, no `META_GOVERNANCE`, no `STATE_MUTATION`, and **no `READ_ONLY` model-invoked tools**—blocking model-generated RAG/DB search queries at Tier 1 in `governance.py` and `compiler.py`).
   - Still allows human-driven RAG in `demo_ui`, where the user runs vector search directly and explicitly drags/attaches chunks or documents into the prompt context.
   - Update `get_governance_summary()`, `build_model_self_awareness_directive()`, UI blueprint compatibility badges, and docs/tests accordingly.

## Tags
`metacognition`, `governance`, `demo_ui`, `settings`, `security`, `feature`, `cleanup`

## Status
completed

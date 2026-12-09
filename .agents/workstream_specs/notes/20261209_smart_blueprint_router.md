# Note

## Timestamp
2026-12-09 10:58:28 +11:00

## User says
As multiple composable Domain Packs (e.g. `home_admin_manager`, `money_manager`, `creative`) are enabled together, keeping the interface cohesive without asking too much of the user is a key challenge. Add a small decision model ("Smart Router") that can switch tasks to the best Blueprint from an undirected chat instead of forcing the user to pick from a dropdown up front.

## Current context
Architectural discussion following the Domain Packs / multi-manager vision. Currently `demo_ui` requires the user to manually choose between Direct Chat and a specific `CognitiveBlueprint` before sending a message.

## What needs to be done
Feature design & implementation:
1. **Auto-Routing Decision Step**: Introduce a lightweight structured-output classifier (using existing Outlines/JSON schema path or a fast small/CPU mini-model) that reads the user's message plus concise descriptions of active, governance-permitted Blueprints and selects `direct_chat`, a best-fit Blueprint, or a user-confirmable suggestion pill when confidence is moderate.
2. **Cohesive `demo_ui` Default**: Offer an `"Auto (Smart Route)"` default alongside manual Blueprint selection, clearly indicating which Blueprint was chosen when a task is routed.
3. **Governance Integration**: Automatically bypass the router in `CHAT_ONLY` mode (straight chat only) and exclude `LOCKED` blueprints from candidate choices in `RESTRICTED`/`CONTROLLED` modes.

## Tags
`metacognition`, `demo_ui`, `llm_api`, `ux`, `feature`

## Status
pending

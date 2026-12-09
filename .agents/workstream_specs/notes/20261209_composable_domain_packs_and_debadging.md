# Note

## Timestamp
2026-12-09 10:58:28 +11:00

## User says
Isolate and group metacognition seeds, tools, and hardcoded system tools into composable "Domain Packs", along with debadging (packaging site name, tagline, and site styles into a theme/profile). The vision is for this project to serve as shared infrastructure for domain-focused managers—e.g. a Knowledge Manager, Home Admin Manager, Money Manager, and Creative Work Manager (using Blueprints for story development sequences)—where a user can start with `home_admin_manager` and later add `money_manager` to get cross-pack synergies (e.g. `home_admin_manager` noticing rising power costs and `money_manager` evaluating energy retailers, insulation, or a home battery).

## Current context
Architectural discussion after completing Trials 1–13, `CHAT_ONLY` lockdown mode, stop button, and scoped SSE IDs. Current codebase concentrates branding in ~6 template/view files and centralizes all seeds/tools/write-allowlists in `metacognition/seed.py`, `metacognition/actions.py`, `metacognition/meta_tools.py`, and `metacognition/governance.py`.

## What needs to be done
Architecture & refactoring feature:
1. **Debadging & Site Profile**: Extract site name, tagline, CSS palette variables, landing page cards, and default system prompt into a configurable `SiteProfile` / theme pack rather than hardcoding "reason / study design".
2. **Core vs. Domain Pack Registry**: Allow each Django app/pack to register its own `ToolDefinition`s, `ResponseSchema`s, `CognitiveBlueprint` seeds, and allowlisted `write_django_model` domain models via `AppConfig.ready()` / pack manifest, decoupling `metacognition` from direct imports of `grips`, `background_resources`, and `benchmarking`.
3. **Cross-Pack Synergy Layer**: Enable installed packs in a single deployment (`VERBAL_ACTIVE_PACKS=...`) to share structured facts/events (e.g. via `state_tree` or a shared domain-fact/event bus) without tight pack-to-pack code coupling.

## Tags
`metacognition`, `demo_ui`, `verbal_config`, `architecture`, `feature`, `refactor`

## Status
pending

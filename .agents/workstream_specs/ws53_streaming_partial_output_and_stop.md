# WS53: Throttled Partial-Output Streaming & Mid-Generation Stop

**Branch:** `feat/streaming-partial-output-and-stop`  
**Status:** In Progress (Phase 1: Direct Chat + Cross-Process Stop)

## Overview
Delivers throttled partial LLM output every 2.0 seconds via delta-over-`pg_notify` (zero DB reads/writes per normal flush) across all backends (PyTorch/HuggingFace `reason-inference`, vLLM, Ollama, llama.cpp, and external OpenAI-compatible APIs), backed by a PostgreSQL `RuntimeFlag` table for true cross-process Stop cancellation and reconnect recovery.

## Design Decisions
1. **Flush interval:** `PARTIAL_FLUSH_INTERVAL_SECONDS = 2.0` (configurable via `settings.LLM_STREAM_FLUSH_INTERVAL_SECONDS`).
2. **Delta-over-`pg_notify`:** Worker emits `{"delta": new_chunk, "log_id": ..., "run_id": ...}` directly in `pg_notify` when `len(delta.encode("utf-8")) <= 5000`; `demo_ui/views.py` accumulates deltas in memory per SSE stream (0 DB I/O per flush). A reconnect snapshot is written to `RuntimeFlag(partial_gen_{run_id})` every ~10s (or when a delta exceeds 5000 bytes, in which case `partial` carries `"use_snapshot": True`).
3. **Cross-process Stop:** `RuntimeFlag` model in `verbal_tasks` backs `set_runtime_flag` / `get_runtime_flag` / `is_runtime_flag_set` / `clear_runtime_flag` so `reason-worker` sees cancellation requests issued by `reason-web`.
4. **Inference streaming:** `OpenAIChatCompletionIn` gains `stream: bool = False`. `reason-inference` uses `transformers.TextIteratorStreamer` + `_EventStoppingCriteria` in a worker thread, yielding standard OpenAI SSE chunks and releasing `self._lock` cleanly on disconnect.
5. **Phase 2 (deferred):** Cognitive Blueprint final prose step streaming.

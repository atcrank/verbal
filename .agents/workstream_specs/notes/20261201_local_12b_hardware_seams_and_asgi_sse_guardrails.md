# Local 12B Hardware Envelopes, Process Seams & ASGI SSE Streaming Guardrails

## Timestamp
2026-12-01 08:16:00 AEDT

## User says
"I think we should make some lessons-learned notes. What do you think summarises or connects these recent issues and fixes for them?"

## Current context
Across WS44–WS48, activating Gemma 4 12B (NF4) on a 16 GB GPU under CUDA 12.8 and streaming long deliberations to `demo_ui` exposed a connected chain of "silent fallback" seam failures and mock-sized defaults (`systemd` `EnvironmentFile=` overriding `VERBAL_ROLE=inference`, `torchao` lazy import C++ ABI collisions masked as missing `sentence-transformers`, `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` failing on non-VMM CUDA drivers, `transformers`' contiguous warmup exceeding `13.69 GiB` free VRAM, Django ASGI buffering synchronous `StreamingHttpResponse` iterators via `sync_to_async(list)`, `30s` `LISTEN` timeouts closing SSE streams with `200 OK` EOF, and `pg_notify`'s 8 KB limit truncating >10 KB 12B responses).

## What needs to be done
Treat the following as **enduring engineering guardrails** whenever modifying `llm_api`, `deploy`, `verbal_tasks`, or SSE endpoints:
1. **Pin Process Identity & Package Boundaries Explicitly (Never Rely on Silent Fallbacks)**:
   - Pin `VERBAL_ROLE` via `exec /usr/bin/env VERBAL_ROLE=<role>` in `systemd` `ExecStart` so `EnvironmentFile=.env` can never silently demote `inference`, `worker`, or `scheduler` to `web`.
   - Under the CUDA 12.8 ceiling (`torch>=2.6.0,<2.9.0`), keep `torchao` uninstalled at deploy time (`build_torchao_prune_cmd`) and quarantined via `sys.modules["torchao"] = None` rather than shimming PyTorch 2.9+ internals.
   - Keep auxiliary embeddings (`RAGService`) on CPU across all `systemd` roles (`web`, `worker`, `scheduler`, `inference`) unless `REASON_EMBEDDING_DEVICE` is explicitly set.
   - Preserve single-line boundary diagnostics (`[quantization=..., 4bit_active=..., dtype=..., vram_free_before=...]`) and never swallow underlying `ImportError`/driver causes inside generic wrapper exceptions.
2. **Design Memory & Allocator Settings Around Actual Free VRAM and Standard `cudaMalloc`**:
   - Never inject `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` by default; it requires CUDA Driver Virtual Memory Management APIs unavailable on WSL2 and several Linux/driver setups (`Operation not supported by CUDA driver`).
   - Always pass explicit 16-bit `dtype=` alongside `BitsAndBytesConfig` so non-quantized embeddings/norms do not default to FP32, bypass `transformers`' monolithic `caching_allocator_warmup` on quantized or `< 20 GiB` loads, and retain 4-bit GPU+CPU hybrid offload (`_infer_bnb_hybrid_device_map`) as an OOM safety net when checkpoints approach free VRAM.
3. **Stream Real-Time SSE via `DatastarSSE.streaming_response` & Treat `pg_notify` Strictly as a Doorbell**:
   - Under `granian --interface asgi`, never pass a raw synchronous `def` generator to `StreamingHttpResponse`; always route through `DatastarSSE.streaming_response(request, sync_gen_fn, async_gen_fn)` so `ASGIRequest` uses native async `psycopg` `LISTEN` (or chunked `sync_to_async(next)`) without full-stream buffering.
   - Size generation SSE listeners for real 12B runtimes (`timeout=600.0s` matching Nginx `proxy_read_timeout`, emitting `: keepalive` on 15s heartbeats and reconciling against PostgreSQL on heartbeats/exit).
   - Because PostgreSQL `pg_notify` truncates payloads above 8,000 bytes, always persist full responses to `PromptResponseLog` *before* `NOTIFY` and read the authoritative untruncated text back from `PromptResponseLog` upon receiving `"completed"`.

## Tags
llm_api, deploy, verbal_tasks, demo_ui, metacognition, cuda, vram, bitsandbytes, torchao, systemd, asgi, granian, datastar, sse, pg_notify, lessons_learned, enduring

## Status
enduring

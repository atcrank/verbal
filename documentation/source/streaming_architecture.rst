Streaming, SSE & Cancellation Architecture
==========================================

This guide explains how **reason** streams partial LLM output and live UI updates
from background workers and inference servers to the browser, how cross-process
**Stop** cancellation works, and how to add or maintain Datastar SSE endpoints
safely under Granian ASGI.

Overview: The Three-Hop Pipeline
--------------------------------

In production, **reason** separates responsibilities across distinct ``systemd``
processes (``reason-web``, ``reason-worker``, and ``reason-inference`` /
containerized backends) communicating over HTTP and PostgreSQL (zero Redis):

.. code-block:: text

   Browser (Datastar SSE)
     ▲  SSE morphs + : keepalive (Granian ASGI, Nginx proxy_buffering off)
     │
   reason-web  (demo_ui / metacognition / work_organisation)
     ▲  PostgreSQL LISTEN/NOTIFY (doorbell + small deltas) & RuntimeFlag table
     │
   reason-worker  (django.tasks worker: llm_api.tasks / metacognition.tasks)
     ▲  HTTP POST /v1/chat/completions  (stream: true -> OpenAI SSE deltas)
     │
   Inference Backend  (reason-inference PyTorch/HF | vLLM | Ollama | llama.cpp | External API)

Hop 1: Inference Backend → Worker (OpenAI SSE)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

* **Container & External Backends (vLLM, Ollama, llama.cpp, OpenAI):**
  Natively support ``"stream": true`` on ``POST /v1/chat/completions``, returning
  ``text/event-stream`` lines of the form
  ``data: {"choices": [{"delta": {"content": "..."}}]}`` terminated by
  ``data: [DONE]``.
* **Local PyTorch / Hugging Face (``reason-inference``):**
  ``llm_api/api.py`` (``openai_chat_completions``) accepts ``stream: bool = False``
  on ``OpenAIChatCompletionIn``. When ``stream=True`` (for unstructured chat, not
  ``json_schema``), it returns a ``StreamingHttpResponse`` powered by
  ``AIService.stream_local_response()`` in ``llm_api/ai_service.py``:

  - Runs ``self.model.generate(...)`` in a daemon thread with
    ``transformers.TextIteratorStreamer(skip_prompt=True, skip_special_tokens=True)``.
  - Attaches ``_EventStoppingCriteria(cancel_event)`` so that if the HTTP client
    closes the connection (user clicked **Stop**), the ``finally:`` block sets
    ``cancel_event``, halts token generation immediately, joins the thread, and
    releases ``self._lock``.
* **Worker HTTP Consumer:**
  ``AIService._execute_openai_standard_request()`` switches to
  ``_consume_openai_stream_request()`` whenever an ``on_chunk`` callback is passed
  (and ``response_schema is None``, ``num_return_sequences == 1``, ``not tools``).
  Structured JSON / Outlines FSM, RAG, benchmarking, and tool calls remain
  non-streaming and untouched.

Hop 2: Worker → PostgreSQL (2s Delta-Over-``pg_notify``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

In ``llm_api/tasks.py`` (``task_generate_response``):

* **Why throttled deltas instead of per-token or full-text DB writes:**
  1. PostgreSQL ``pg_notify`` has an **8,000-byte payload limit**.
  2. Writing to PostgreSQL on every token creates unnecessary DB churn under
     multi-user load; morphing the DOM on every token causes browser jank.
* **How it works:**
  - The worker buffers incoming tokens and flushes every
    ``PARTIAL_FLUSH_INTERVAL_SECONDS`` (**2.0s** by default, configurable via
    ``settings.LLM_STREAM_FLUSH_INTERVAL_SECONDS``).
  - For normal flushes (``<= 5000`` UTF-8 bytes), the worker publishes only the
    **new delta** directly in ``pg_notify``:
    ``publish_pg_event(f"verbal_events_{run_id}", "partial", {"delta": delta_text, ...})``.
    This performs **zero DB writes and zero DB reads** per flush.
  - Every ``PARTIAL_SNAPSHOT_INTERVAL_SECONDS`` (**10.0s**) — or immediately if a
    single flush exceeds 5,000 bytes — the worker writes the accumulated text to
    ``RuntimeFlag(key=f"partial_gen_{run_id}")`` so a browser that reconnects or
    reloads mid-generation immediately recovers the text generated so far.
  - ``PromptResponseLog.generated_response`` stays **empty** until completion or
    cancellation so ``_read_completed_generation_log()`` never mistakes in-flight
    partial output for a completed turn.

Hop 3: ``reason-web`` → Browser (Datastar SSE under Granian ASGI)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

* **ASGI Buffering Guardrail:**
  Under ``granian --interface asgi``, Django buffers a raw synchronous generator
  passed to ``StreamingHttpResponse`` via ``sync_to_async(list)`` (blocking the
  entire response until EOF). **Every long-lived SSE endpoint MUST route through**
  ``DatastarSSE.streaming_response(request, sync_gen_fn, async_gen_fn)`` and use
  ``subscribe_pg_events_async`` with a 600s timeout (matching Nginx
  ``proxy_read_timeout 600s;``) and ``: keepalive`` heartbeats.
* **Delta Accumulation & Morphing:**
  In ``demo_ui/views.py`` (``stream_generation``), the generator keeps
  ``accumulated_partial`` in memory, appends each ``"partial"`` delta, and emits
  ``DatastarSSE.patch_elements(..., selector=f"#gen-stream-{run_id}", mode="morph")``
  rendering HTML-escaped ``pre-wrap`` text alongside the active **Stop** button.
  On ``"completed"`` or ``"cancelled"``, it reads the authoritative text from
  ``PromptResponseLog`` and morphs in the final Markdown render.

Cross-Process Stop Cancellation
-------------------------------

Because ``reason-web`` and ``reason-worker`` run as separate OS processes,
cancellation flags cannot live in a process-local dictionary:

1. Clicking **Stop** (direct chat or Cognitive Blueprint) calls
   ``window.cancelBlueprintRun(run_id, btn)`` → ``POST /api/meta/cancel_run/`` →
   ``metacognition.events.set_cancellation_flag(run_id)``.
2. ``set_runtime_flag()`` in ``verbal_tasks/postgres_events.py`` upserts a row in
   the PostgreSQL ``RuntimeFlag`` table (``verbal_tasks.models.RuntimeFlag``) with
   a TTL, and broadcasts a ``"cancelled"`` event over ``pg_notify``.
3. In ``reason-worker``, ``should_cancel=lambda: is_cancelled(run_id)`` reads
   ``RuntimeFlag`` from PostgreSQL:
   - Closes the streaming HTTP connection to the inference backend (triggering
     ``_EventStoppingCriteria`` on local PyTorch/HF or aborting server-side
     generation on vLLM/Ollama/llama.cpp).
   - Raises ``GenerationCancelledError(partial_text=...)`` (never retried by
     ``_execute_generation_with_retries``).
   - Persists the cleaned partial text + ``*[Stopped by user]*`` to
     ``PromptResponseLog``, clears ``partial_gen_{run_id}`` and the cancel flag,
     and publishes ``"cancelled"``.

Surface-by-Surface Map
----------------------

.. list-table::
   :header-rows: 1
   :widths: 22 28 50

   * - Surface
     - Endpoint(s)
     - Streaming & Cancellation Behavior
   * - **Demo UI — Direct Chat**
     - ``/demo/stream_generation/``
       (``demo_ui/views.py``)
     - Async ``psycopg`` LISTEN (600s). Accumulates 2s ``"partial"`` deltas,
       recovers from ``RuntimeFlag`` snapshots on reconnect, renders **Stop**
       button, persists partial text on cancel.
   * - **Demo UI — Blueprints & GRIPS Blueprints**
     - ``/api/meta/stream_blueprint/``
       (``metacognition/api.py``)
     - Async ``psycopg`` LISTEN (600s). Streams step progress, Thinking Trace,
       tool approvals, and final synthesis. Cross-process **Stop** now works
       reliably across ``reason-web`` / ``reason-worker`` via ``RuntimeFlag``.
   * - **Work Organisation — Whiteboard Sync**
     - ``/api/whiteboard/stream_session/{id}/``
       (``work_organisation/api.py``)
     - Async ``psycopg`` LISTEN (600s) via ``stream_whiteboard_events_async``
       with ``: keepalive`` heartbeats and sync WSGI fallback.
   * - **Work Organisation — Live AI Stream**
     - ``/api/whiteboard/stream_response/``
       (``work_organisation/api.py``)
     - True incremental streaming via ``generate_response2(..., on_chunk=...)``
       and a background producer thread; client disconnect sets ``cancel_event``.
   * - **GRIPS Wiki — Live Search**
     - ``/grips/wiki/live-search/``
       (``grips/wiki_views.py``)
     - One-shot Datastar SSE morph (``lambda: iter([sse_data])``) — no long-lived
       ``LISTEN`` connection needed.

Multi-User Scaling Notes
------------------------

* **Flush throughput:** With 2s delta-over-``pg_notify``, normal partial flushes
  do **0 DB reads/writes**, and 10s reconnect snapshots are tiny primary-key
  upserts (~5 writes/sec at 50 simultaneous active generations).
* **PostgreSQL connection ceiling (future work):** Each open ``LISTEN`` SSE tab
  currently holds one dedicated ``psycopg`` connection. For high multi-user
  concurrency (e.g. >80 simultaneous open Work Organisation tabs against default
  ``max_connections=100``), replace per-stream ``LISTEN`` connections with a
  single shared per-process ``LISTEN`` multiplexer fanning out in memory via
  ``asyncio.Queue``. The delta-over-``pg_notify`` envelope already fits that
  model cleanly without changing callers.

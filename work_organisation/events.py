import json
import logging
import time
from typing import AsyncGenerator, Generator, Optional
from django.conf import settings

from verbal_tasks.postgres_events import (
    publish_pg_event,
    subscribe_pg_events_async,
    subscribe_pg_events_sync,
)

logger = logging.getLogger(__name__)


def get_whiteboard_channel(session_id: str | int) -> str:
    return f"verbal_whiteboard_{session_id}"


def publish_whiteboard_event(session_id: str | int, event_type: str, payload: dict) -> bool:
    """
    Publishes a whiteboard mutation event (card_added, card_moved, clustered, ai_stream)
    to PostgreSQL Pub/Sub for real-time synchronization across all participating clients.
    """
    channel = get_whiteboard_channel(session_id)
    payload_with_session = dict(payload)
    payload_with_session["session_id"] = str(session_id)
    return publish_pg_event(channel, event_type, payload_with_session)


def format_datastar_sse(event_type: str, data: dict, fragment_html: Optional[str] = None) -> str:
    """
    Formats an event for Datastar SSE consumption.
    Supports both signal merges and fragment merges via DatastarSSE.
    """
    from metacognition.datastar import DatastarSSE

    if fragment_html:
        return DatastarSSE.patch_elements(fragment_html)

    lines = []
    lines.append(f"event: {event_type}")
    lines.append(f"data: {json.dumps(data)}")
    lines.append("\n")
    return "\n".join(lines)


def stream_whiteboard_events(session_id: str | int, timeout: float = 600.0) -> Generator[str, None, None]:
    """
    Synchronous generator yielding real-time SSE events for a whiteboard session
    over PostgreSQL LISTEN/NOTIFY (WSGI fallback).
    """
    channel = get_whiteboard_channel(session_id)

    # Initial connection ping
    yield format_datastar_sse("connected", {"session_id": str(session_id), "status": "active"})

    try:
        for event in subscribe_pg_events_sync(channel, timeout=timeout):
            event_type = event.get("event", "message")
            if event_type == "heartbeat":
                yield ": keepalive\n\n"
                continue

            event_data = event.get("data", {})
            yield format_datastar_sse(event_type, event_data)

    except GeneratorExit:
        logger.debug(f"Whiteboard SSE stream closed for session {session_id}")
    except Exception as e:
        logger.error(f"Whiteboard SSE stream error for session {session_id}: {e}")


async def stream_whiteboard_events_async(
    session_id: str | int,
    timeout: float = 600.0,
) -> AsyncGenerator[str, None]:
    """
    Native async generator yielding real-time SSE events for a whiteboard session
    over async psycopg LISTEN/NOTIFY (prevents Granian ASGI full-stream buffering).
    """
    channel = get_whiteboard_channel(session_id)

    yield format_datastar_sse("connected", {"session_id": str(session_id), "status": "active"})

    try:
        async for event in subscribe_pg_events_async(channel, timeout=timeout):
            event_type = event.get("event", "message")
            if event_type == "heartbeat":
                yield ": keepalive\n\n"
                continue

            event_data = event.get("data", {})
            yield format_datastar_sse(event_type, event_data)

    except GeneratorExit:
        logger.debug(f"Async whiteboard SSE stream closed for session {session_id}")
    except Exception as e:
        logger.error(f"Async whiteboard SSE stream error for session {session_id}: {e}")

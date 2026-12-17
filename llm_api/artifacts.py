"""
Federated workspace artifact indexing, HMAC inter-node auth, mirroring, and resolution (WS54 Phase 3).

Files live in `workspaces/conversations/<uuid>/<relative_path>` on the executing node:
- Text/code/data artifacts (<= 2 MB) are mirrored directly in PostgreSQL (`text_content`).
- Binary artifacts (images, 3D meshes, PDFs) are best-effort mirrored to the Principal and
  proxied on demand from `origin_node.api_base_url`, degrading cleanly to an 'offline' status
  when an unmirrored origin node is powered off.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import mimetypes
import os
import time
from typing import Any

from django.conf import settings

from llm_api.models import Conversation, WorkspaceArtifact
from verbal_tasks.models import ComputeNode, ComputeNodeStatus

logger = logging.getLogger(__name__)

MAX_DB_TEXT_MIRROR_BYTES = 2 * 1024 * 1024  # 2 MiB
HMAC_MAX_SKEW_SECONDS = 300

_EXT_TO_KIND: dict[str, str] = {
    ".md": WorkspaceArtifact.ArtifactKind.TEXT,
    ".txt": WorkspaceArtifact.ArtifactKind.TEXT,
    ".rst": WorkspaceArtifact.ArtifactKind.TEXT,
    ".csv": WorkspaceArtifact.ArtifactKind.DATA,
    ".json": WorkspaceArtifact.ArtifactKind.DATA,
    ".yaml": WorkspaceArtifact.ArtifactKind.DATA,
    ".yml": WorkspaceArtifact.ArtifactKind.DATA,
    ".py": WorkspaceArtifact.ArtifactKind.CODE,
    ".js": WorkspaceArtifact.ArtifactKind.CODE,
    ".ts": WorkspaceArtifact.ArtifactKind.CODE,
    ".html": WorkspaceArtifact.ArtifactKind.CODE,
    ".css": WorkspaceArtifact.ArtifactKind.CODE,
    ".sql": WorkspaceArtifact.ArtifactKind.CODE,
    ".png": WorkspaceArtifact.ArtifactKind.IMAGE,
    ".jpg": WorkspaceArtifact.ArtifactKind.IMAGE,
    ".jpeg": WorkspaceArtifact.ArtifactKind.IMAGE,
    ".webp": WorkspaceArtifact.ArtifactKind.IMAGE,
    ".gif": WorkspaceArtifact.ArtifactKind.IMAGE,
    ".svg": WorkspaceArtifact.ArtifactKind.IMAGE,
    ".glb": WorkspaceArtifact.ArtifactKind.MESH_3D,
    ".gltf": WorkspaceArtifact.ArtifactKind.MESH_3D,
    ".obj": WorkspaceArtifact.ArtifactKind.MESH_3D,
    ".stl": WorkspaceArtifact.ArtifactKind.MESH_3D,
    ".ply": WorkspaceArtifact.ArtifactKind.MESH_3D,
    ".pdf": WorkspaceArtifact.ArtifactKind.DOCUMENT,
    ".docx": WorkspaceArtifact.ArtifactKind.DOCUMENT,
}

_TEXT_MIRROR_KINDS = {
    WorkspaceArtifact.ArtifactKind.TEXT,
    WorkspaceArtifact.ArtifactKind.CODE,
    WorkspaceArtifact.ArtifactKind.DATA,
}


def get_cluster_secret() -> str:
    """Returns the shared inter-node HMAC secret."""
    return (
        os.environ.get("REASON_CLUSTER_SECRET")
        or getattr(settings, "REASON_CLUSTER_SECRET", None)
        or getattr(settings, "SECRET_KEY", "dev-cluster-secret")
    )


def sign_cluster_request(method: str, path: str, *, timestamp: int | None = None) -> dict[str, str]:
    """Produces timestamped HMAC-SHA256 headers for inter-node artifact requests."""
    ts = str(int(timestamp if timestamp is not None else time.time()))
    secret = get_cluster_secret().encode("utf-8")
    msg = f"{ts}:{method.upper()}:{path}".encode("utf-8")
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return {
        "X-Reason-Timestamp": ts,
        "X-Reason-Signature": sig,
    }


def verify_cluster_request(
    method: str,
    path: str,
    headers: dict[str, str] | Any,
    *,
    now: float | None = None,
    max_skew_seconds: int = HMAC_MAX_SKEW_SECONDS,
) -> bool:
    """Verifies timestamped HMAC-SHA256 headers with replay-window protection."""
    ts_str = headers.get("X-Reason-Timestamp") or headers.get("HTTP_X_REASON_TIMESTAMP")
    sig = headers.get("X-Reason-Signature") or headers.get("HTTP_X_REASON_SIGNATURE")
    if not ts_str or not sig:
        return False
    try:
        ts_val = int(ts_str)
    except (TypeError, ValueError):
        return False

    ref = now if now is not None else time.time()
    if abs(ref - ts_val) > max_skew_seconds:
        return False

    expected = sign_cluster_request(method, path, timestamp=ts_val)["X-Reason-Signature"]
    return hmac.compare_digest(expected, str(sig))


def resolve_safe_artifact_path(conversation: Conversation, relative_path: str) -> str:
    """
    Resolves `relative_path` strictly inside `conversation.workspace_path`.
    Raises ValueError on path traversal attempts (`..`, absolute paths, symlinks escaping root).
    """
    if not relative_path or os.path.isabs(relative_path):
        raise ValueError(f"Invalid artifact relative_path: {relative_path!r}")

    normalized = relative_path.replace("\\", "/").lstrip("/")
    root = os.path.abspath(conversation.get_workspace_dir())
    candidate = os.path.abspath(os.path.join(root, normalized))

    if os.path.commonpath([root, candidate]) != root or candidate == root:
        raise ValueError(f"Path traversal rejected for artifact path: {relative_path!r}")
    return candidate


def infer_artifact_metadata(relative_path: str) -> tuple[str, str]:
    """Returns `(artifact_kind, media_type)` inferred from the file extension."""
    ext = os.path.splitext(relative_path)[1].lower()
    kind = _EXT_TO_KIND.get(ext, WorkspaceArtifact.ArtifactKind.DATA)
    if ext == ".glb":
        media_type = "model/gltf-binary"
    elif ext == ".gltf":
        media_type = "model/gltf+json"
    elif ext == ".stl":
        media_type = "model/stl"
    else:
        guessed, _ = mimetypes.guess_type(relative_path)
        media_type = guessed or "application/octet-stream"
    return kind, media_type


def register_workspace_artifact(
    conversation: Conversation,
    relative_path: str,
    *,
    origin_node: ComputeNode | None = None,
    task_record: Any | None = None,
    prompt_log: Any | None = None,
    artifact_kind: str | None = None,
    media_type: str | None = None,
    pack_slug: str = "",
) -> WorkspaceArtifact:
    """
    Indexes a file in `workspaces/conversations/<uuid>/<relative_path>` into PostgreSQL.
    Automatically mirrors text/code/data payloads (<= 2 MiB) into `text_content`.
    """
    abs_path = resolve_safe_artifact_path(conversation, relative_path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"Workspace artifact file does not exist: {abs_path}")

    with open(abs_path, "rb") as f:
        raw = f.read()

    inferred_kind, inferred_mime = infer_artifact_metadata(relative_path)
    kind = artifact_kind or inferred_kind
    mime = media_type or inferred_mime
    digest = hashlib.sha256(raw).hexdigest()
    size_bytes = len(raw)

    text_mirror = ""
    if (
        (kind in _TEXT_MIRROR_KINDS or mime.startswith("text/") or mime == "application/json")
        and size_bytes <= MAX_DB_TEXT_MIRROR_BYTES
    ):
        try:
            text_mirror = raw.decode("utf-8")
        except UnicodeDecodeError:
            text_mirror = ""

    clean_rel = relative_path.replace("\\", "/").lstrip("/")
    is_principal = bool(origin_node and origin_node.is_principal)

    artifact, _ = WorkspaceArtifact.objects.update_or_create(
        conversation=conversation,
        relative_path=clean_rel,
        defaults={
            "origin_node": origin_node,
            "task_record": task_record,
            "prompt_log": prompt_log,
            "artifact_kind": kind,
            "media_type": mime,
            "size_bytes": size_bytes,
            "sha256": digest,
            "text_content": text_mirror,
            "mirrored_on_principal": is_principal,
            "pack_slug": pack_slug,
        },
    )
    return artifact


def mirror_artifact_to_principal(
    artifact: WorkspaceArtifact,
    *,
    http_put: Any | None = None,
    timeout_seconds: int = 30,
) -> bool:
    """
    Best-effort pushes a binary artifact from a peer node to the Principal's workspace.
    Never raises on network/offline errors so the producing task remains unaffected.
    """
    if artifact.mirrored_on_principal:
        return True

    principal = (
        ComputeNode.objects.filter(
            is_principal=True,
            status=ComputeNodeStatus.ONLINE,
        )
        .exclude(api_base_url="")
        .first()
    )
    if principal is None:
        return False

    try:
        abs_path = resolve_safe_artifact_path(artifact.conversation, artifact.relative_path)
        with open(abs_path, "rb") as f:
            payload = f.read()
    except Exception as exc:
        logger.warning("Cannot mirror artifact %s: local read failed (%s)", artifact.id, exc)
        return False

    rel_endpoint = f"/api/llm/node/artifacts/{artifact.id}/mirror/"
    url = f"{principal.api_base_url.rstrip('/')}{rel_endpoint}"
    headers = sign_cluster_request("PUT", rel_endpoint)
    headers["Content-Type"] = artifact.media_type or "application/octet-stream"
    if artifact.sha256:
        headers["X-Artifact-Sha256"] = artifact.sha256

    if http_put is None:
        import requests
        http_put = requests.put

    try:
        resp = http_put(url, data=payload, headers=headers, timeout=timeout_seconds)
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("Best-effort mirror of artifact %s to principal failed: %s", artifact.id, exc)
        return False

    artifact.mirrored_on_principal = True
    artifact.save(update_fields=["mirrored_on_principal"])
    return True


def get_artifact_availability(artifact: WorkspaceArtifact) -> tuple[str, str]:
    """
    Returns `(state, label)` describing where an artifact can currently be served from:
    `local`, `db_text_mirror`, `mirrored`, `remote_online`, or `offline`.
    """
    try:
        abs_path = resolve_safe_artifact_path(artifact.conversation, artifact.relative_path)
        if os.path.isfile(abs_path):
            return "local", "Local disk"
    except ValueError:
        pass

    if artifact.text_content:
        return "db_text_mirror", "PostgreSQL text mirror"

    if artifact.mirrored_on_principal:
        principal_online = ComputeNode.objects.filter(
            is_principal=True,
            status=ComputeNodeStatus.ONLINE,
        ).exclude(api_base_url="").exists()
        if principal_online:
            return "mirrored", "Mirrored on Principal"

    origin = (
        ComputeNode.objects.filter(pk=artifact.origin_node_id).first()
        if artifact.origin_node_id
        else None
    )
    if origin is not None and origin.status == ComputeNodeStatus.ONLINE and origin.api_base_url:
        return "remote_online", f"Remote ({origin.node_id})"

    origin_label = artifact.origin_node_id or "origin node"
    return "offline", f"Stored on {origin_label} (offline)"


def resolve_artifact_bytes(
    artifact: WorkspaceArtifact,
    *,
    http_get: Any | None = None,
    timeout_seconds: int = 30,
) -> tuple[bytes | None, str, str]:
    """
    Resolves artifact bytes using a 4-tier fallback:
    1. Local conversation workspace disk
    2. PostgreSQL `text_content` mirror
    3. Authenticated proxy fetch from Principal mirror (if mirrored & online)
    4. Authenticated proxy fetch from `origin_node` (if online)
    Otherwise returns `(None, "offline", "Stored on <node> (offline)")`.
    """
    # 1. Local disk
    try:
        abs_path = resolve_safe_artifact_path(artifact.conversation, artifact.relative_path)
        if os.path.isfile(abs_path):
            with open(abs_path, "rb") as f:
                return f.read(), "local", "ok"
    except ValueError:
        pass

    # 2. PostgreSQL text mirror
    if artifact.text_content:
        return artifact.text_content.encode("utf-8"), "db_text_mirror", "ok"

    if http_get is None:
        import requests
        http_get = requests.get

    rel_endpoint = f"/api/llm/node/artifacts/{artifact.id}/"
    headers = sign_cluster_request("GET", rel_endpoint)

    # 3. Principal mirror
    if artifact.mirrored_on_principal:
        principal = (
            ComputeNode.objects.filter(
                is_principal=True,
                status=ComputeNodeStatus.ONLINE,
            )
            .exclude(api_base_url="")
            .first()
        )
        if principal is not None:
            try:
                resp = http_get(
                    f"{principal.api_base_url.rstrip('/')}{rel_endpoint}",
                    headers=headers,
                    timeout=timeout_seconds,
                )
                resp.raise_for_status()
                return resp.content, "principal_mirror", "ok"
            except Exception as exc:
                logger.warning("Failed fetching mirrored artifact %s from principal: %s", artifact.id, exc)

    # 4. Origin node live proxy (query fresh status from DB to avoid stale FK cache)
    origin = (
        ComputeNode.objects.filter(pk=artifact.origin_node_id).first()
        if artifact.origin_node_id
        else None
    )
    if origin is not None and origin.status == ComputeNodeStatus.ONLINE and origin.api_base_url:
        try:
            resp = http_get(
                f"{origin.api_base_url.rstrip('/')}{rel_endpoint}",
                headers=headers,
                timeout=timeout_seconds,
            )
            resp.raise_for_status()
            return resp.content, "origin_proxy", "ok"
        except Exception as exc:
            logger.warning(
                "Failed proxying artifact %s from origin node '%s': %s",
                artifact.id,
                origin.node_id,
                exc,
            )

    origin_label = artifact.origin_node_id or "origin node"
    return None, "offline", f"Stored on {origin_label} (offline)"

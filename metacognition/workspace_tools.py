"""
Zero-sandbox workspace document tools (READ_ONLY / STATE_MUTATION).

Allows blueprints in RESTRICTED (and higher) deployments to list, read, and write
non-executable structured documents and configuration files (YAML, JSON, Markdown,
plain text, CSV) directly inside the active Conversation's workspace directory—
without invoking ``python_sandbox`` or granting ``CODE_EXECUTION`` clearance.

Security boundaries enforced:
1. Strict path jailing inside ``Conversation.get_workspace_dir()`` (no ``..``, no
   absolute paths, no hidden dotfiles/directories, no symlink escapes).
2. Explicit extension allowlist (``.yaml``, ``.yml``, ``.json``, ``.md``, ``.txt``,
   ``.csv``). ``.rst`` is intentionally refused for disk writes with guidance to
   render it in chat for human copy/paste review.
3. Content-level structural validation (``json.loads``, ``yaml.safe_load`` + tag
   rejection, ``csv.reader``, line-1 shebang rejection, null-byte rejection).
4. Non-executable file permissions (``0o644``), size cap (512 KiB), and workspace
   file-count cap (50 files).
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
from pathlib import Path
import re

import yaml

logger = logging.getLogger(__name__)

ALLOWED_DOCUMENT_EXTENSIONS: frozenset[str] = frozenset({
    ".yaml",
    ".yml",
    ".json",
    ".md",
    ".txt",
    ".csv",
})
CHAT_ONLY_EXTENSIONS: frozenset[str] = frozenset({".rst"})
MAX_DOCUMENT_BYTES: int = 512 * 1024  # 512 KiB
MAX_WORKSPACE_FILES: int = 50
MAX_READ_CHARS: int = 24_000

# Matches YAML explicit/python tags such as !!python/object/apply or !<!tag>
_YAML_DISALLOWED_TAG_RE = re.compile(r"(?:^|[\s:\[,{])!![A-Za-z0-9_./:-]+|(?:^|[\s:\[,{])!<[^>]+>")


def _resolve_workspace_root(state: dict) -> Path:
    """Resolves and ensures the active Conversation's workspace directory exists."""
    conversation_id = state.get("conversation_id")
    if not conversation_id:
        raise ValueError("No active conversation_id in execution state.")

    from llm_api.models import Conversation

    conv = Conversation.objects.filter(id=conversation_id).first()
    if not conv:
        raise ValueError(f"Conversation '{conversation_id}' not found.")

    root = Path(conv.get_workspace_dir()).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _validate_relative_path(root: Path, raw_filename: str, *, require_allowed_ext: bool = True) -> tuple[Path, str]:
    """
    Validates a workspace-relative path against traversal, dotfiles, symlinks,
    and the non-executable extension allowlist.
    Returns ``(resolved_target_path, lowercase_extension)``.
    """
    filename = str(raw_filename or "").strip()
    if not filename:
        raise ValueError("Missing required parameter 'filename'.")
    if "\x00" in filename:
        raise ValueError("Filename must not contain null bytes.")
    if filename.startswith(("/", "\\")) or ":" in filename.split("/")[0]:
        raise ValueError("Filename must be a relative path inside the conversation workspace.")

    rel_path = Path(filename)
    parts = rel_path.parts
    if not parts:
        raise ValueError("Filename is empty.")
    for part in parts:
        if part in (".", ".."):
            raise ValueError(f"Path traversal segment '{part}' is not permitted.")
        if part.startswith("."):
            raise ValueError(f"Hidden files or directories ('{part}') are not permitted.")

    # Reject symlinks anywhere along the target path inside the workspace
    probe = root
    for part in parts:
        probe = probe / part
        if probe.is_symlink():
            raise ValueError(f"Symlink path '{part}' is not permitted in workspace.")

    target = (root / rel_path).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Resolved path escapes the conversation workspace.")

    ext = target.suffix.lower()
    if require_allowed_ext:
        if ext in CHAT_ONLY_EXTENSIONS:
            raise ValueError(
                f"Writing '{ext}' files to disk is disabled by policy because reStructuredText "
                "directives can execute code or include files when processed by Sphinx/docutils. "
                "Render the reStructuredText inside a fenced ```rst code block in your chat reply "
                "so the user can review and copy/paste it safely."
            )
        if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
            allowed_str = ", ".join(sorted(ALLOWED_DOCUMENT_EXTENSIONS))
            raise ValueError(
                f"Extension '{ext or '(none)'}' is not permitted. "
                f"Allowed non-executable document extensions: {allowed_str}."
            )

    return target, ext


def validate_document_content(ext: str, content: str) -> None:
    """
    Performs defense-in-depth content validation so non-executable extensions
    cannot smuggle executable scripts or unsafe YAML object tags.
    Raises ``ValueError`` with an actionable message on failure.
    """
    if not isinstance(content, str):
        raise ValueError("Document 'content' must be a UTF-8 text string.")
    if "\x00" in content:
        raise ValueError("Binary/null-byte content is not permitted in workspace documents.")

    encoded = content.encode("utf-8")
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise ValueError(
            f"Document exceeds maximum allowed size ({len(encoded)} bytes > {MAX_DOCUMENT_BYTES} bytes)."
        )

    stripped_bom = content.lstrip("\ufeff")
    if stripped_bom.startswith("#!"):
        raise ValueError(
            "Executable shebang ('#!') on line 1 is not permitted in non-executable workspace documents."
        )

    if ext == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON syntax at line {exc.lineno}, column {exc.colno}: {exc.msg}") from exc
    elif ext in (".yaml", ".yml"):
        if _YAML_DISALLOWED_TAG_RE.search(content):
            raise ValueError("Disallowed YAML type tag (e.g. '!!python/...') detected; only plain YAML data is permitted.")
        try:
            yaml.safe_load(content)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML syntax: {exc}") from exc
    elif ext == ".csv":
        if not content.strip():
            raise ValueError("CSV content cannot be empty.")
        try:
            rows = list(csv.reader(io.StringIO(content)))
        except csv.Error as exc:
            raise ValueError(f"Invalid CSV syntax: {exc}") from exc
        if not rows:
            raise ValueError("CSV content must contain at least one row.")


def list_workspace_files(state: dict, params: dict) -> str:
    """Lists non-hidden files currently stored in the active Conversation workspace."""
    try:
        root = _resolve_workspace_root(state)
    except ValueError as exc:
        return f"Error: {exc}"

    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            full = Path(dirpath) / fname
            if full.is_symlink():
                continue
            rel = full.relative_to(root).as_posix()
            size = full.stat().st_size
            entries.append(f"- {rel} ({size} bytes)")

    if not entries:
        return "Workspace is currently empty (no files)."
    return "Workspace files:\n" + "\n".join(entries)


def read_workspace_file(state: dict, params: dict) -> str:
    """Reads a UTF-8 text document from the active Conversation workspace."""
    try:
        root = _resolve_workspace_root(state)
        target, _ = _validate_relative_path(root, params.get("filename", ""), require_allowed_ext=True)
    except ValueError as exc:
        return f"Error: {exc}"

    if not target.exists() or not target.is_file():
        return f"Error: Workspace file '{params.get('filename')}' not found."

    if target.stat().st_size > MAX_DOCUMENT_BYTES:
        return f"Error: File exceeds readable size limit ({MAX_DOCUMENT_BYTES} bytes)."

    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return "Error: File is not valid UTF-8 text."

    if len(text) > MAX_READ_CHARS:
        return text[:MAX_READ_CHARS] + f"\n\n... [truncated after {MAX_READ_CHARS} chars]"
    return text


def write_workspace_file(state: dict, params: dict) -> str:
    """
    Validates and writes a non-executable document (YAML, JSON, Markdown, text, CSV)
    into the active Conversation workspace with mode 0o644.
    """
    filename = params.get("filename", "")
    content = params.get("content", "")

    try:
        root = _resolve_workspace_root(state)
        target, ext = _validate_relative_path(root, filename, require_allowed_ext=True)
        validate_document_content(ext, content)
    except ValueError as exc:
        return f"Error: {exc}"

    # Enforce workspace file-count cap on new files
    if not target.exists():
        existing_count = sum(
            1
            for dp, dns, fns in os.walk(root)
            for fn in fns
            if not fn.startswith(".") and not any(p.startswith(".") for p in Path(dp).relative_to(root).parts)
        )
        if existing_count >= MAX_WORKSPACE_FILES:
            return f"Error: Workspace file limit reached ({MAX_WORKSPACE_FILES} files)."

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    os.chmod(target, 0o644)

    rel_display = target.relative_to(root).as_posix()
    size_bytes = target.stat().st_size
    logger.info("Wrote validated workspace document '%s' (%d bytes, mode 0644)", rel_display, size_bytes)
    return (
        f"Successfully saved validated {ext} document to workspace as '{rel_display}' "
        f"({size_bytes} bytes). It is now available in the Workspace Files panel for download."
    )

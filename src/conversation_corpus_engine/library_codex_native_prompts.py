"""Locate registry prompts in explicitly selected Codex rollout files, without importing them."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from subprocess import SubprocessError
from typing import Any, BinaryIO

from .library_native import read_native_source_bytes, validate_codex_headers

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
SESSION_REF = re.compile(
    rf"(?:codex-|rollout-\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}}-)?"
    rf"({_UUID})(?:\.jsonl(?:\.zst)?)?",
    re.IGNORECASE,
)
MAX_COMPRESSED_SOURCE_BYTES = 128 * 1024 * 1024
MAX_LINE_BYTES = 16 * 1024 * 1024
PromptKey = tuple[datetime, str]


def native_timestamp(value: Any) -> datetime | None:
    """Use timezone-aware ISO timestamps at their recorded subsecond precision."""
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _rollout_paths(roots: Sequence[Path], sessions: set[str]) -> dict[str, set[Path]]:
    paths: dict[str, set[Path]] = defaultdict(set)

    def fail(error: OSError) -> None:
        raise error

    for root in sorted({path.resolve(strict=True) for path in roots}):
        if not root.is_dir():
            raise ValueError(f"Codex native root is not a directory: {root}")
        for directory, _, names in os.walk(root, onerror=fail):
            for name in names:
                if not name.endswith((".jsonl", ".jsonl.zst")):
                    continue
                ref = SESSION_REF.fullmatch(name)
                if ref is None or (session := ref[1].lower()) not in sessions:
                    continue
                path = Path(directory) / name
                if not path.is_symlink() and path.is_file():
                    paths[session].add(path)
    return paths


def _user_content(payload: dict[str, Any]) -> str:
    if payload.get("type") != "message" or payload.get("role") != "user":
        return ""
    content = payload.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "input_text"
            and isinstance(block.get("text"), str)
        ).strip()
    return ""


def _bounded_lines(stream: BinaryIO, remaining: int) -> Iterator[bytes]:
    while remaining:
        line = stream.readline(min(remaining, MAX_LINE_BYTES + 1))
        if not line:
            raise ValueError("source_truncated_during_read")
        if len(line) > MAX_LINE_BYTES:
            raise ValueError("source_line_too_large")
        remaining -= len(line)
        yield line


@contextmanager
def _source_lines(path: Path) -> Iterator[Iterator[bytes]]:
    if path.suffix == ".zst":
        raw, _ = read_native_source_bytes(path, MAX_COMPRESSED_SOURCE_BYTES)
        with io.BytesIO(raw) as stream:
            yield _bounded_lines(stream, len(raw))
        return
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        yield _bounded_lines(stream, before.st_size)
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise ValueError("source_changed_during_read")


def _rollout_matches(
    path: Path, session: str, wanted: set[PromptKey]
) -> Iterator[tuple[PromptKey, dict[str, Any]]]:
    with _source_lines(path) as lines:
        yield from _match_lines(lines, path, session, wanted)


def _match_lines(
    lines: Iterator[bytes], path: Path, session: str, wanted: set[PromptKey]
) -> Iterator[tuple[PromptKey, dict[str, Any]]]:
    timestamps = {timestamp for timestamp, _ in wanted}
    headers: list[dict[str, Any]] = []
    primary_id: str | None = None
    for number, line in enumerate(lines, 1):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or not isinstance(payload := event.get("payload"), dict):
            continue
        if event.get("type") == "session_meta":
            identity = payload.get("id") or payload.get("session_id")
            if not identity:
                continue
            if primary_id is None:
                if not isinstance(identity, str) or identity.lower() != session:
                    raise ValueError("source_identity_mismatch")
                primary_id = identity
            headers.append(payload)
        elif primary_id is not None and event.get("type") == "response_item":
            timestamp = native_timestamp(event.get("timestamp"))
            if timestamp is None or timestamp not in timestamps:
                continue
            text = _user_content(payload)
            if text:
                key = timestamp, hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()
                if key in wanted:
                    line_bytes = line[:-2] if line.endswith(b"\r\n") else line.removesuffix(b"\n")
                    yield (
                        key,
                        {
                            "path": str(path),
                            "line": number,
                            "line_sha256": hashlib.sha256(line_bytes).hexdigest(),
                        },
                    )
    if primary_id is None:
        raise ValueError("source_identity_missing")
    validate_codex_headers(headers, primary_id)


def locate_native_prompts(
    roots: Sequence[Path], targets: dict[str, set[PromptKey]]
) -> dict[str, dict[PromptKey, dict[str, Any]]]:
    if not targets:
        return {}
    paths = _rollout_paths(roots, set(targets))
    results: dict[str, dict[PromptKey, dict[str, Any]]] = {}
    for session, wanted in targets.items():
        matches: dict[PromptKey, dict[str, Any]] = {}
        incomplete = False
        for path in sorted(paths.get(session, ())):
            try:
                for key, locator in _rollout_matches(path, session, wanted):
                    matches[key] = (
                        {"native_status": "ambiguous"}
                        if key in matches
                        else {"native_status": "located", "native_read": locator}
                    )
            except (OSError, ValueError, EOFError, SubprocessError):
                incomplete = True
        fallback = "no_exact_turn" if paths.get(session) else "source_missing"
        results[session] = {
            key: {"native_status": "source_unverified"}
            if incomplete
            else matches.get(key, {"native_status": fallback})
            for key in wanted
        }
    return results

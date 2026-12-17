"""Read passages from an existing private Jules task export in place."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import ijson

from .archive_model import Conversation, Message, to_iso
from .library_paths import _absolute, _no_symlinks

MAX_CONTENTS = 100
MAX_TEXT = 16_000
_PARSER_BUFFER_BYTES = 4 * 1024**2
_SESSION_ID = re.compile(r"[0-9]+")
_TEXT_FIELDS = (
    ("userActivity", "feedbackGiven", "feedback", "user"),
    ("agentActivity", "agentMessaged", "text", "assistant"),
    ("agentActivity", "taskFailed", "userVisibleFailureMessage", "system"),
)
_TASK_FIELDS = dict.fromkeys(
    (
        "id",
        "title",
        "suggestedTitle",
        "description",
        "createdAt",
        "updatedAt",
        "taskOrigin",
        "githubIssueId",
    )
)
_ACTIVITY_FIELDS: dict[str, Any] = dict.fromkeys(("id", "createdAt"))
for _section, _event, _field, _role in _TEXT_FIELDS:
    _ACTIVITY_FIELDS.setdefault(_section, {})[_event] = {_field: None, "origin": None}


def _skip(events: Iterator[tuple[str, Any]], first_event: str) -> None:
    depth = int(first_event in {"start_map", "start_array"})
    while depth:
        event, _ = next(events)
        depth += int(event in {"start_map", "start_array"})
        depth -= int(event in {"end_map", "end_array"})


def _project(
    events: Iterator[tuple[str, Any]], fields: dict[str, Any], first_event: str
) -> dict[str, Any]:
    if first_event != "start_map":
        raise ValueError("expected a Jules export object")
    result = {}
    for event, key in events:
        if event == "end_map":
            return result
        value_event, value = next(events)
        if key not in fields:
            _skip(events, value_event)
        elif key in result:
            raise ValueError(f"duplicate Jules export field: {key}")
        elif fields[key] is not None:
            result[key] = _project(events, fields[key], value_event)
        elif value_event in {"start_map", "start_array"}:
            raise ValueError(f"expected a scalar Jules export field: {key}")
        else:
            # Keep the direct reader's JSON-serializable numeric values.
            result[key] = float(value) if isinstance(value, Decimal) else value
    raise ValueError("incomplete Jules export object")


def _load(path: Path, fields: dict[str, Any], *, array: bool = False) -> Iterator[dict[str, Any]]:
    """Decode only selected fields. The saved JSON can embed very large patch strings."""
    _no_symlinks(path)
    try:
        if not path.is_file():
            raise ValueError(f"missing Jules export file: {path.name}")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError(f"not a regular Jules export file: {path.name}")
            # Long escaped patch strings can span hundreds of megabytes. Larger reads
            # keep the backend from repeatedly processing the same partial token.
            events = iter(ijson.basic_parse(stream, buf_size=_PARSER_BUFFER_BYTES))
            first_event, _ = next(events)
            if array:
                if first_event != "start_array":
                    raise ValueError(f"expected an array in Jules export file: {path.name}")
                for event, _ in events:
                    if event == "end_array":
                        break
                    yield _project(events, fields, event)
            else:
                yield _project(events, fields, first_event)
            if next(events, None) is not None:
                raise ValueError(f"unexpected trailing Jules export content: {path.name}")
    except (UnicodeError, ijson.JSONError, StopIteration) as error:
        raise ValueError(f"invalid JSON in Jules export file: {path.name}") from error


def _passages(task: dict[str, Any], activities: list[Any]) -> Iterator[dict[str, Any]]:
    prompt = task.get("description")
    if isinstance(prompt, str) and prompt.strip():
        yield {
            "passage": "prompt",
            "role": "user",
            "kind": "description",
            "timestamp": task.get("createdAt"),
            "source": "session.json#/description",
            "text": prompt,
        }
    seen: set[str] = set()
    for index, activity in enumerate(activities):
        if not isinstance(activity, dict):
            raise ValueError(f"invalid Jules activity at index {index}")
        uid = activity.get("id")
        if not isinstance(uid, str) or not uid or uid in seen:
            raise ValueError(f"missing or duplicate Jules activity ID at index {index}")
        seen.add(uid)
        for section, event, field, role in _TEXT_FIELDS:
            payload = activity.get(section, {})
            if not isinstance(payload, dict):
                raise ValueError(f"invalid Jules {section} at activity index {index}")
            details = payload.get(event, {})
            if not isinstance(details, dict):
                raise ValueError(f"invalid Jules {event} at activity index {index}")
            content = details.get(field)
            if content is not None and not isinstance(content, str):
                raise ValueError(f"invalid Jules {field} at activity index {index}")
            if not isinstance(content, str) or not content.strip():
                continue
            yield {
                "passage": f"{event}:{uid}",
                "activity_id": uid,
                "role": role,
                "kind": event,
                "timestamp": activity.get("createdAt"),
                "origin": details.get("origin"),
                "source": f"activities.json#/{index}/{section}/{event}/{field}",
                "text": content,
            }


def _signature(path: Path) -> tuple[int, int, int, int, int]:
    _no_symlinks(path)
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_session(root: Path, session: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    folder = root / "sessions" / session
    marker = folder / "summary.md"
    _no_symlinks(marker)
    if not marker.is_file():
        raise ValueError("Jules session is missing or its export is incomplete")
    task_file, activity_file = folder / "session.json", folder / "activities.json"
    members = (marker, task_file, activity_file)
    try:
        before = [_signature(path) for path in members]
    except FileNotFoundError as error:
        raise ValueError(f"missing Jules export file: {Path(error.filename).name}") from error
    (task,) = _load(task_file, _TASK_FIELDS)
    if task.get("id") != session:
        raise ValueError("Jules session identity does not match its export directory")
    activities = list(_load(activity_file, _ACTIVITY_FIELDS, array=True))
    if [_signature(path) for path in members] != before:
        raise ValueError("Jules export changed during read")
    return task, activities


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _library_message(row: dict[str, Any], *, issue_task: bool) -> Message:
    role = row["role"]
    channel = {"user": "typed", "assistant": "reply", "system": "system"}[role]
    # The description of an issue-sourced task can be imported from the issue.
    imported = row["passage"] == "prompt" and issue_task
    return Message(
        id=row["passage"],
        role=role,
        channel="system" if imported else channel,
        text=row["text"],
        ts=to_iso(row["timestamp"]),
        typed_chars=0 if imported else None,
        meta={
            "source": row["source"],
            "activity_kind": row["kind"],
            "activity_id": row.get("activity_id"),
            "origin": _string(row.get("origin")),
        },
    )


def _listed_ids(path: Path) -> set[str]:
    try:
        before = _signature(path)
    except FileNotFoundError:
        return set()
    listed: set[str] = set()
    for row in _load(path, {"id": None}, array=True):
        session = row.get("id")
        if not isinstance(session, str) or not _SESSION_ID.fullmatch(session):
            raise ValueError("invalid Jules session ID in export listing")
        if session in listed:
            raise ValueError("duplicate Jules session ID in export listing")
        listed.add(session)
    if _signature(path) != before:
        raise ValueError("Jules export listing changed during read")
    return listed


def iter_jules_export(
    root: Path,
    *,
    findings: list[dict[str, Any]],
    check_bound: Callable[[], None],
) -> Iterator[Conversation]:
    """Read completed task folders from one explicit export root."""
    sessions = root / "sessions"
    try:
        _no_symlinks(sessions)
        candidates = sorted(
            entry for entry in sessions.iterdir() if _SESSION_ID.fullmatch(entry.name)
        )
    except FileNotFoundError:
        findings.append({"code": "jules_sessions_missing", "path": str(sessions)})
        return
    except TimeoutError:
        raise
    except (OSError, ValueError):
        findings.append({"code": "jules_sessions_unavailable", "path": str(sessions)})
        return
    if not candidates:
        findings.append({"code": "jules_export_empty", "path": str(sessions)})
    listing = root / "sessions.json"
    try:
        listed = _listed_ids(listing)
    except TimeoutError:
        raise
    except (ValueError, OSError):
        findings.append({"code": "jules_listing_unavailable", "path": str(listing)})
    else:
        for missing in sorted(listed.difference(folder.name for folder in candidates)):
            findings.append({"code": "jules_session_missing", "path": str(sessions / missing)})
    for folder in candidates:
        check_bound()
        try:
            task, activities = _read_session(root, folder.name)
            created = to_iso(task.get("createdAt"))
            updated = to_iso(task.get("updatedAt"))
            messages = [
                _library_message(row, issue_task=bool(task.get("githubIssueId")))
                for row in _passages(task, activities)
            ]
        except TimeoutError:
            raise
        except (ValueError, OSError, OverflowError):
            findings.append({"code": "jules_session_unavailable", "path": str(folder)})
            continue
        extra: dict[str, Any] = {"wing": "ai", "lane": "coding", "body_status": "full"}
        if not messages:
            extra["body_status"] = "metadata_only"
            extra["findings"] = ["jules_session_has_no_text"]
            findings.append({"code": "jules_session_has_no_text", "path": str(folder)})
        yield Conversation(
            provider="jules",
            source_id=folder.name,
            title=_string(task.get("title")) or _string(task.get("suggestedTitle")) or "Jules task",
            created=created,
            updated=updated,
            kind="session",
            messages=messages,
            provenance={
                "source_file": str(folder / "session.json"),
                "reader": "jules-export@1",
                "task_origin": _string(task.get("taskOrigin")),
            },
            extra=extra,
        )


def read_jules(
    root: Path,
    session: str,
    *,
    passage: str | None = None,
    offset: int = 0,
    limit: int | None = None,
    digest: str | None = None,
) -> dict[str, Any]:
    if not _SESSION_ID.fullmatch(session):
        raise ValueError("Jules session ID must contain only ASCII digits")
    max_limit, default_limit = (MAX_CONTENTS, 50) if passage is None else (MAX_TEXT, 4_000)
    limit = default_limit if limit is None else limit
    if offset < 0 or not 1 <= limit <= max_limit:
        raise ValueError(f"Jules read needs a nonnegative offset and a limit from 1 to {max_limit}")
    if digest is not None and passage is None:
        raise ValueError("a Jules content digest requires --passage")
    task, activities = _read_session(_absolute(root.expanduser()), session)
    base = {"provider": "jules", "session_id": session, "offset": offset}
    end = offset + limit
    entries = list(_passages(task, activities))
    if passage is None:
        return {
            **base,
            "title": task.get("title") or task.get("suggestedTitle"),
            "activity_count": len(activities),
            "passage_count": len(entries),
            "next_offset": end if end < len(entries) else None,
            "passages": [
                {key: value for key, value in row.items() if key != "text"}
                for row in entries[offset:end]
            ],
        }
    for row in entries:
        if row["passage"] == passage:
            text = row["text"]
            content_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if digest is not None and digest != content_digest:
                raise ValueError("Jules passage content changed since the prior read")
            return {
                **base,
                **row,
                "text": text[offset:end],
                "next_offset": end if end < len(text) else None,
                "content_digest": content_digest,
            }
    raise ValueError("passage not found in the specified Jules session")

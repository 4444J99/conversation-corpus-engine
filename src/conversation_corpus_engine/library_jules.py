"""Read passages from an existing private Jules task export in place."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .library_paths import _absolute, _no_symlinks

MAX_CONTENTS = 100
MAX_TEXT = 16_000
_SESSION_ID = re.compile(r"[0-9]+")
_TEXT_FIELDS = (
    ("userActivity", "feedbackGiven", "feedback", "user"),
    ("agentActivity", "agentMessaged", "text", "assistant"),
    ("agentActivity", "taskFailed", "userVisibleFailureMessage", "system"),
)


def _load(path: Path) -> Any:
    _no_symlinks(path)
    try:
        if not path.is_file():
            raise ValueError(f"missing Jules export file: {path.name}")
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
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
    folder = _absolute(root.expanduser()) / "sessions" / session
    marker = folder / "summary.md"
    _no_symlinks(marker)
    if not marker.is_file():
        raise ValueError("Jules session is missing or its export is incomplete")
    task = _load(folder / "session.json")
    if not isinstance(task, dict) or task.get("id") != session:
        raise ValueError("Jules session identity does not match its export directory")
    activities = _load(folder / "activities.json")
    if not isinstance(activities, list):
        raise ValueError("expected a Jules activities array")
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

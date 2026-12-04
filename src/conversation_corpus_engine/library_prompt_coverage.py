"""Compare a prompt registry snapshot with the current Codex messages, read-only."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict, deque
from datetime import date
from pathlib import Path
from typing import Any

from .archive_model import stable_uid, to_iso
from .library_read_metadata import message_metadata
from .library_store import Library

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_SESSION = re.compile(
    rf"(?:codex-|rollout-\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}}-)?"
    rf"({_UUID})(?:\.jsonl(?:\.zst)?)?",
    re.IGNORECASE,
)


def _indexed_prompts(payload: dict[str, Any]) -> dict[tuple[str, str], deque[dict[str, Any]]]:
    matches: dict[tuple[str, str], deque[dict[str, Any]]] = defaultdict(deque)
    for sequence, messages in (
        ("main", payload["messages"]),
        ("alternate", payload["extra"].get("alternate_messages", [])),
    ):
        for index, msg in enumerate(messages):
            if msg.get("role") != "user" or msg.get("channel") != "typed":
                continue
            text = msg["text"]
            boundary = message_metadata(msg, max_attachments=0)["typed_chars"]
            if not boundary:
                continue
            typed = text[:boundary].strip().encode("utf-8")
            digest = hashlib.sha1(typed, usedforsecurity=False).hexdigest()
            matches[to_iso(msg.get("ts")), digest].append({"sequence": sequence, "message": index})
    return matches


def reconcile_codex_prompts(library: Library, snapshot: Path, since: date) -> dict[str, Any]:
    """Consume each matching turn at most once, keeping only one library record in memory."""
    raw = snapshot.read_bytes()
    fingerprint = hashlib.sha256(raw).hexdigest()
    data = json.loads(raw)
    del raw
    if not isinstance(data, dict) or not isinstance(data.get("occurrences"), list):
        raise ValueError("prompt snapshot must contain an occurrences list")
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    rows: list[dict[str, Any]] = []
    skipped_older = 0
    for ordinal, item in enumerate(data["occurrences"]):
        if not isinstance(item, dict) or not isinstance(item.get("provider"), str):
            raise ValueError(f"missing provider at occurrence {ordinal}")
        if item["provider"] != "codex":
            continue
        timestamp = to_iso(item.get("timestamp"))
        if timestamp and timestamp[:10] < since.isoformat():
            skipped_older += 1
            continue
        row: dict[str, Any] = {"occurrence": ordinal, "timestamp": timestamp}
        registry_id = item.get("id")
        if isinstance(registry_id, str) and re.fullmatch(r"codex:[0-9a-f]{16}", registry_id):
            row["id"] = registry_id
        rows.append(row)
        ref = _SESSION.fullmatch(str(item.get("session_ref", "")))
        digest = item.get("content_sha1")
        if (
            not timestamp
            or not ref
            or not isinstance(digest, str)
            or not re.fullmatch("[0-9a-fA-F]{40}", digest)
        ):
            row["status"] = "unresolved_input"
            continue
        uid = stable_uid("codex", ref[1].lower())
        row["uid"] = uid
        row["session_ref"] = ref[0]
        grouped[uid].append(row)

    for uid, group in grouped.items():
        try:
            payload = library.record(uid)
        except KeyError:
            for row in group:
                row["status"] = "session_missing"
            continue
        version = library.history(uid)[-1]["version"]
        matches = _indexed_prompts(payload)
        for row in group:
            digest = data["occurrences"][row["occurrence"]]["content_sha1"].lower()
            candidates = matches.get((row["timestamp"], digest))
            if candidates:
                row.update(
                    status="matched", read={"uid": uid, "version": version, **candidates.popleft()}
                )
            else:
                row["status"] = "no_exact_turn"

    return {
        "schema": "cce.codex-prompt-coverage.v1",
        "generation": library.path.parent.name,
        "snapshot_sha256": fingerprint,
        "since_utc": since.isoformat(),
        "older_occurrences": skipped_older,
        "counts": dict(Counter(row["status"] for row in rows)),
        "occurrences": rows,
    }

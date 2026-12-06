"""Compare a prompt registry snapshot with the current Codex messages, read-only."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict, deque
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

from .archive_model import stable_uid, to_iso
from .library_codex_native_prompts import (
    SESSION_REF,
    PromptKey,
    locate_native_prompts,
    native_timestamp,
)
from .library_read_metadata import message_metadata
from .library_store import Library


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


def reconcile_codex_prompts(
    library: Library, snapshot: Path, since: date, *, native_roots: Sequence[Path] = ()
) -> dict[str, Any]:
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
        ref = SESSION_REF.fullmatch(str(item.get("session_ref", "")))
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

    report = {
        "schema": "cce.codex-prompt-coverage.v1",
        "generation": library.path.parent.name,
        "snapshot_sha256": fingerprint,
        "since_utc": since.isoformat(),
        "older_occurrences": skipped_older,
        "counts": dict(Counter(row["status"] for row in rows)),
        "occurrences": rows,
    }
    if native_roots:
        report["native_counts"] = _locate_missing_prompts(
            grouped, data["occurrences"], native_roots
        )
    return report


def _locate_missing_prompts(
    grouped: dict[str, list[dict[str, Any]]],
    occurrences: list[dict[str, Any]],
    roots: Sequence[Path],
) -> dict[str, int]:
    targets: dict[str, set[PromptKey]] = defaultdict(set)
    pending: dict[tuple[str, PromptKey], list[dict[str, Any]]] = defaultdict(list)
    count: Counter[str] = Counter()
    for uid, group in grouped.items():
        session = uid.removeprefix("codex-")
        for row in group:
            item = occurrences[row["occurrence"]]
            timestamp = native_timestamp(item["timestamp"])
            if timestamp is None:
                if row["status"] != "matched":
                    row["native_status"] = "invalid_timestamp"
                    count["invalid_timestamp"] += 1
                continue
            key = timestamp, item["content_sha1"].lower()
            pending[session, key].append(row)
            if row["status"] != "matched":
                targets[session].add(key)

    located = locate_native_prompts(roots, targets)
    for (session, key), group in pending.items():
        result = located.get(session, {}).get(key)
        if result is None:
            continue
        if len(group) > 1 and result["native_status"] == "located":
            result = {"native_status": "ambiguous"}
        for row in group:
            if row["status"] != "matched":
                row.update(result)
                count[result["native_status"]] += 1
    return dict(count)

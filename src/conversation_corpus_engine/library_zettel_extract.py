"""Deterministic extraction of atomic quote-backed Zettels from the unified Library.

Reads only the published Library, selects clean atomic prose spans across wings and providers,
emits a `cce.reviewed-zettels.v1` envelope with `text_origin: "quoted"`, and delegates note
rendering and derived authorship checks to `library_zettel_notes`.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .attributed_knowledge import ZETTEL_SCHEMA
from .attribution import ATTRIBUTION_SCHEMA, text_digest
from .corpus_store import require_git_private
from .library_paths import _absolute, _no_symlinks
from .library_store import Library
from .library_zettel_files import FILENAME_BYTES, authorize_destination, folded
from .library_zettel_notes import (
    _BASE64,
    _CONTROL,
    _QUOTE_FORBIDDEN,
    _UNSAFE_TITLE,
    FOLDER_ERROR,
    QUOTE_LIMIT,
    export_zettel_notes,
    note_id,
    quote_block,
)
from .origin_hints import OriginHints

EXTRACT_REVIEWER = "machine:zettel-extractor@1"
ZETTEL_BATCHES_SCHEMA = "cce.zettel-batches-receipt.v1"
BATCHES_RECEIPT_NAME = "cce-zettel-batches-receipt.json"
DEFAULT_BATCH_SIZE = 200
MIN_QUOTE_CHARS = 50
DEFAULT_MAX_QUOTE_CHARS = 240
MIN_TITLE_CHARS = 12
MAX_TITLE_CHARS = 72
DEFAULT_LIMIT = 200
MAX_PER_RECORD = 20

_TITLE_SEGMENT = re.compile(r'[^/\\:*?"<>|#^\[\]\x00-\x1f\x7f-\x9f\u2028\u2029]+')
_DATE_PREFIX = re.compile(r"(\d{4}-\d{2}-\d{2})")
_WRAPPER_LINE = re.compile(
    r"^\s*<(?:system-reminder|task-notification|USER_REQUEST|CONTEXT_SUMMARY|heartbeat|"
    r"command-name|command-message|command-args|local-command|tool_use|tool_result|"
    r"function_calls|function_results|thinking|attachment|antml_)",
    re.IGNORECASE,
)
_BOILERPLATE_PREFIX = (
    "This session is being continued",
    "=== TASK ===",
    "[Subagent",
    "──── From:",
    "[REDACTED-CREDENTIAL]",
)
_SKIP_LINE_PREFIX = (
    "#",
    ">",
    "|",
    "{",
    "[",
    "$ ",
    "diff --git ",
    "@@ ",
    "--- ",
    "+++ ",
    "Traceback ",
    "From:",
    "To:",
    "Subject:",
    "Date:",
    "http://",
    "https://",
)
_HEX_RUN = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])")
_TOKEN_PREFIX = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|"
    r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{20,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}|"
    r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY)",
)


def _iso_day(value: Any, fallback: str = "2000-01-01") -> str:
    if isinstance(value, str):
        match = _DATE_PREFIX.match(value.strip())
        if match:
            candidate = match.group(1)
            try:
                return date.fromisoformat(candidate).isoformat()
            except ValueError:
                pass
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
    return fallback


def _has_excluded(text: str, excluded: tuple[str, ...]) -> bool:
    if not excluded:
        return False
    lowered = text.casefold()
    return any(term in lowered for term in excluded)


def _looks_secret_or_noise(span: str) -> bool:
    if _QUOTE_FORBIDDEN.search(span) or _CONTROL.search(span) or _BASE64.search(span):
        return True
    if _HEX_RUN.search(span) or _TOKEN_PREFIX.search(span):
        return True
    if "[REDACTED-CREDENTIAL]" in span or "`" in span:
        return True
    try:
        span.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _title_from_flat(flat_quote: str, seen_titles: set[str]) -> str | None:
    """Choose a file-safe unique substring of ``flat_quote`` for note title and filename."""
    for match in _TITLE_SEGMENT.finditer(flat_quote):
        segment = match.group(0).strip(" .")
        if len(segment) < MIN_TITLE_CHARS:
            continue
        for cap in (MAX_TITLE_CHARS, min(len(segment), 96)):
            if len(segment) <= cap:
                candidate = segment
            else:
                slice_text = segment[:cap]
                cut = slice_text.rfind(" ")
                candidate = (slice_text[:cut] if cut >= MIN_TITLE_CHARS else slice_text).strip(" .")
            if (
                len(candidate) < MIN_TITLE_CHARS
                or _UNSAFE_TITLE.search(candidate)
                or _CONTROL.search(candidate)
                or candidate[0] == "."
                or candidate[-1] == "."
                or candidate.casefold().startswith(("hub-", "00-home"))
                or len(f"{candidate}.md".encode()) > FILENAME_BYTES
                or candidate not in flat_quote
            ):
                continue
            key = folded(candidate)
            if key not in seen_titles:
                return candidate
    return None


def _candidate_spans(
    text: str,
    *,
    max_quote_chars: int,
    excluded: tuple[str, ...],
) -> list[tuple[int, int, str]]:
    """Extract clean non-newline atomic spans with exact codepoint offsets in ``text``."""
    results: list[tuple[int, int, str]] = []
    in_fence = False
    in_wrapper = False
    offset = 0
    for raw_line in text.splitlines(keepends=True):
        line_len = len(raw_line)
        line = raw_line.rstrip("\r\n")
        trimmed = line.lstrip()
        if trimmed.startswith(("```", "~~~")):
            in_fence = not in_fence
            offset += line_len
            continue
        if in_fence:
            offset += line_len
            continue
        if _WRAPPER_LINE.match(line):
            if "/>" not in line and "</" not in line:
                in_wrapper = True
            offset += line_len
            continue
        if in_wrapper:
            if line.lstrip().startswith("</"):
                in_wrapper = False
            offset += line_len
            continue
        if (
            not trimmed
            or trimmed.startswith(_SKIP_LINE_PREFIX)
            or any(trimmed.startswith(prefix) for prefix in _BOILERPLATE_PREFIX)
            or trimmed.startswith("<")
            or trimmed.count('"') % 2 == 1
        ):
            offset += line_len
            continue
        lead = len(line) - len(line.lstrip())
        trail = len(line.rstrip())
        if trail <= lead:
            offset += line_len
            continue
        span = line[lead:trail]
        start = offset + lead
        end = offset + trail
        if not (MIN_QUOTE_CHARS <= len(span) <= max_quote_chars):
            offset += line_len
            continue
        words = [w for w in span.split() if any(ch.isalpha() for ch in w)]
        alpha_space = sum(1 for ch in span if ch.isalpha() or ch.isspace())
        if len(words) < 7 or alpha_space < len(span) * 0.6:
            offset += line_len
            continue
        if _has_excluded(span, excluded) or _looks_secret_or_noise(span):
            offset += line_len
            continue
        if len(quote_block(span)) > QUOTE_LIMIT - 20:
            offset += line_len
            continue
        results.append((start, end, span))
        offset += line_len
    return results


def _attribution_object(text: str, evidence: str) -> dict[str, Any]:
    return {
        "schema": ATTRIBUTION_SCHEMA,
        "text_digest": text_digest(text),
        "spans": [
            {
                "start": 0,
                "end": len(text),
                "author": "agent",
                "assertion_status": "asserted",
                "evidence": [evidence],
                "profile_eligible": False,
            }
        ],
    }


def _record_buckets(
    library: Library,
    *,
    wing: str | None,
    providers: Sequence[str] | None,
    excluded: tuple[str, ...],
) -> list[list[dict[str, Any]]]:
    clauses = ["body_status='full'", "message_count > 0"]
    params: list[Any] = []
    if wing:
        clauses.append("wing=?")
        params.append(wing)
    if providers:
        marks = ",".join("?" for _ in providers)
        clauses.append(f"provider IN ({marks})")
        params.extend(providers)
    sql = (
        "SELECT uid, provider, kind, wing, title, created, updated, current_version, current_digest "
        f"FROM records WHERE {' AND '.join(clauses)} ORDER BY updated DESC, created DESC, uid ASC"
    )
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in library.connection.execute(sql, params):
        record_row = dict(row)
        if _has_excluded(record_row["title"], excluded):
            continue
        key = (record_row["wing"], record_row["provider"])
        grouped.setdefault(key, []).append(record_row)
    ordered_keys = sorted(grouped, key=lambda item: (item[0] != "authored", item[1]))
    return [grouped[key] for key in ordered_keys]


def _extract_from_record(
    library: Library,
    row: dict[str, Any],
    *,
    library_id: str,
    per_record: int,
    max_quote_chars: int,
    excluded: tuple[str, ...],
    seen_titles: set[str],
    seen_quotes: set[str],
    seen_note_ids: set[str],
    remaining: int,
) -> list[dict[str, Any]]:
    uid = row["uid"]
    version = row["current_version"]
    revision_digest = row["current_digest"]
    revisions = [item for item in library.history(uid) if item["version"] == version]
    if len(revisions) != 1 or revisions[0]["digest"] != revision_digest:
        return []
    payload = library.record(uid, version=version)
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return []
    id_counts = Counter(m.get("id") for m in messages if isinstance(m, dict))
    record_created = _iso_day(row.get("created") or payload.get("created"))
    record_updated = max(
        _iso_day(row.get("updated") or payload.get("updated"), fallback=record_created),
        record_created,
    )
    user_candidates: list[tuple[int, str, dict[str, Any], int, int, str]] = []
    assistant_candidates: list[tuple[int, str, dict[str, Any], int, int, str]] = []
    for msg_idx, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        msg_id = message.get("id")
        text = message.get("text")
        if (
            not isinstance(msg_id, str)
            or not msg_id.strip()
            or id_counts[msg_id] != 1
            or not isinstance(text, str)
            or not text.strip()
        ):
            continue
        role = str(message.get("role") or "").strip().lower()
        channel = str(message.get("channel") or "").strip().lower()
        if channel in {"tool", "system", "memory", "thinking"}:
            continue
        if role == "user":
            bucket = user_candidates
        elif role in {"assistant", "model"}:
            bucket = assistant_candidates
        else:
            continue
        if len(bucket) >= per_record * 2:
            continue
        for start, end, span in _candidate_spans(
            text, max_quote_chars=max_quote_chars, excluded=excluded
        ):
            bucket.append((msg_idx, msg_id, message, start, end, span))
            if len(bucket) >= per_record * 2:
                break
        if len(user_candidates) >= per_record * 2 and len(assistant_candidates) >= per_record * 2:
            break

    interleaved: list[tuple[int, str, dict[str, Any], int, int, str]] = []
    max_pairs = max(len(user_candidates), len(assistant_candidates))
    for idx in range(max_pairs):
        if idx < len(user_candidates):
            interleaved.append(user_candidates[idx])
        if idx < len(assistant_candidates):
            interleaved.append(assistant_candidates[idx])

    target = min(per_record, remaining)
    built: list[dict[str, Any]] = []
    for msg_idx, msg_id, message, start, end, span in interleaved:
        if len(built) >= target:
            break
        flat_quote = unicodedata.normalize("NFC", " ".join(span.split()))
        if not flat_quote or flat_quote.casefold() in seen_quotes:
            continue
        title = _title_from_flat(flat_quote, seen_titles)
        if title is None:
            continue
        created_day = _iso_day(message.get("ts"), fallback=record_created)
        updated_day = max(record_updated, created_day)
        caller_id = f"zettel-{uid}-{msg_idx}-{start}-{end}"
        nid = note_id(created_day, caller_id)
        if nid in seen_note_ids:
            continue
        seen_titles.add(folded(title))
        seen_quotes.add(flat_quote.casefold())
        seen_note_ids.add(nid)
        msg_text = str(message["text"])
        built.append(
            {
                "id": caller_id,
                "title": title,
                "body": flat_quote,
                "text_origin": "quoted",
                "created": created_day,
                "updated": updated_day,
                "review": {
                    "status": "draft",
                    "reviewer": EXTRACT_REVIEWER,
                    "evidence": ["deterministic library span selection"],
                },
                "relationships": [],
                "attribution": _attribution_object(
                    flat_quote, "deterministic quote-backed text selection"
                ),
                "title_attribution": _attribution_object(
                    title, "deterministic title substring selection"
                ),
                "sources": [
                    {
                        "quote": span,
                        "source": {
                            "library_id": library_id,
                            "uid": uid,
                            "version": version,
                            "revision_digest": revision_digest,
                            "sequence": "main",
                            "message": msg_idx,
                            "message_id": msg_id,
                            "text_digest": text_digest(msg_text),
                            "start": start,
                            "end": end,
                        },
                    }
                ],
            }
        )
    return built


def extract_library_zettels(
    library: Library,
    *,
    limit: int = DEFAULT_LIMIT,
    per_record: int = 2,
    wing: str | None = None,
    providers: Sequence[str] | None = None,
    max_quote_chars: int = DEFAULT_MAX_QUOTE_CHARS,
    exclude_terms: Sequence[str] = (),
) -> dict[str, Any]:
    """Deterministically extract bounded atomic Zettels across the open Library."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= FOLDER_ERROR:
        raise ValueError(f"limit must be an integer from 1 to {FOLDER_ERROR}")
    if (
        isinstance(per_record, bool)
        or not isinstance(per_record, int)
        or not 1 <= per_record <= MAX_PER_RECORD
    ):
        raise ValueError(f"per_record must be an integer from 1 to {MAX_PER_RECORD}")
    if (
        isinstance(max_quote_chars, bool)
        or not isinstance(max_quote_chars, int)
        or not MIN_QUOTE_CHARS <= max_quote_chars <= QUOTE_LIMIT
    ):
        raise ValueError(
            f"max_quote_chars must be an integer from {MIN_QUOTE_CHARS} to {QUOTE_LIMIT}"
        )
    if wing is not None and wing not in {"ai", "authored"}:
        raise ValueError("wing must be ai or authored")

    excluded = tuple(term.strip().casefold() for term in exclude_terms if term and term.strip())
    library_id = "library-" + library.evidence_fingerprint()
    buckets = _record_buckets(library, wing=wing, providers=providers, excluded=excluded)
    positions = [0] * len(buckets)
    zettels: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    seen_quotes: set[str] = set()
    seen_note_ids: set[str] = set()

    while len(zettels) < limit:
        advanced = False
        for bucket_idx, rows in enumerate(buckets):
            pos = positions[bucket_idx]
            if pos >= len(rows):
                continue
            positions[bucket_idx] = pos + 1
            advanced = True
            extracted = _extract_from_record(
                library,
                rows[pos],
                library_id=library_id,
                per_record=per_record,
                max_quote_chars=max_quote_chars,
                excluded=excluded,
                seen_titles=seen_titles,
                seen_quotes=seen_quotes,
                seen_note_ids=seen_note_ids,
                remaining=limit - len(zettels),
            )
            zettels.extend(extracted)
            if len(zettels) >= limit:
                break
        if not advanced:
            break

    return {"schema": ZETTEL_SCHEMA, "zettels": zettels}


def write_private_json(path: Path, payload: dict[str, Any]) -> Path:
    """Atomically write private JSON outside Git and without symlinks, mode 0600."""
    resolved = _absolute(path.expanduser())
    _no_symlinks(resolved)
    require_git_private(resolved.parent)
    resolved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    fd, temp_name = tempfile.mkstemp(prefix=".cce-json-", dir=str(resolved.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.chmod(0o600)
        temp_path.replace(resolved)
    finally:
        temp_path.unlink(missing_ok=True)
    return resolved


def _authorize_batches_destination(destination: Path, store_root: Path) -> Path:
    root = authorize_destination(destination.expanduser())
    target = root.resolve(strict=False)
    store = _absolute(store_root).resolve(strict=False)
    if target == store or store in target.parents or target in store.parents:
        raise ValueError("the notes directory must be outside the library store")
    batches_dir = root / "batches"
    _no_symlinks(batches_dir)
    require_git_private(batches_dir)
    _no_symlinks(root / BATCHES_RECEIPT_NAME)
    return root


def _validate_positive_bounded(value: Any, name: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer from 1 to {maximum}")
    return value


def extract_library_zettel_batches(
    library: Library,
    destination: Path,
    *,
    store_root: Path,
    batch_size: int = DEFAULT_BATCH_SIZE,
    per_record: int = 1,
    max_batches: int | None = None,
    wing: str | None = None,
    providers: Sequence[str] | None = None,
    max_quote_chars: int = DEFAULT_MAX_QUOTE_CHARS,
    exclude_terms: Sequence[str] = (),
    origin_hints: OriginHints | None = None,
    envelope_out: Path | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Deterministically extract Zettels across the open Library in bounded shard batches."""
    _validate_positive_bounded(batch_size, "batch_size", FOLDER_ERROR)
    _validate_positive_bounded(per_record, "per_record", MAX_PER_RECORD)
    if max_batches is not None and (
        isinstance(max_batches, bool) or not isinstance(max_batches, int) or max_batches < 1
    ):
        raise ValueError("max_batches must be a positive integer")
    if (
        isinstance(max_quote_chars, bool)
        or not isinstance(max_quote_chars, int)
        or not MIN_QUOTE_CHARS <= max_quote_chars <= QUOTE_LIMIT
    ):
        raise ValueError(
            f"max_quote_chars must be an integer from {MIN_QUOTE_CHARS} to {QUOTE_LIMIT}"
        )
    if wing is not None and wing not in {"ai", "authored"}:
        raise ValueError("wing must be ai or authored")
    if origin_hints is not None:
        origin_hints.refuse_findings()

    root = _authorize_batches_destination(destination, store_root)
    if envelope_out is not None:
        _no_symlinks(_absolute(envelope_out.expanduser()))
        require_git_private(_absolute(envelope_out.expanduser()).parent)

    excluded = tuple(term.strip().casefold() for term in exclude_terms if term and term.strip())
    library_id = "library-" + library.evidence_fingerprint()
    buckets = _record_buckets(library, wing=wing, providers=providers, excluded=excluded)
    positions = [0] * len(buckets)
    seen_titles: set[str] = set()
    seen_quotes: set[str] = set()
    seen_note_ids: set[str] = set()
    pending: list[dict[str, Any]] = []
    all_zettels: list[dict[str, Any]] = []
    batches: list[dict[str, Any]] = []
    total_authorship: Counter[str] = Counter()
    total_written = 0
    total_unchanged = 0
    total_extracted = 0
    records_scanned = 0

    def flush_batch(batch_items: list[dict[str, Any]]) -> None:
        nonlocal total_written, total_unchanged, total_extracted
        batch_index = len(batches) + 1
        batch_dir = root / "batches" / f"batch-{batch_index:04d}"
        notes_receipt = export_zettel_notes(
            library,
            batch_items,
            batch_dir,
            store_root=store_root,
            origin_hints=origin_hints,
        )
        batch_authorship = Counter(entry["authorship"] for entry in notes_receipt["notes"])
        total_authorship.update(batch_authorship)
        total_written += int(notes_receipt["written"])
        total_unchanged += int(notes_receipt["unchanged"])
        total_extracted += len(batch_items)
        if envelope_out is not None:
            all_zettels.extend(batch_items)
        batches.append(
            {
                "batch": batch_index,
                "directory": str(batch_dir),
                "notes": len(batch_items),
                "written": notes_receipt["written"],
                "unchanged": notes_receipt["unchanged"],
                "authorship_counts": {
                    key: int(batch_authorship.get(key, 0))
                    for key in ("human", "agent", "agent-reviewed", "generated")
                },
            }
        )
        if progress is not None:
            progress(
                {
                    "batch": batch_index,
                    "batch_notes": len(batch_items),
                    "extracted": total_extracted,
                    "records_scanned": records_scanned,
                    "written": notes_receipt["written"],
                    "unchanged": notes_receipt["unchanged"],
                }
            )

    while max_batches is None or len(batches) < max_batches:
        advanced = False
        for bucket_idx, rows in enumerate(buckets):
            if max_batches is not None and len(batches) >= max_batches:
                break
            pos = positions[bucket_idx]
            if pos >= len(rows):
                continue
            positions[bucket_idx] = pos + 1
            advanced = True
            records_scanned += 1
            on_final_batch = max_batches is not None and len(batches) + 1 >= max_batches
            needed = batch_size - len(pending)
            extracted = _extract_from_record(
                library,
                rows[pos],
                library_id=library_id,
                per_record=min(per_record, needed) if on_final_batch else per_record,
                max_quote_chars=max_quote_chars,
                excluded=excluded,
                seen_titles=seen_titles,
                seen_quotes=seen_quotes,
                seen_note_ids=seen_note_ids,
                remaining=needed if on_final_batch else per_record,
            )
            pending.extend(extracted)
            while len(pending) >= batch_size and (
                max_batches is None or len(batches) < max_batches
            ):
                flush_batch(pending[:batch_size])
                pending = pending[batch_size:]
        if not advanced:
            break

    if pending and (max_batches is None or len(batches) < max_batches):
        flush_batch(pending)

    envelope_path = (
        write_private_json(envelope_out, {"schema": ZETTEL_SCHEMA, "zettels": all_zettels})
        if envelope_out is not None
        else None
    )
    receipt = {
        "schema": ZETTEL_BATCHES_SCHEMA,
        "library_id": library_id,
        "directory": str(root),
        "envelope_path": str(envelope_path) if envelope_path is not None else None,
        "records_scanned": records_scanned,
        "extracted": total_extracted,
        "batch_count": len(batches),
        "batch_size": batch_size,
        "per_record": per_record,
        "written": total_written,
        "unchanged": total_unchanged,
        "authorship_counts": {
            key: int(total_authorship.get(key, 0))
            for key in ("human", "agent", "agent-reviewed", "generated")
        },
        "batches": batches,
    }
    write_private_json(root / BATCHES_RECEIPT_NAME, receipt)
    return receipt

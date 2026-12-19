"""Read completed Claude dialogues out of an Orca journal without writing to it.

The journal session id is Orca's own id. The native Claude id is the verified
provider handle. Visible user and assistant text is kept in journal order, then
passed through the canonical credential mask before any conversation id is
derived. A journal that only records a prompt and a sign-in failure is not
completed dialogue.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Set
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .app_cache_sqlite import SnapshotError, snapshot
from .archive_model import Conversation, Message, clean_text, finalize_conversation, to_iso
from .archive_provenance import reclassify_typed_turns
from .credential_redaction import mask_conversation

COMPLETED = "completed_dialogue"
LAUNCH_FAILURE = "launch_failure"
INCOMPLETE = "incomplete"
ABSENT = "absent"
IDENTITY_MISMATCH = "identity_mismatch"
NATIVE_UNVERIFIED = "native_identity_unverified"
DIALOGUE_ROLES = frozenset({"user", "assistant"})
_NATIVE_IN_ITEM = re.compile(
    r"(?:^|:)claude:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?::|$)",
    re.IGNORECASE,
)


class OrcaJournalImportError(ValueError):
    """The journal database could not be read as a dialogue source."""


@dataclass(frozen=True)
class OrcaJournalRecord:
    """One journal session after classification. Message text stays on the conversation."""

    classification: str
    journal_session_id: str
    native_session_id: str
    roles: tuple[str, ...]
    conversation: Conversation | None
    redaction_changes: int


def import_orca_journal_dialogues(
    database: Path,
    *,
    journal_ids: Collection[str] | None = None,
) -> tuple[OrcaJournalRecord, ...]:
    """Return a stable tuple of selected journal classifications."""
    return tuple(iter_orca_journal_dialogues(database, journal_ids=journal_ids))


def iter_orca_journal_dialogues(
    database: Path,
    *,
    journal_ids: Collection[str] | None = None,
) -> Iterator[OrcaJournalRecord]:
    """Import selected journals, or every journal session, in a stable order.

    Read a private snapshot including any pending WAL. Preserve ordered requests
    and sort sets. Requested ids without rows come back as ``absent``. Launch
    failures without completed dialogue never carry a conversation.
    """

    path = Path(database)
    if not path.is_file():
        raise FileNotFoundError(path)
    requested = None
    if isinstance(journal_ids, Set):
        requested = tuple(sorted(journal_ids))
    elif journal_ids is not None:
        requested = tuple(dict.fromkeys(journal_ids))
    if requested == ():
        return

    try:
        with snapshot(path) as connection:
            connection.row_factory = sqlite3.Row
            present = _session_ids(connection, requested)
            present_ids = set(present)
            for journal_id in requested if requested is not None else present:
                yield (
                    _import_session(connection, journal_id)
                    if journal_id in present_ids
                    else OrcaJournalRecord(ABSENT, journal_id, "", (), None, 0)
                )
    except (SnapshotError, sqlite3.Error) as exc:
        raise OrcaJournalImportError("journal database snapshot could not be read") from exc


def _session_ids(
    connection: sqlite3.Connection, requested: tuple[str, ...] | None
) -> tuple[str, ...]:
    if requested is None:
        rows = connection.execute(
            "select distinct session_id from journal_items order by session_id"
        )
        return tuple(row[0] for row in rows)
    placeholders = ",".join("?" for _ in requested)
    rows = connection.execute(
        f"select distinct session_id from journal_items where session_id in ({placeholders})",
        requested,
    )
    return tuple(row[0] for row in rows)


def _import_session(connection: sqlite3.Connection, journal_id: str) -> OrcaJournalRecord:
    rows = connection.execute(
        """
        select ordinal, item_id, kind, message_role, lifecycle_state, signed_out, payload_json
        from journal_items
        where session_id = ? and hidden = 0
        order by ordinal, sequence, item_id
        """,
        (journal_id,),
    ).fetchall()
    parsed = [_parsed_row(row) for row in rows]
    native_id, identity = _native_identity(connection, journal_id, parsed)
    messages = _visible_messages(parsed)
    roles = tuple(message.role for message in messages)
    completed = _is_completed(parsed, messages)
    if not completed and _is_launch_failure(parsed):
        return OrcaJournalRecord(LAUNCH_FAILURE, journal_id, native_id, (), None, 0)
    if identity:
        return OrcaJournalRecord(identity, journal_id, native_id, roles, None, 0)
    if not completed:
        return OrcaJournalRecord(INCOMPLETE, journal_id, native_id, roles, None, 0)
    record = _session_record(connection, journal_id)
    conversation = Conversation(
        provider="claudecode",
        source_id=native_id,
        title=_record_text(record, "conversationName"),
        created=to_iso(record.get("createdAt")),
        updated=to_iso(record.get("updatedAt")),
        model=_model(record),
        messages=messages,
        provenance={
            "adapter": "orca-journal-v1",
            "journal_session_id": journal_id,
            "native_session_id": native_id,
            "provider_handle": "claude",
            "visible_roles": list(roles),
        },
    )
    changed = mask_conversation(conversation)
    finalize_conversation(conversation)
    reclassify_typed_turns(conversation)
    return OrcaJournalRecord(COMPLETED, journal_id, native_id, roles, conversation, changed)


def _parsed_row(row: sqlite3.Row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"])
    except json.JSONDecodeError as exc:
        raise OrcaJournalImportError("journal item payload is not JSON") from exc
    if not isinstance(payload, dict):
        raise OrcaJournalImportError("journal item payload is not an object")
    return {
        "ordinal": row["ordinal"],
        "item_id": str(row["item_id"] or ""),
        "kind": str(row["kind"] or ""),
        "role": str(row["message_role"] or ""),
        "lifecycle_state": str(row["lifecycle_state"] or ""),
        "signed_out": int(row["signed_out"] or 0),
        "payload": payload,
    }


def _native_identity(
    connection: sqlite3.Connection, journal_id: str, rows: list[dict[str, Any]]
) -> tuple[str, str]:
    record = _session_record(connection, journal_id)
    handles = _handle_ids(record)
    embedded = _embedded_ids(rows)
    if len(handles) > 1 or len(embedded) > 1:
        return "", IDENTITY_MISMATCH
    if handles and embedded and {item.lower() for item in handles} != embedded:
        return "", IDENTITY_MISMATCH
    if not handles:
        return "", NATIVE_UNVERIFIED
    return next(iter(handles)), ""


def _handle_ids(record: Mapping[str, Any]) -> set[str]:
    chain = record.get("providerHandleChain")
    if not isinstance(chain, list):
        return set()
    found: set[str] = set()
    for link in chain:
        if not isinstance(link, dict):
            continue
        handle = link.get("handle")
        if not isinstance(handle, dict) or handle.get("provider") != "claude":
            continue
        session_id = handle.get("sessionId")
        if isinstance(session_id, str) and session_id.strip():
            found.add(session_id.strip())
    return found


def _embedded_ids(rows: list[dict[str, Any]]) -> set[str]:
    found: set[str] = set()
    for row in rows:
        found.update(_NATIVE_IN_ITEM.findall(row["item_id"]))
    return {item.lower() for item in found}


def _is_launch_failure(rows: list[dict[str, Any]]) -> bool:
    for row in rows:
        if row["signed_out"]:
            return True
        failure = _body(row).get("failure")
        if isinstance(failure, dict) and failure.get("kind") == "notSignedIn":
            return True
    return False


def _is_completed(rows: list[dict[str, Any]], messages: list[Message]) -> bool:
    roles = {message.role for message in messages if message.text.strip()}
    if not {"user", "assistant"} <= roles:
        return False
    return any(_completed_turn(row) for row in rows)


def _completed_turn(row: dict[str, Any]) -> bool:
    if row["kind"] != "turn":
        return False
    if row["lifecycle_state"] == "completed":
        return True
    body = _body(row)
    return body.get("kind") == "turn" and body.get("state") == "completed"


def _visible_messages(rows: list[dict[str, Any]]) -> list[Message]:
    messages: list[Message] = []
    for row in rows:
        if row["kind"] != "message" or row["role"] not in DIALOGUE_ROLES:
            continue
        text = _block_text(_body(row))
        if not text:
            continue
        messages.append(
            Message(
                role=row["role"],
                text=text,
                ts=to_iso(_payload_time(row["payload"])),
                id=row["item_id"],
                meta={"journal_ordinal": row["ordinal"], "journal_item_id": row["item_id"]},
            )
        )
    return messages


def _block_text(body: Mapping[str, Any]) -> str:
    blocks = body.get("blocks")
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ):
            parts.append(block["text"])
    return clean_text("\n".join(parts)).strip()


def _body(row: dict[str, Any]) -> dict[str, Any]:
    body = row["payload"].get("body")
    return body if isinstance(body, dict) else {}


def _payload_time(payload: Mapping[str, Any]) -> Any:
    return payload.get("observedAt")


def _session_record(connection: sqlite3.Connection, journal_id: str) -> dict[str, Any]:
    row = connection.execute(
        "select record_json from agent_session_records where session_id = ?",
        (journal_id,),
    ).fetchone()
    if row is None:
        return {}
    try:
        record = json.loads(row["record_json"])
    except json.JSONDecodeError as exc:
        raise OrcaJournalImportError("session record is not JSON") from exc
    if not isinstance(record, dict):
        raise OrcaJournalImportError("session record is not an object")
    return record


def _record_text(record: Mapping[str, Any], key: str) -> str:
    value = record.get(key)
    return value.strip() if isinstance(value, str) else ""


def _model(record: Mapping[str, Any]) -> str:
    options = record.get("options")
    if not isinstance(options, dict):
        return ""
    model = options.get("model")
    return model.strip() if isinstance(model, str) else ""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from conversation_corpus_engine.credential_redaction import MARKER
from conversation_corpus_engine.orca_journal_import import (
    ABSENT,
    COMPLETED,
    IDENTITY_MISMATCH,
    INCOMPLETE,
    LAUNCH_FAILURE,
    NATIVE_UNVERIFIED,
    import_orca_journal_dialogues,
)

JOURNAL = "40a0b2fe-1841-46a9-8a48-9c6d97288249"
NATIVE = "46fadb81-96b7-4325-91a1-d59025a17c47"
OTHER_NATIVE = "ee315fc9-b398-46d6-97c2-0b83589a7099"
FAILURE_JOURNAL = "122c2d4c-0ef2-4c0b-8d84-8b87656d7f62"
SECRET = "sk-ant-" + "api03-abcdefghijklmnopqrst"  # allow-secret


def _database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute(
        """
        create table journal_items (
            session_id text not null,
            ordinal integer not null,
            item_id text not null,
            kind text,
            message_role text,
            lifecycle_state text,
            signed_out integer not null default 0,
            hidden integer not null default 0,
            sequence integer not null default 0,
            payload_json text not null
        )
        """
    )
    connection.execute(
        "create table agent_session_records (session_id text primary key, record_json text not null)"
    )
    return connection


def _payload(body: dict, *, observed_at: int = 1_765_964_000_000) -> str:
    return json.dumps({"observedAt": observed_at, "body": body})


def _message(role: str, text: str, item_id: str) -> tuple[str, str, str, str]:
    body = {"kind": "message", "role": role, "blocks": [{"type": "text", "text": text}]}
    return ("message", role, "", _payload(body))


def _add(
    connection: sqlite3.Connection,
    journal_id: str,
    ordinal: int,
    item_id: str,
    kind: str,
    role: str,
    lifecycle: str,
    payload: str,
    *,
    signed_out: int = 0,
    hidden: int = 0,
) -> None:
    connection.execute(
        """
        insert into journal_items (
            session_id, ordinal, item_id, kind, message_role, lifecycle_state,
            signed_out, hidden, sequence, payload_json
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (journal_id, ordinal, item_id, kind, role, lifecycle, signed_out, hidden, ordinal, payload),
    )


def _record(connection: sqlite3.Connection, journal_id: str, native_id: str) -> None:
    connection.execute(
        "insert into agent_session_records (session_id, record_json) values (?, ?)",
        (
            journal_id,
            json.dumps(
                {
                    "conversationName": "fixture dialogue",
                    "createdAt": "2026-12-17T08:10:07.108Z",
                    "updatedAt": "2026-12-17T08:10:08.965Z",
                    "options": {"model": "claude-opus-5-5"},
                    "providerHandleChain": [
                        {"handle": {"provider": "claude", "sessionId": native_id}}
                    ],
                }
            ),
        ),
    )


def _completed_fixture(path: Path) -> None:
    connection = _database(path)
    user_kind, user_role, user_life, user_payload = _message(
        "user", f"please file this token {SECRET}", f"orca:{JOURNAL}"
    )
    _add(connection, JOURNAL, 1, f"orca:{JOURNAL}", user_kind, user_role, user_life, user_payload)
    _add(
        connection,
        JOURNAL,
        2,
        f"legacy:claude:{NATIVE}:turn",
        "turn",
        "",
        "completed",
        _payload({"kind": "turn", "state": "completed"}),
    )
    _add(
        connection,
        JOURNAL,
        3,
        f"claude:{NATIVE}:block",
        "message",
        "reasoning",
        "completed",
        _payload(
            {"kind": "message", "role": "reasoning", "blocks": [{"type": "text", "text": "hidden"}]}
        ),
        hidden=0,
    )
    assistant_kind, assistant_role, assistant_life, assistant_payload = _message(
        "assistant", "filed", f"claude:{NATIVE}:assistant"
    )
    _add(
        connection,
        JOURNAL,
        4,
        f"claude:{NATIVE}:assistant",
        assistant_kind,
        assistant_role,
        assistant_life,
        assistant_payload,
    )
    _add(
        connection,
        JOURNAL,
        5,
        "hidden-user",
        "message",
        "user",
        "",
        _payload({"kind": "message", "role": "user", "blocks": [{"type": "text", "text": "skip"}]}),
        hidden=1,
    )
    _add(
        connection,
        FAILURE_JOURNAL,
        1,
        "failure-user",
        "message",
        "user",
        "",
        _payload(
            {"kind": "message", "role": "user", "blocks": [{"type": "text", "text": "start"}]}
        ),
    )
    _add(
        connection,
        FAILURE_JOURNAL,
        2,
        "failure-status",
        "status",
        "",
        "",
        _payload({"kind": "status", "failure": {"kind": "notSignedIn"}}),
        signed_out=1,
    )
    _record(connection, JOURNAL, NATIVE)
    connection.commit()
    connection.close()


def test_completed_dialogue_keeps_journal_order_and_stable_identity(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    _completed_fixture(database)
    before = database.read_bytes()

    first = import_orca_journal_dialogues(
        database, journal_ids=[JOURNAL, FAILURE_JOURNAL, "missing"]
    )
    second = import_orca_journal_dialogues(
        database, journal_ids=[JOURNAL, FAILURE_JOURNAL, "missing"]
    )

    assert database.read_bytes() == before
    assert [item.classification for item in first] == [COMPLETED, LAUNCH_FAILURE, ABSENT]
    completed, failure, absent = first
    assert failure.conversation is None
    assert absent.conversation is None
    assert completed.native_session_id == NATIVE
    assert completed.roles == ("user", "assistant")
    conversation = completed.conversation
    assert conversation is not None
    assert conversation.uid == f"claudecode-{NATIVE}"
    assert conversation.provenance["journal_session_id"] == JOURNAL
    assert [message.role for message in conversation.messages] == ["user", "assistant"]
    assert [message.id for message in conversation.messages] == [
        f"orca:{JOURNAL}",
        f"claude:{NATIVE}:assistant",
    ]
    assert SECRET not in conversation.messages[0].text
    assert MARKER in conversation.messages[0].text
    assert completed.redaction_changes > 0
    assert conversation == second[0].conversation
    assert [message.id for message in second[0].conversation.messages] == [
        message.id for message in conversation.messages
    ]


def test_launch_failure_with_no_reply_is_not_completed_dialogue(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    connection = _database(database)
    _add(
        connection,
        FAILURE_JOURNAL,
        1,
        "user-only",
        "message",
        "user",
        "",
        _payload(
            {"kind": "message", "role": "user", "blocks": [{"type": "text", "text": "hello"}]}
        ),
    )
    _add(
        connection,
        FAILURE_JOURNAL,
        2,
        "status",
        "status",
        "",
        "",
        _payload({"kind": "status", "text": "sign in", "failure": {"kind": "notSignedIn"}}),
    )
    connection.commit()
    connection.close()

    (record,) = import_orca_journal_dialogues(database)
    assert record.classification == LAUNCH_FAILURE
    assert record.conversation is None
    assert record.roles == ()


def test_user_and_assistant_without_a_completed_turn_stay_incomplete(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    connection = _database(database)
    _add(
        connection,
        JOURNAL,
        1,
        "user",
        "message",
        "user",
        "",
        _payload(
            {"kind": "message", "role": "user", "blocks": [{"type": "text", "text": "hello"}]}
        ),
    )
    _add(
        connection,
        JOURNAL,
        2,
        f"claude:{NATIVE}:assistant",
        "message",
        "assistant",
        "",
        _payload(
            {"kind": "message", "role": "assistant", "blocks": [{"type": "text", "text": "hi"}]}
        ),
    )
    _record(connection, JOURNAL, NATIVE)
    connection.commit()
    connection.close()

    (record,) = import_orca_journal_dialogues(database)
    assert record.classification == INCOMPLETE
    assert record.conversation is None
    assert record.roles == ("user", "assistant")


def test_handle_must_match_the_native_id_inside_journal_items(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    connection = _database(database)
    _add(
        connection,
        JOURNAL,
        1,
        "user",
        "message",
        "user",
        "",
        _payload(
            {"kind": "message", "role": "user", "blocks": [{"type": "text", "text": "hello"}]}
        ),
    )
    _add(
        connection,
        JOURNAL,
        2,
        "turn",
        "turn",
        "",
        "completed",
        _payload({"kind": "turn", "state": "completed"}),
    )
    _add(
        connection,
        JOURNAL,
        3,
        f"claude:{OTHER_NATIVE}:assistant",
        "message",
        "assistant",
        "",
        _payload(
            {"kind": "message", "role": "assistant", "blocks": [{"type": "text", "text": "hi"}]}
        ),
    )
    _record(connection, JOURNAL, NATIVE)
    connection.commit()
    connection.close()

    (record,) = import_orca_journal_dialogues(database)
    assert record.classification == IDENTITY_MISMATCH
    assert record.conversation is None


def test_a_completed_shape_without_a_provider_handle_is_unverified(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    connection = _database(database)
    _add(
        connection,
        JOURNAL,
        1,
        "user",
        "message",
        "user",
        "",
        _payload(
            {"kind": "message", "role": "user", "blocks": [{"type": "text", "text": "hello"}]}
        ),
    )
    _add(
        connection,
        JOURNAL,
        2,
        "turn",
        "turn",
        "",
        "completed",
        _payload({"kind": "turn", "state": "completed"}),
    )
    _add(
        connection,
        JOURNAL,
        3,
        "assistant",
        "message",
        "assistant",
        "",
        _payload(
            {"kind": "message", "role": "assistant", "blocks": [{"type": "text", "text": "hi"}]}
        ),
    )
    connection.commit()
    connection.close()

    (record,) = import_orca_journal_dialogues(database)
    assert record.classification == NATIVE_UNVERIFIED
    assert record.conversation is None

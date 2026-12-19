from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from conversation_corpus_engine import app_cache_sqlite
from conversation_corpus_engine.archive_model import Conversation, Message
from conversation_corpus_engine.corpus_store import register_corpus_store
from conversation_corpus_engine.credential_redaction import MARKER
from conversation_corpus_engine.library_build import build_library, publish_library, refresh_library
from conversation_corpus_engine.library_store import Library
from conversation_corpus_engine.orca_journal_import import (
    ABSENT,
    COMPLETED,
    IDENTITY_MISMATCH,
    INCOMPLETE,
    LAUNCH_FAILURE,
    NATIVE_UNVERIFIED,
    OrcaJournalImportError,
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


@pytest.mark.parametrize("ordinal", [0, 6])
def test_sign_in_failure_preserves_completed_dialogue(tmp_path: Path, ordinal: int) -> None:
    database = tmp_path / "journal.sqlite"
    _completed_fixture(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        _add(
            connection,
            JOURNAL,
            ordinal,
            "failed-attempt",
            "status",
            "",
            "",
            _payload({"kind": "status", "failure": {"kind": "notSignedIn"}}),
            signed_out=1,
        )

    (record,) = import_orca_journal_dialogues(database, journal_ids=[JOURNAL])
    assert record.classification == COMPLETED
    assert record.roles == ("user", "assistant")
    assert record.conversation is not None


def test_wal_rows_are_read_without_touching_source_sidecars(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    _completed_fixture(database)
    with closing(sqlite3.connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "update journal_items set payload_json = ? where item_id = ?",
            (_message("assistant", "WAL reply", "")[3], f"claude:{NATIVE}:assistant"),
        )
        writer.commit()
        assert database.with_suffix(".sqlite-wal").stat().st_size
        before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
        (record,) = import_orca_journal_dialogues(database, journal_ids=[JOURNAL])
        assert record.conversation is not None
        assert record.conversation.messages[-1].text == "WAL reply"
        assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before

    assert {path.name for path in tmp_path.iterdir()} == {database.name}
    (record,) = import_orca_journal_dialogues(database, journal_ids=[JOURNAL])
    assert record.conversation is not None
    assert record.conversation.messages[-1].text == "WAL reply"
    assert {path.name for path in tmp_path.iterdir()} == {database.name}


def test_harness_user_turn_is_machine_authored(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    _completed_fixture(database)
    harness = "You are working inside Orca, a multi-agent IDE. You are a dispatched worker."
    with closing(sqlite3.connect(database)) as connection, connection:
        _add(connection, JOURNAL, 0, "dispatcher", *_message("user", harness, "dispatcher"))

    (record,) = import_orca_journal_dialogues(database, journal_ids=[JOURNAL])
    assert record.conversation is not None
    injected, human, assistant = record.conversation.messages
    assert injected.text == harness
    assert injected.author == "machine"
    assert injected.channel == "system"
    assert injected.typed_chars == 0
    assert injected.meta["author_basis"] == "harness-text"
    assert human.author == "human"
    assert assistant.author == "machine"
    assert record.conversation.index_row()["snippet"].startswith("please file this token")


def test_unordered_requests_are_sorted(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    _completed_fixture(database)
    selection = {JOURNAL, FAILURE_JOURNAL, "missing", "absent"}
    for unordered in (selection, frozenset(selection)):
        records = import_orca_journal_dialogues(database, journal_ids=unordered)
        assert [record.journal_session_id for record in records] == sorted(selection)


@pytest.mark.parametrize("malformed", [False, True])
def test_snapshot_connection_closes_on_success_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, malformed: bool
) -> None:
    database = tmp_path / "journal.sqlite"
    _completed_fixture(database)
    if malformed:
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("update journal_items set payload_json = 'broken JSON'")

    connect = sqlite3.connect
    opened = []

    def track_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(app_cache_sqlite.sqlite3, "connect", track_connection)
    if malformed:
        with pytest.raises(OrcaJournalImportError, match="payload is not JSON"):
            import_orca_journal_dialogues(database, journal_ids=[JOURNAL])
    else:
        (record,) = import_orca_journal_dialogues(database, journal_ids=[JOURNAL])
        assert record.classification == COMPLETED
    (connection,) = opened
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        connection.execute("SELECT 1")


def test_library_intake_indexes_selected_journal_as_partial(tmp_path: Path) -> None:
    database = tmp_path / "journal.sqlite"
    _completed_fixture(database)
    project, store = tmp_path / "project", tmp_path / "store"
    project.mkdir()
    store.mkdir()
    register_corpus_store(project, store)
    declaration = {"path": str(database), "journal_ids": [JOURNAL, FAILURE_JOURNAL]}
    manifest = {"schema": "cce.library-sources.v2", "orca_journals": [declaration]}
    with pytest.raises(ValueError, match="Orca journal intake requires"):
        build_library(
            {**manifest, "schema": "cce.library-sources.v1"},
            project_root=project,
            store_root=store,
        )
    report = build_library(manifest, project_root=project, store_root=store)
    assert report["accepted_observations"] == 1
    assert report["sources"][0] == {"kind": "orca_journal", **declaration, "records": 1}
    assert report["findings"][0]["code"] == "orca_journal_launch_failure"
    assert not report["coverage_complete"]
    dialogue = import_orca_journal_dialogues(database, journal_ids=[JOURNAL])[0].conversation
    assert dialogue is not None
    uid = dialogue.uid
    with Library(Path(report["generation"]) / "library.sqlite") as library:
        record = library.record(uid)
        assert record["extra"]["body_status"] == "partial"
        assert record["extra"]["body_reason"] == "journal_visible_dialogue_only"
        assert [message["role"] for message in record["messages"]] == ["user", "assistant"]
        assert record["messages"][1]["text"] == "filed"

    generation = Path(report["generation"])
    publish_library(generation, project_root=project, store_root=store)
    inode = (generation / "library.sqlite").stat().st_ino
    refreshed = refresh_library(manifest, project_root=project, store_root=store)
    assert Path(refreshed["generation"]) == generation
    assert (generation / "library.sqlite").stat().st_ino == inode
    with Library(generation / "library.sqlite") as library:
        assert library.record(uid) == record

    # A newer journal-only view can advance; a verified native record wins.
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "update journal_items set payload_json=? where session_id=? and ordinal=4",
            (_message("assistant", "new journal reply", "unused")[3], JOURNAL),
        )
        connection.execute(
            "update agent_session_records set record_json=json_set(record_json,'$.updatedAt',?) where session_id=?",
            ("2026-12-17T08:10:09Z", JOURNAL),
        )
        connection.commit()
    refresh_library(manifest, project_root=project, store_root=store)
    with Library(generation / "library.sqlite") as library:
        assert library.record(uid)["messages"][1]["text"] == "new journal reply"

    # An unseen older view must not become the current record.
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "update journal_items set payload_json=? where session_id=? and ordinal=4",
            (_message("assistant", "older unseen reply", "unused")[3], JOURNAL),
        )
        connection.execute(
            "update agent_session_records set record_json=json_set(record_json,'$.updatedAt',?) where session_id=?",
            ("2026-12-17T08:10:07Z", JOURNAL),
        )
        connection.commit()
    refresh_library(manifest, project_root=project, store_root=store)
    with Library(generation / "library.sqlite") as library:
        assert library.record(uid)["messages"][1]["text"] == "new journal reply"

    # A separate journal with the same native handle is another observation.
    second_journal = "6303fae1-e954-4f0f-97be-e82e9f8b3928"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "insert into journal_items select ?, ordinal, item_id, kind, message_role, lifecycle_state, signed_out, hidden, sequence, payload_json from journal_items where session_id=?",
            (second_journal, JOURNAL),
        )
        connection.execute(
            "insert into agent_session_records select ?, json_set(record_json,'$.updatedAt',?) from agent_session_records where session_id=?",
            (second_journal, "2026-12-17T08:10:10Z", JOURNAL),
        )
        connection.commit()
    extras = {"path": str(database), "journal_ids": [JOURNAL, second_journal]}
    refresh_library({**manifest, "orca_journals": [extras]}, project_root=project, store_root=store)
    with Library(generation / "library.sqlite") as library:
        assert library.record(uid)["messages"][1]["text"] == "new journal reply"

    archive = tmp_path / "archive"
    shard = archive / "provider-claudecode" / "collection-claudecode-conversations.jsonl"
    shard.parent.mkdir(parents=True)
    native = Conversation(
        provider="claudecode",
        source_id=NATIVE,
        title="Native fixture",
        messages=[
            Message(role="user", text="native request"),
            Message(role="assistant", text="native response"),
        ],
    )
    shard.write_text(json.dumps(native.to_dict()) + "\n")
    refresh_library(
        {**manifest, "archives": [str(archive)]}, project_root=project, store_root=store
    )
    with Library(generation / "library.sqlite") as library:
        assert library.record(uid)["messages"][1]["text"] == "native response"
        assert library.record(uid)["extra"]["body_status"] == "full"

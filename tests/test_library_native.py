from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
import subprocess
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from conversation_corpus_engine import library_native
from conversation_corpus_engine.corpus_store import register_corpus_store
from conversation_corpus_engine.library_build import (
    build_library,
    publish_library,
    refresh_library,
)
from conversation_corpus_engine.library_native import _protobuf_strings, iter_estate
from conversation_corpus_engine.library_store import Library


def estate(tmp_path: Path, rows, observations=()):
    path = tmp_path / "estate.sqlite"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            "CREATE TABLE sessions (agent_family TEXT, session_id TEXT, custody_path TEXT, "
            "parent_session_id TEXT, prompt_title TEXT, prompt_snippet TEXT, started_at TEXT, "
            "ended_at TEXT, project_root TEXT);"
            "CREATE TABLE source_observations (agent_family TEXT, source_path TEXT, "
            "object_key TEXT, native_id TEXT);"
        )
        for family, sid, source in rows:
            connection.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    family,
                    sid,
                    str(source),
                    "parent",
                    "A synthetic session",
                    "metadata preview",
                    "",
                    "",
                    "",
                ),
            )
        connection.executemany("INSERT INTO source_observations VALUES (?,?,?,?)", observations)
    return path


def jsonl(path: Path, rows):
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return path


def codex_message(event_id, text, role="user"):
    return {
        "type": "response_item",
        "timestamp": "2026-01-01T00:00:00Z",
        "payload": {
            "type": "message",
            "id": event_id,
            "role": role,
            "content": [{"type": "input_text", "text": text}],
        },
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "function_call", "call_id": "tool", "arguments": "{}"},
        {"type": "reasoning", "summary": [{"text": "reasoning"}]},
        {"type": "message", "role": "developer", "content": "system context"},
        {"type": "message", "role": "user", "content": [{"type": "input_image"}]},
        {"type": "message", "role": "user", "content": []},
        None,
    ],
)
def test_codex_nonconversational_responses_keep_event_message_fallback(tmp_path, payload):
    source = jsonl(
        tmp_path / "rollout.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "s"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "question"}},
            {"type": "response_item", "payload": payload},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "answer"}},
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("codex", "s", source)])))
    assert [
        (m.role, m.text)
        for m in item.messages
        if m.role in {"user", "assistant"} and m.channel != "thinking"
    ] == [
        ("user", "question"),
        ("assistant", "answer"),
    ]
    assert item.extra["body_status"] == "full"


@pytest.mark.parametrize("response_role", ["user", "assistant"])
def test_codex_actual_response_suppresses_only_its_own_role_mirror(tmp_path, response_role):
    source = jsonl(
        tmp_path / "rollout.jsonl",
        [
            {
                "type": "event_msg",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": {"type": "user_message", "message": "question"},
            },
            codex_message(
                "actual", "question" if response_role == "user" else "answer", response_role
            ),
            {
                "type": "event_msg",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": {"type": "agent_message", "message": "answer"},
            },
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("codex", "s", source)])))
    assert [(m.role, m.text) for m in item.messages] == [
        ("user", "question"),
        ("assistant", "answer"),
    ]
    mirrored = next(m for m in item.messages if m.role == response_role)
    assert len(mirrored.meta["source_locations"]) == 2


@pytest.mark.parametrize(
    ("event_text", "event_id", "event_time", "response_id", "response_time", "expected"),
    [
        (
            "different",
            None,
            "2026-01-01T00:00:00Z",
            "r",
            "2026-01-01T00:00:00Z",
            ["different", "response"],
        ),
        (
            "response",
            "event",
            "2026-01-01T00:00:00Z",
            "other",
            "2026-01-01T00:00:00Z",
            ["response", "response"],
        ),
        ("response", None, None, None, None, ["response", "response"]),
        (
            "response",
            None,
            "2026-01-02T00:00:00Z",
            None,
            "2026-01-01T00:00:00Z",
            ["response", "response"],
        ),
        ("response", "same", None, "same", None, ["response"]),
        ("changed", "same", None, "same", None, ["changed", "response"]),
        (
            "response",
            None,
            "2026-01-01T00:00:00.100Z",
            None,
            "2026-01-01T00:00:00.900Z",
            ["response", "response"],
        ),
        (
            "response",
            None,
            "2026-01-01T00:00:00.100Z",
            None,
            "2026-01-01T00:00:00.100Z",
            ["response"],
        ),
        ("response", None, "invalid", None, "invalid", ["response", "response"]),
    ],
)
def test_codex_only_proven_corresponding_event_occurrences_are_mirrors(
    tmp_path, *, event_text, event_id, event_time, response_id, response_time, expected
):
    response = codex_message(response_id, "response")
    response["timestamp"] = response_time
    source = jsonl(
        tmp_path / "rollout.jsonl",
        [
            {
                "type": "event_msg",
                "timestamp": event_time,
                "payload": {"type": "user_message", "id": event_id, "message": event_text},
            },
            response,
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("codex", "s", source)])))
    assert [m.text for m in item.messages] == expected
    if len(expected) == 1:
        assert len(item.messages[0].meta["source_locations"]) == 2


def test_codex_mirror_accounting_retains_repeated_event_occurrences(tmp_path):
    event = {
        "type": "event_msg",
        "timestamp": "2026-01-01T00:00:00Z",
        "payload": {"type": "user_message", "message": "repeat"},
    }
    source = jsonl(tmp_path / "rollout.jsonl", [event, codex_message(None, "repeat"), event])
    item = next(iter_estate(estate(tmp_path, [("codex", "s", source)])))
    assert [m.text for m in item.messages] == ["repeat", "repeat"]
    assert len({m.id for m in item.messages}) == 2
    assert [len(m.meta["source_locations"]) for m in item.messages] == [2, 1]


@pytest.mark.parametrize("damage", ["truncated", "invalid_deflate"])
def test_gzip_decode_failure_preserves_identity_and_continues_inventory(tmp_path, damage):
    source = tmp_path / "broken.jsonl.gz"
    compressed = gzip.compress((json.dumps(codex_message("u", "unreadable")) + "\n").encode())
    source.write_bytes(
        compressed[:-5] if damage == "truncated" else compressed[:10] + b"\x06" + compressed[11:]
    )
    valid = jsonl(tmp_path / "valid.jsonl", [codex_message("u", "later session")])
    report = {}
    records = list(
        iter_estate(
            estate(tmp_path, [("codex", "a", source), ("codex", "b", valid)]), report=report
        )
    )
    assert [record.source_id for record in records] == ["a", "b"]
    assert records[0].extra["body_status"] == "metadata_only"
    assert not records[0].messages
    assert any(f.startswith("source_error:") for f in records[0].extra["findings"])
    assert [m.text for m in records[1].messages] == ["later session"]
    assert records[1].extra["body_status"] == "full"
    assert report["records"] == 2
    assert report["findings"]["source_error"] == 1


def test_gzip_decode_failure_keeps_other_observations_for_same_identity(tmp_path):
    source = tmp_path / "broken.jsonl.gz"
    source.write_bytes(gzip.compress(b"unreadable")[:-4])
    valid = jsonl(tmp_path / "valid.jsonl", [codex_message("u", "preserved observation")])
    database = estate(
        tmp_path, [("codex", "s", source)], [("codex", str(valid), "session_meta", "s")]
    )
    item = next(iter_estate(database))
    assert [m.text for m in item.messages] == ["preserved observation"]
    assert item.extra["body_status"] == "partial"
    assert any(f.startswith("source_error:") for f in item.extra["findings"])


def test_codex_nested_events_keep_repeated_text_and_tool_roles(tmp_path):
    source = jsonl(
        tmp_path / "rollout.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "s1"}},
            codex_message("u1", "repeat"),
            codex_message("u2", "repeat"),
            codex_message("s", "system context", "developer"),
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call1",
                    "output": "tool result",
                },
            },
        ],
    )
    before = source.read_bytes()
    report = {}
    records = list(iter_estate(estate(tmp_path, [("codex", "s1", source)]), report=report))
    item = records[0]
    assert [message.text for message in item.messages] == [
        "repeat",
        "repeat",
        "system context",
        "tool result",
    ]
    assert len({message.id for message in item.messages}) == 4
    assert [message.role for message in item.messages] == ["user", "user", "system", "tool"]
    assert item.extra["body_status"] == "full"
    assert item.extra["parent_session_id"] == "parent"
    assert item.extra["lane"] == "coding"
    assert report["records"] == 1
    assert source.read_bytes() == before


def test_same_native_id_in_two_families_is_not_collapsed(tmp_path):
    source = tmp_path / "missing.jsonl"
    records = list(
        iter_estate(estate(tmp_path, [("codex", "same", source), ("claude", "same", source)]))
    )
    assert {item.provider for item in records} == {"codex", "claudecode"}
    assert len({item.uid for item in records}) == 2
    assert all(item.extra["body_status"] == "metadata_only" for item in records)
    assert all(not item.messages for item in records)


def test_duplicate_observations_preserve_changed_native_message(tmp_path):
    first = jsonl(tmp_path / "a.jsonl", [codex_message("u", "first")])
    second = jsonl(tmp_path / "b.jsonl", [codex_message("u", "changed")])
    db = estate(tmp_path, [("codex", "s", first)], [("codex", str(second), "session_meta", "s")])
    item = next(iter_estate(db))
    assert {m.text for m in item.messages} == {"first", "changed"}
    assert len({m.id for m in item.messages}) == 2
    assert len(item.extra["source_observations"]) == 2
    assert any("revision_of" in message.meta for message in item.messages)


def test_same_event_replayed_in_two_files_keeps_locations(tmp_path):
    first = jsonl(tmp_path / "a.jsonl", [codex_message("u", "same")])
    second = jsonl(tmp_path / "b.jsonl", [codex_message("u", "same")])
    db = estate(tmp_path, [("codex", "s", first)], [("codex", str(second), "session_meta", "s")])
    item = next(iter_estate(db))
    assert len(item.messages) == 1
    assert len(item.messages[0].meta["source_locations"]) == 2


@pytest.mark.parametrize(
    ("second_text", "second_timestamp"),
    [
        ("same", "2026-01-01T00:00:00Z"),
        ("different", "2026-01-01T00:00:00Z"),
        ("same", "2026-01-02T00:00:00Z"),
    ],
)
def test_idless_events_at_same_line_in_distinct_files_remain_occurrences(
    tmp_path, second_text, second_timestamp
):
    first_event = codex_message(None, "same")
    second_event = codex_message(None, second_text)
    second_event["timestamp"] = second_timestamp
    first = jsonl(tmp_path / "a.jsonl", [first_event])
    second = jsonl(tmp_path / "b.jsonl", [second_event])
    db = estate(tmp_path, [("codex", "s", first)], [("codex", str(second), "session_meta", "s")])
    item = next(iter_estate(db))
    assert len(item.messages) == 2
    assert len({message.id for message in item.messages}) == 2
    assert [message.text for message in item.messages] == ["same", second_text]
    assert [message.ts for message in item.messages] == [first_event["timestamp"], second_timestamp]
    assert all("revision_of" not in message.meta for message in item.messages)
    assert all(len(message.meta["source_locations"]) == 1 for message in item.messages)


def test_claude_blocks_preserve_tool_thinking_and_parent_metadata(tmp_path):
    source = jsonl(
        tmp_path / "claude.jsonl",
        [
            {
                "type": "assistant",
                "uuid": "a",
                "sessionId": "s",
                "parentUuid": "p",
                "isSidechain": True,
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "reply"},
                        {"type": "thinking", "thinking": "reason"},
                        {
                            "type": "tool_use",
                            "id": "call",
                            "name": "read",
                            "input": {"path": "synthetic"},
                        },
                        {"type": "tool_result", "tool_use_id": "call", "content": "result"},
                    ],
                },
            }
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("claude", "s", source)])))
    assert [m.channel for m in item.messages] == ["reply", "thinking", "tool", "tool"]
    assert item.messages[0].meta["parent_id"] == "p"
    assert item.messages[0].meta["sidechain"] is True


def test_claude_jsonl_unicode_separators_recover_partial_revision(tmp_path, monkeypatch):
    question = "before\u0085next\u2028line\u2029paragraph"
    turns = [("user", "first"), ("assistant", question), ("user", "last")]
    rows = [
        {
            "type": role,
            "uuid": str(index),
            "sessionId": "s",
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        }
        for index, (role, text) in enumerate(turns)
    ]
    source = tmp_path / "claude.jsonl"
    raw = ("\r\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\r\n").encode()
    source.write_bytes(raw)
    inventory = estate(tmp_path, [("claude", "s", source)])
    manifest = {"schema": "cce.library-sources.v1", "estate_databases": [str(inventory)]}
    project, store = tmp_path / "project", tmp_path / "store"
    project.mkdir()
    store.mkdir()
    register_corpus_store(project, store)

    read_bytes = library_native.read_native_source_bytes

    def legacy_boundaries(path, limit):
        data, digest = read_bytes(path, limit)
        return "\n".join(data.decode().splitlines()).encode(), digest

    # Reproduce the old parser's effective input and source digest without editing the file.
    with monkeypatch.context() as patch:
        patch.setattr(library_native, "read_native_source_bytes", legacy_boundaries)
        built = build_library(manifest, project_root=project, store_root=store)
    generation = Path(built["generation"])
    publish_library(generation, project_root=project, store_root=store)
    with Library(generation / "library.sqlite") as library:
        uid = library.connection.execute("SELECT uid FROM records").fetchone()[0]
        before = library.record(uid)
        assert before["extra"]["body_status"] == "partial"
        assert [m["text"] for m in before["messages"]] == ["first", "last"]

    result = refresh_library(manifest, project_root=project, store_root=store)
    assert result["snapshot"] == 2
    with Library(generation / "library.sqlite") as library:
        after = library.record(uid)
        assert after["extra"]["body_status"] == "full"
        assert not after["extra"]["findings"]
        assert [(m["role"], m["text"]) for m in after["messages"]] == turns
        assert after["provenance"]["source_sha256"] == before["provenance"]["source_sha256"]
        assert len(library.history(uid)) == 2
    assert source.read_bytes() == raw


def test_gemini_census_resolves_relative_path_and_patch_messages(tmp_path):
    source = jsonl(
        tmp_path / "session.jsonl",
        [
            {"sessionId": "g", "startTime": "2026-01-01T00:00:00Z"},
            {"$set": {"messages": [{"id": "m", "type": "user", "content": [{"text": "ask"}]}]}},
            {"id": "a", "type": "gemini", "content": "answer"},
        ],
    )
    census = tmp_path / "census.json"
    census.write_text(
        json.dumps(
            {
                "root_path": str(tmp_path),
                "sessions": [{"session_id": "g", "relative_path": source.name}],
            }
        )
    )
    db = estate(tmp_path, [("gemini", "g", census)], [("gemini", str(census), "sessions/0", "g")])
    item = next(iter_estate(db))
    assert item.provider == "geminicli"
    assert [m.text for m in item.messages] == ["ask", "answer"]
    assert item.extra["body_status"] == "full"


def test_copilot_events_directory_and_missing_body_are_honest(tmp_path):
    directory = tmp_path / "state"
    directory.mkdir()
    jsonl(
        directory / "events.jsonl",
        [
            {"type": "user.message", "id": "u", "data": {"content": "hello"}},
            {"type": "assistant.message", "id": "a", "data": {"content": "world"}},
            {"type": "tool.execution_complete", "id": "t", "data": {"result": {"content": "done"}}},
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("copilot", "c", directory)])))
    assert item.provider == "copilotcli"
    assert [m.role for m in item.messages] == ["user", "assistant", "tool"]


def test_opencode_reads_legacy_and_v2_in_read_only_mode(tmp_path):
    source = tmp_path / "opencode.db"
    with sqlite3.connect(source) as c:
        c.executescript(
            "CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT); CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INT, data TEXT); CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INT, time_created INT, data TEXT);"
        )
        c.execute(
            "INSERT INTO message VALUES (?,?,?,?)", ("u", "s", 1, json.dumps({"role": "user"}))
        )
        c.execute(
            "INSERT INTO part VALUES (?,?,?,?,?)",
            ("p", "u", "s", 1, json.dumps({"type": "text", "text": "legacy"})),
        )
        c.execute(
            "INSERT INTO session_message VALUES (?,?,?,?,?,?)",
            (
                "a",
                "s",
                "assistant",
                2,
                2,
                json.dumps({"content": [{"type": "text", "text": "modern"}]}),
            ),
        )
    before = source.read_bytes()
    item = next(iter_estate(estate(tmp_path, [("opencode", "s", source)])))
    assert [m.text for m in item.messages] == ["legacy", "modern"]
    assert source.read_bytes() == before
    assert item.provenance["source_sha256"]
    assert item.provenance["hash_scope"] == "selected-native-records"


@pytest.mark.parametrize("gap", [None, "missing", "invalid"])
def test_opencode_recovers_ordered_v2_parts_and_revises_prior_body(tmp_path, gap):
    source = tmp_path / "opencode.db"
    inventory = estate(tmp_path, [("opencode", "s", source)])
    with sqlite3.connect(source) as c:
        c.execute(
            "CREATE TABLE session_message ("
            "id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INT, time_created INT, data TEXT)"
        )
        c.executemany(
            "INSERT INTO session_message VALUES (?, 's', ?, ?, 1, ?)",
            [
                ("u", "user", 1, '{"content":[{"text":""}],"text":"inline question"}'),
                ("a", "assistant", 2, '{"content":[]}'),
                ("i", "assistant", 3, '{"content":"mirrored reply"}'),
                ("done", "idle", 5, "{}"),
            ],
        )
    prior = next(iter_estate(inventory))
    with sqlite3.connect(source) as c:
        c.execute(
            "CREATE TABLE session_part ("
            "message_id TEXT, session_id TEXT, ordinal INT, type TEXT, data TEXT, "
            "PRIMARY KEY(message_id, ordinal))"
        )
        c.executemany(
            "INSERT INTO session_part VALUES (?,?,?,?,?)",
            [
                ("a", "s", 11, "text", '{"text":"later"}'),
                ("a", "s", 2, "reasoning", '{"text":"thinking"}'),
                ("a", "s", 7, "tool", '{"state":{"output":"tool output"}}'),
                ("a", "s", 5, "text", '{"text":"first reply"}'),
                ("a", "other", 1, "text", '{"text":"another session"}'),
                ("i", "s", 0, "text", '{"text":"mirrored reply"}'),
                ("u", "s", 0, "text", '{"text":"  "}'),
            ],
        )
        if gap == "missing":
            c.execute("INSERT INTO session_message VALUES ('gap','s','assistant',4,1,'{}')")
            c.execute("INSERT INTO session_part VALUES ('gap','s',0,'text',?)", ('{"text":""}',))
        if gap == "invalid":
            c.execute("INSERT INTO session_part VALUES ('a','s',9,'text','not json')")
    before = source.read_bytes()
    recovered = next(iter_estate(inventory))
    assert source.read_bytes() == before
    assert [(m.channel, m.text) for m in recovered.messages if m.channel != "tool"] == [
        ("typed", "inline question"),
        ("thinking", "thinking"),
        ("reply", "first reply"),
        ("reply", "later"),
        ("reply", "mirrored reply"),
    ]
    assert recovered.messages[3].role == "tool"
    assert json.loads(recovered.messages[3].text)["state"]["output"] == "tool output"
    assert (
        recovered.messages[2]
        .meta["source_locations"][0]["source_locator"]
        .endswith("#session_part/a/5")
    )
    assert prior.provenance["source_sha256"] != recovered.provenance["source_sha256"]
    assert recovered.extra["body_status"] == ("partial" if gap else "full")
    if gap:
        code = "opencode_message_body_missing" if gap == "missing" else "invalid_opencode_part"
        assert any(finding.startswith(code + ":") for finding in recovered.extra["findings"])
    # The prior reader omitted empty inline headers without reporting a gap.
    prior.extra.update(body_status="full", findings=[])
    prior.messages.insert(0, replace(prior.messages[0], id="legacy-blank", text="  "))
    with Library.create(tmp_path / "library.sqlite") as library:
        first = library.put(prior)
        if gap:
            missing_prior_passage = deepcopy(recovered)
            missing_prior_passage.messages.pop(0)
            assert library.put(missing_prior_passage, reconcile=True)["disposition"] == (
                "lower_body_coverage"
            )
        revised = library.put(recovered, reconcile=True)
        assert first["uid"] == revised["uid"]
        assert revised["version"] == "1.1.0"
        assert library.record(first["uid"])["extra"]["body_status"] == (
            "partial" if gap else "full"
        )


@pytest.mark.parametrize("inline_first", [False, True])
def test_opencode_folds_split_and_inline_mirrors_across_observed_copies(tmp_path, inline_first):
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    inline, split = (first, second) if inline_first else (second, first)
    for path, content in ((inline, ["echo", "echo"]), (split, [])):
        with sqlite3.connect(path) as c:
            c.execute(
                "CREATE TABLE session_message ("
                "id TEXT, session_id TEXT, type TEXT, seq INT, time_created INT, data TEXT)"
            )
            c.execute(
                "INSERT INTO session_message VALUES ('m','s','assistant',1,1,?)",
                (json.dumps({"content": content}),),
            )
    with sqlite3.connect(inline) as c:
        c.execute(
            "INSERT INTO session_message VALUES ('next','s','user',2,2,?)",
            (json.dumps({"content": "next turn"}),),
        )
    with sqlite3.connect(split) as c:
        c.execute(
            "CREATE TABLE session_part ("
            "message_id TEXT, session_id TEXT, ordinal INT, type TEXT, data TEXT)"
        )
        c.executemany(
            "INSERT INTO session_part VALUES ('m','s',?,?,?)",
            [
                (1, "reasoning", '{"text":"thinking"}'),
                (3, "text", '{"text":"echo"}'),
                (5, "text", '{"text":"echo"}'),
            ],
        )
    inventory = estate(
        tmp_path,
        [("opencode", "s", inline)],
        [("opencode", str(path), "session_v2/s", "s") for path in (inline, split)],
    )
    item = next(iter_estate(inventory))
    assert item.extra["body_status"] == "full"
    assert [(message.channel, message.text) for message in item.messages] == [
        ("thinking", "thinking"),
        ("reply", "echo"),
        ("reply", "echo"),
        ("typed", "next turn"),
    ]
    for message, ordinal in zip(item.messages[1:3], (3, 5), strict=True):
        assert [loc["source_locator"] for loc in message.meta["source_locations"]] == [
            f"{split}#session_part/m/{ordinal}",
            f"{inline}#session_message/m",
        ]


@pytest.mark.parametrize("invalid_text_part", [False, True])
@pytest.mark.parametrize("inline_field", ["content", "text"])
def test_opencode_reasoning_part_keeps_inline_reply(tmp_path, invalid_text_part, inline_field):
    source = tmp_path / "opencode.db"
    inventory = estate(tmp_path, [("opencode", "s", source)])
    with sqlite3.connect(source) as connection:
        connection.execute(
            "CREATE TABLE session_message ("
            "id TEXT, session_id TEXT, type TEXT, seq INT, time_created INT, data TEXT)"
        )
        data = {"content": [{"type": "reasoning", "text": "reason first"}]}
        if inline_field == "content":
            data["content"].append({"type": "text", "text": "inline answer"})
        else:
            data["text"] = "inline answer"
        connection.execute(
            "INSERT INTO session_message VALUES ('m','s','assistant',1,1,?)", (json.dumps(data),)
        )
        connection.execute(
            "CREATE TABLE session_part ("
            "message_id TEXT, session_id TEXT, ordinal INT, type TEXT, data TEXT)"
        )
        connection.execute(
            "INSERT INTO session_part VALUES ('m','s',0,'reasoning',?)",
            ('{"text":"reason first"}',),
        )
        if invalid_text_part:
            connection.execute("INSERT INTO session_part VALUES ('m','s',1,'text','not json')")
    item = next(iter_estate(inventory))
    assert [(message.channel, message.text) for message in item.messages] == [
        ("thinking", "reason first"),
        ("reply", "inline answer"),
    ]
    assert item.extra["body_status"] == ("partial" if invalid_text_part else "full")


def test_limits_and_malformed_lines_preserve_identity_and_report_partial(tmp_path):
    source = jsonl(tmp_path / "native.jsonl", [codex_message("u", "valid")])
    with source.open("a") as handle:
        handle.write("{bad-json\n")
    db = estate(tmp_path, [("codex", "s", source)])
    item = next(iter_estate(db))
    assert item.messages[0].text == "valid"
    assert item.extra["body_status"] == "partial"
    assert any("invalid_json" in f for f in item.extra["findings"])
    limited = next(iter_estate(db, max_source_bytes=3))
    assert limited.extra["body_status"] == "metadata_only"
    assert any("source_too_large" in f for f in limited.extra["findings"])


def test_gzip_source_and_unrelated_native_session_are_checked(tmp_path):
    source = tmp_path / "native.jsonl.gz"
    with gzip.open(source, "wt") as stream:
        stream.write(json.dumps({"type": "session_meta", "payload": {"id": "other"}}) + "\n")
        stream.write(json.dumps(codex_message("u", "wrong session")) + "\n")
    item = next(iter_estate(estate(tmp_path, [("codex", "expected", source)])))
    assert not item.messages
    assert item.extra["body_status"] == "metadata_only"
    assert any("identity_mismatch" in f for f in item.extra["findings"])


def test_antigravity_binary_steps_are_not_invented_as_transcript(tmp_path):
    source = tmp_path / "ag.db"
    with sqlite3.connect(source) as c:
        c.executescript(
            "CREATE TABLE trajectory_meta (trajectory_id TEXT); CREATE TABLE steps (idx INT, step_payload BLOB);"
        )
        c.execute("INSERT INTO trajectory_meta VALUES (?)", ("ag",))
        c.execute("INSERT INTO steps VALUES (?,?)", (1, b"\xff\x00binary"))
    item = next(iter_estate(estate(tmp_path, [("antigravity", "ag", source)])))
    assert not item.messages
    assert item.extra["body_status"] == "metadata_only"
    assert any("unsupported_binary" in finding for finding in item.extra["findings"])


def test_codex_state_database_resolves_native_body_without_false_partial(tmp_path):
    transcript = jsonl(tmp_path / "rollout-s.jsonl", [codex_message("u", "body")])
    source = tmp_path / "state.sqlite"
    with sqlite3.connect(source) as c:
        c.execute("CREATE TABLE threads (id TEXT,rollout_path TEXT)")
        c.execute("INSERT INTO threads VALUES (?,?)", ("s", str(transcript)))
    item = next(iter_estate(estate(tmp_path, [("codex", "s", source)])))
    assert [m.text for m in item.messages] == ["body"]
    assert item.extra["body_status"] == "full"


def test_copilot_sql_turns_and_tools_are_real_body(tmp_path):
    source = tmp_path / "copilot.db"
    with sqlite3.connect(source) as c:
        c.executescript(
            "CREATE TABLE turns (id INT,session_id TEXT,turn_index INT,user_message TEXT,assistant_response TEXT,timestamp TEXT); CREATE TABLE forge_trajectory_events (id INT,session_id TEXT,tool_call_id TEXT,turn_index INT,event_type TEXT,command TEXT,output TEXT,exit_code INT,created_at TEXT);"
        )
        c.execute(
            "INSERT INTO turns VALUES (?,?,?,?,?,?)",
            (1, "s", 0, "question", "answer", "2026-01-01"),
        )
        c.execute(
            "INSERT INTO forge_trajectory_events VALUES (?,?,?,?,?,?,?,?,?)",
            (2, "s", "call", 0, "tool", "echo test", "test", 0, "2026-01-01"),
        )
    item = next(iter_estate(estate(tmp_path, [("copilot", "s", source)])))
    assert [m.role for m in item.messages] == ["user", "assistant", "tool"]
    assert [m.text for m in item.messages[:2]] == ["question", "answer"]


def test_antigravity_cascade_identity_accepts_distinct_trajectory(tmp_path):
    source = tmp_path / "ag.db"
    with sqlite3.connect(source) as c:
        c.executescript(
            "CREATE TABLE trajectory_meta (trajectory_id TEXT,cascade_id TEXT); CREATE TABLE steps (idx INT,step_payload BLOB);"
        )
        c.execute("INSERT INTO trajectory_meta VALUES (?,?)", ("trajectory", "ag"))
        c.execute(
            "INSERT INTO steps VALUES (?,?)", (0, json.dumps({"role": "user", "text": "available"}))
        )
    item = next(iter_estate(estate(tmp_path, [("antigravity", "ag", source)])))
    assert [m.text for m in item.messages] == ["available"]
    assert not any("identity_mismatch" in f for f in item.extra["findings"])


def test_census_cannot_follow_symlink_outside_declared_root(tmp_path):
    allowed = tmp_path / "native"
    allowed.mkdir()
    outside = jsonl(
        tmp_path / "unrelated.jsonl", [{"id": "u", "type": "user", "content": "outside"}]
    )
    (allowed / "session.jsonl").symlink_to(outside)
    census = tmp_path / "census.json"
    census.write_text(
        json.dumps(
            {
                "root_path": str(allowed),
                "sessions": [{"session_id": "s", "relative_path": "session.jsonl"}],
            }
        )
    )
    item = next(iter_estate(estate(tmp_path, [("gemini", "s", census)])))
    assert not item.messages
    assert any("census_path_escape" in f for f in item.extra["findings"])


def test_antigravity_protobuf_leaf_text_keeps_field_path_without_invented_role(tmp_path):
    text = b"Searchable synthetic message"
    nested = bytes([26, len(text)]) + text
    wire = bytes([42, len(nested)]) + nested
    source = tmp_path / "ag.db"
    with sqlite3.connect(source) as c:
        c.executescript(
            "CREATE TABLE trajectory_meta (trajectory_id TEXT,cascade_id TEXT); CREATE TABLE steps (idx INT,step_payload BLOB);"
        )
        c.execute("INSERT INTO trajectory_meta VALUES (?,?)", ("trajectory", "ag"))
        c.execute("INSERT INTO steps VALUES (?,?)", (0, wire))
    item = next(iter_estate(estate(tmp_path, [("antigravity", "ag", source)])))
    assert [m.text for m in item.messages] == [text.decode()]
    assert item.messages[0].role == "system"
    assert item.messages[0].meta["protobuf_field_path"] == "5[0].3[0]"
    assert item.messages[0].meta["semantic_role"] == "unknown"
    assert item.extra["body_status"] == "partial"


def test_antigravity_user_prompt_chunk_keeps_nested_wire_path_without_inventing_role(tmp_path):
    # The person's own prompt rides nested content leaves of the step payload; recovery keeps
    # the full wire path but never invents an authorship it cannot prove (issue #98).
    text = b"<USER_REQUEST>\nAdvance the VLTIMA kernel mapping.\n</USER_REQUEST>"
    nested = bytes([26, len(text)]) + text
    inner = bytes([10, len(nested)]) + nested
    wire = bytes([42, len(inner)]) + inner
    source = tmp_path / "ag.db"
    with sqlite3.connect(source) as c:
        c.executescript(
            "CREATE TABLE trajectory_meta (trajectory_id TEXT,cascade_id TEXT); CREATE TABLE steps (idx INT, step_payload BLOB);"
        )
        c.execute("INSERT INTO trajectory_meta VALUES (?,?)", ("trajectory", "ag"))
        c.execute("INSERT INTO steps VALUES (?,?)", (0, wire))
    item = next(iter_estate(estate(tmp_path, [("antigravity", "ag", source)])))
    assert [m.text for m in item.messages] == [text.decode()]
    assert item.messages[0].role == "system"
    assert item.messages[0].meta["protobuf_field_path"] == "5[0].1[0].3[0]"
    assert item.messages[0].meta["semantic_role"] == "unknown"
    assert item.messages[0].meta["source_encoding"] == "protobuf-wire"
    assert item.extra["body_status"] == "partial"


def test_protobuf_decoder_rejects_truncation_and_bounds_depth():
    assert list(_protobuf_strings(b"\x2a\xff")) == []
    nested = b"\x0a\x04text"
    for _ in range(20):
        nested = bytes([10, len(nested)]) + nested
    assert list(_protobuf_strings(nested)) == []


def test_directory_transcript_symlink_cannot_escape_declared_directory(tmp_path):
    outside = jsonl(
        tmp_path / "outside.jsonl", [{"type": "user.message", "data": {"content": "outside"}}]
    )
    directory = tmp_path / "session"
    directory.mkdir()
    (directory / "events.jsonl").symlink_to(outside)
    item = next(iter_estate(estate(tmp_path, [("copilot", "s", directory)])))
    assert not item.messages
    assert any("directory_source_escape" in f for f in item.extra["findings"])


def test_decompressed_source_limit_is_enforced(tmp_path):
    source = tmp_path / "source.jsonl.gz"
    with gzip.open(source, "wt") as handle:
        handle.write(json.dumps(codex_message("u", "a" * 10000)))
    item = next(iter_estate(estate(tmp_path, [("codex", "s", source)]), max_source_bytes=512))
    assert not item.messages
    assert any("source_too_large" in f for f in item.extra["findings"])


def test_claude_subagent_composite_identity_requires_parent_and_agent(tmp_path):
    source = jsonl(
        tmp_path / "agent-a1.jsonl",
        [
            {
                "sessionId": "parent",
                "agentId": "a1",
                "isSidechain": True,
                "type": "user",
                "uuid": "u",
                "message": {"role": "user", "content": "child"},
            }
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("claude", "parent/agent/a1", source)])))
    assert [m.text for m in item.messages] == ["child"]
    assert item.source_id == "parent/agent/a1"
    assert item.extra["parent_session_id"] == "parent"
    assert item.extra["body_status"] == "full"
    assert item.extra["source_observations"][0]["native_identity"]["agent_id"] == "a1"


def test_claude_subagent_rejects_same_parent_with_wrong_agent(tmp_path):
    source = jsonl(
        tmp_path / "agent-a1.jsonl",
        [
            {
                "sessionId": "parent",
                "agentId": "other",
                "isSidechain": True,
                "type": "user",
                "uuid": "u",
                "message": {"role": "user", "content": "wrong"},
            }
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("claude", "parent/agent/a1", source)])))
    assert not item.messages
    assert item.extra["body_status"] == "metadata_only"
    assert any("identity_mismatch" in f for f in item.extra["findings"])


def test_codex_fork_accepts_only_explicitly_declared_ancestor_headers(tmp_path):
    source = jsonl(
        tmp_path / "rollout-child.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "child",
                    "session_id": "parent",
                    "forked_from_id": "parent",
                    "parent_thread_id": "parent",
                    "subagent_history_start_ordinal": 15,
                },
            },
            {"type": "session_meta", "payload": {"id": "parent", "forked_from_id": "grandparent"}},
            {"type": "session_meta", "payload": {"id": "grandparent"}},
            codex_message("inherited", "parent context"),
            codex_message("child-message", "child response", "assistant"),
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("codex", "child", source)])))
    assert [m.text for m in item.messages] == ["parent context", "child response"]
    assert item.source_id == "child"
    assert item.extra["parent_session_id"] == "parent"
    assert item.extra["body_status"] == "full"
    identity = item.extra["source_observations"][0]["native_identity"]
    assert identity["primary_id"] == "child"
    assert identity["inherited_ids"] == ["grandparent", "parent"]


def test_codex_fork_rejects_unrelated_header_even_with_matching_primary(tmp_path):
    source = jsonl(
        tmp_path / "rollout-child.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "child", "forked_from_id": "parent"}},
            {"type": "session_meta", "payload": {"id": "unrelated"}},
            codex_message("wrong", "do not attach"),
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("codex", "child", source)])))
    assert not item.messages
    assert any("identity_mismatch" in f for f in item.extra["findings"])


def test_codex_later_matching_header_cannot_override_wrong_primary(tmp_path):
    source = jsonl(
        tmp_path / "rollout-child.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "other"}},
            {"type": "session_meta", "payload": {"id": "child", "forked_from_id": "other"}},
            codex_message("wrong", "do not attach"),
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("codex", "child", source)])))
    assert not item.messages
    assert any("identity_mismatch" in f for f in item.extra["findings"])


def _ag_fixture(
    tmp_path,
    *,
    db_max=2,
    db_payload=b"\x0a\x06answer",
    summary_count=3,
    truncated=False,
    gap=False,
    shorter_copy=False,
    last_step=None,
):
    root = tmp_path / "ag"
    transcript = root / "brain" / "sid" / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hello"},
        {"step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "parent"},
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": "answer",
            "thinking": "reasoning",
            "tool_calls": [{"name": "test"}],
            "truncated_fields": ["content"] if truncated else [],
        },
    ]
    if last_step is not None:
        records[-1].update(last_step)
    if gap:
        records.pop(1)
    raw = b"".join((json.dumps(r) + "\n").encode() for r in records)
    transcript.write_bytes(raw)
    chunks = transcript.parent / "chunks" / "transcript_full"
    chunks.mkdir(parents=True)
    (chunks / "00000000.jsonl").write_bytes(raw[:17])
    (chunks / "00000001.jsonl").write_bytes(raw[17:])
    db = root / "conversations" / "sid.db"
    db.parent.mkdir()
    with sqlite3.connect(db) as connection:
        connection.executescript(
            "CREATE TABLE trajectory_meta (cascade_id TEXT);"
            "INSERT INTO trajectory_meta VALUES ('sid');"
            "CREATE TABLE steps (idx INTEGER, step_payload BLOB);"
        )
        connection.execute("INSERT INTO steps VALUES (?, ?)", (db_max, db_payload))
    summary = root / "conversation_summaries.db"
    with sqlite3.connect(summary) as connection:
        connection.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, "
            "preview TEXT, step_count INTEGER, last_modified_time TEXT, "
            "parent_conversation_id TEXT)"
        )
        connection.execute(
            "INSERT INTO conversation_summaries VALUES ('sid', '', '', ?, '', NULL)",
            (summary_count,),
        )
    observations = [
        ("antigravity", str(transcript), "transcript", "sid"),
        ("antigravity", str(summary), "summary", "sid"),
    ]
    if shorter_copy:
        copy = tmp_path / "z-copy" / transcript.relative_to(root)
        copy.parent.mkdir(parents=True)
        jsonl(copy, records[:1])
        observations.append(("antigravity", str(copy), "transcript", "sid"))
    return next(iter_estate(estate(tmp_path, [("antigravity", "sid", db)], observations)))


@pytest.mark.parametrize("shorter_copy", [False, True])
def test_antigravity_chunk_bytes_roles_and_covered_mirrors(tmp_path, shorter_copy):
    item = _ag_fixture(tmp_path, shorter_copy=shorter_copy)
    assert item.extra["body_status"] == "full"
    assert [(m.role, m.channel, m.text) for m in item.messages[:4]] == [
        ("user", "typed", "hello"),
        ("system", "system", "parent"),
        ("assistant", "reply", "answer"),
        ("assistant", "thinking", "reasoning"),
    ]
    assert len(item.messages) == 5
    assert item.messages[4].role == "tool"
    assert {o.get("mirror_coverage") for o in item.extra["source_observations"]} == {
        "transcript_text",
        "transcript_steps",
        None,
    }


@pytest.mark.parametrize(
    ("idx", "payload", "last_step", "text", "finding"),
    [
        (
            2,
            '{"role":"assistant","content":"database only"}',
            None,
            "database only",
            "uncovered_database_step",
        ),
        (2, b"\x0a\x04text", None, "text", "protobuf_text_recovered_without_schema"),
        (3, '{"role":"assistant","content":"answer"}', None, "answer", "uncovered_database_step"),
        (
            None,
            '{"role":"assistant","content":"answer"}',
            None,
            "answer",
            "invalid_database_step_index",
        ),
        (
            -1,
            '{"role":"assistant","content":"answer"}',
            None,
            "answer",
            "invalid_database_step_index",
        ),
        (
            2,
            '{"role":"assistant","content":"database only"}',
            {"content": "", "thinking": None, "tool_calls": []},
            "database only",
            "uncovered_database_step",
        ),
    ],
)
def test_antigravity_keeps_uncovered_database_text(
    tmp_path, idx, payload, last_step, text, finding
):
    item = _ag_fixture(tmp_path, db_max=idx, db_payload=payload, last_step=last_step)
    assert item.extra["body_status"] == "partial"
    message = next(
        m
        for m in item.messages
        if m.meta["source_locations"][0]["source_locator"].split("#")[-1].startswith("steps/")
    )
    assert message.text == text
    assert any(entry.startswith(finding + ":") for entry in item.extra["findings"])


@pytest.mark.parametrize(
    "payload",
    [
        '{"role":"assistant","content":["first block","second block"]}',
        b"\x0a\x0bfirst block\x12\x0csecond block",
    ],
)
def test_antigravity_recovers_middle_database_step_in_order(tmp_path, payload):
    item = _ag_fixture(tmp_path, gap=True, db_max=1, db_payload=payload)
    assert item.extra["body_status"] == "partial"
    assert [m.text for m in item.messages[:5]] == [
        "hello",
        "first block",
        "second block",
        "answer",
        "reasoning",
    ]


def _wire_text(field: int, value: bytes) -> bytes:
    return bytes((field << 3 | 2, len(value))) + value


@pytest.mark.parametrize(
    "opaque",
    [
        "price five".encode(),
        b"\x1b[31merror",
        "👨‍👩".encode(),
        "\ufeffbody".encode(),
        "wide　space".encode(),
        b"null\x00byte",
        b"form\x0cfeed",
        b"not utf-8\xff",
        _wire_text(1, b"answer"),
        b"\x08\x01",  # valid scalar wire framing
        None,  # exercise the recursion bound
    ],
)
def test_antigravity_matching_protobuf_leaf_cannot_hide_opaque_sibling(tmp_path, opaque):
    if opaque is None:
        opaque = b"unknown"
        for _ in range(17):
            opaque = _wire_text(1, opaque)
    item = _ag_fixture(tmp_path, db_payload=_wire_text(1, b"answer") + _wire_text(2, opaque))
    assert item.extra["body_status"] == "partial"
    assert any(
        f.startswith("protobuf_text_recovered_without_schema:") for f in item.extra["findings"]
    )
    assert any(m.meta.get("source_encoding") == "protobuf-wire" for m in item.messages)


@pytest.mark.parametrize("role", ["assistant", "user"])
def test_antigravity_json_mirror_requires_matching_role_and_channel(tmp_path, role):
    item = _ag_fixture(tmp_path, db_payload=json.dumps({"role": role, "content": "answer"}))
    channels = {(m.role, m.channel) for m in item.messages if m.text == "answer"}
    if role == "user":
        assert item.extra["body_status"] == "partial"
        assert channels == {("assistant", "reply"), ("user", "typed")}
    else:
        assert item.extra["body_status"] == "full"
        assert channels == {("assistant", "reply")}
        assert [m.text for m in item.messages].count("answer") == 1


@pytest.mark.parametrize(
    ("database_order", "folds"),
    [
        (["alpha", "middle", "omega"], True),
        (["alpha", "omega"], True),
        (["omega", "middle", "alpha"], False),
    ],
    ids=["identical", "ordered-subset", "reordered"],
)
def test_antigravity_json_mirror_requires_ordered_blocks(tmp_path, database_order, folds):
    transcript_order = ["alpha", "middle", "omega"]
    item = _ag_fixture(
        tmp_path,
        db_payload=json.dumps({"role": "assistant", "content": database_order}),
        last_step={"content": transcript_order, "thinking": "", "tool_calls": []},
    )
    texts = [m.text for m in item.messages[2:]]
    if folds:
        assert item.extra["body_status"] == "full"
        assert texts == transcript_order
    else:
        assert item.extra["body_status"] == "partial"
        assert any(f.startswith("uncovered_database_step:") for f in item.extra["findings"])
        assert texts == transcript_order + database_order


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("content", ["answer", {"unsupported": "additional output"}]),
        ("thinking", {"opaque": "reasoning"}),
        ("content", {"text": "answer", "content": "another block"}),
        ("content", {"text": "answer", "parts": [{"text": "another block"}]}),
        ("content", {"parts": ["answer"], "content": "another block"}),
        ("content", ["answer", {"type": "thinking", "content": "another block"}]),
        ("thinking", [{"text": "reasoning", "content": "another block"}]),
    ],
)
def test_antigravity_unrecognized_shapes_are_partial(tmp_path, field, value):
    item = _ag_fixture(tmp_path, last_step={field: value})
    assert item.extra["body_status"] == "partial"
    assert any(f.startswith(f"unsupported_transcript_{field}:") for f in item.extra["findings"])
    assert any(m.text == "answer" for m in item.messages)


@pytest.mark.parametrize("tool_key", ["functionCall", "functionResponse"])
@pytest.mark.parametrize("field", ["thinking", "content"])
def test_antigravity_reasoning_with_tool_field_is_partial(tmp_path, tool_key, field):
    tool = {tool_key: {"name": "example"}}
    mixed = {"text": "reasoning", **tool}
    last_step = (
        {"thinking": [mixed], "content": ["answer", tool]}
        if field == "thinking"
        else {"content": ["answer", {"type": "reasoning", **mixed}, tool], "thinking": None}
    )
    item = _ag_fixture(tmp_path, last_step=last_step)
    assert item.extra["body_status"] == "partial"
    assert any(f.startswith(f"unsupported_transcript_{field}:") for f in item.extra["findings"])
    assert any(m.channel == "thinking" and m.text == "reasoning" for m in item.messages)
    assert any(
        m.channel == "tool" and m.text == json.dumps(tool, sort_keys=True) for m in item.messages
    )


@pytest.mark.parametrize("chunk_failure", ["unreadable", "fifo", "symlink_loop"])
def test_antigravity_chunk_failure_keeps_main_text(tmp_path, monkeypatch, chunk_failure):
    transcript = tmp_path / "brain" / "sid" / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    jsonl(transcript, [{"step_index": 0, "type": "PLANNER_RESPONSE", "content": "answer"}])
    chunks = transcript.parent / "chunks" / "transcript_full"
    chunks.mkdir(parents=True)
    if chunk_failure == "fifo":
        os.mkfifo(chunks / "00000000.jsonl")
        finding = "transcript_chunk_not_regular_file"
    elif chunk_failure == "symlink_loop":
        (chunks / "00000000.jsonl").symlink_to("00000000.jsonl")
        finding = "transcript_chunk_unreadable"
    else:
        original = Path.iterdir

        def iterdir(path):
            if path == chunks:
                raise PermissionError("synthetic access denial")
            return original(path)

        monkeypatch.setattr(Path, "iterdir", iterdir)
        finding = "transcript_chunk_directory_unreadable"

    item = next(iter_estate(estate(tmp_path, [("antigravity", "sid", transcript)])))
    assert item.extra["body_status"] == "partial"
    assert [m.text for m in item.messages] == ["answer"]
    assert any(f.startswith(finding + ":") for f in item.extra["findings"])


@pytest.mark.parametrize("legacy_reader", ["library-native@1.1.5", "library-native@1.1.6"])
def test_antigravity_corrected_partial_replaces_legacy_false_full(tmp_path, legacy_reader):
    db_payload = (
        '{"role":"assistant","content":"database only"}'
        if legacy_reader == "library-native@1.1.5"
        else '{"role":"user","content":"answer"}'
    )
    fixed = _ag_fixture(tmp_path, db_payload=db_payload)
    legacy = deepcopy(fixed)
    legacy.provenance["reader"] = legacy_reader
    legacy.extra.update(body_status="full", findings=[])
    removed = legacy.messages.pop()
    for source in legacy.extra["source_observations"]:
        if source["source_path"].endswith(".db"):
            source["mirror_coverage"] = (
                "transcript_steps" if legacy_reader == "library-native@1.1.5" else "transcript_text"
            )
    with Library.create(tmp_path / "library.sqlite") as library:
        first = library.put(legacy)
        shorter = deepcopy(fixed)
        shorter.messages.pop(0)
        assert library.put(shorter, reconcile=True)["disposition"] == "lower_body_coverage"
        library.put(fixed, observation_only=True)
        second = library.put(fixed, reconcile=True)
        assert second["changed"]
        assert (
            next(
                snap
                for snap in library.snapshots(first["uid"])
                if snap["digest"] == second["digest"]
            )["disposition"]
            == "accepted_revision"
        )
        current = library.record(first["uid"])
        assert current["extra"]["body_status"] == "partial"
        assert current["messages"][-1]["text"] == removed.text
        assert current["messages"][-1]["role"] == removed.role
        assert not library.put(fixed, reconcile=True)["changed"]


def test_antigravity_new_reader_corrects_false_full_even_without_new_messages(tmp_path):
    fixed = _ag_fixture(tmp_path, last_step={"thinking": {"content": "unknown"}})
    legacy = deepcopy(fixed)
    legacy.provenance["reader"] = "library-native@1.1.6"
    legacy.extra.update(body_status="full", findings=[])
    with Library.create(tmp_path / "library.sqlite") as library:
        library.put(legacy)
        assert library.put(fixed, reconcile=True)["changed"]
        assert library.record(fixed.uid)["extra"]["body_status"] == "partial"


@pytest.mark.parametrize(
    "kwargs", [{"db_max": 3}, {"summary_count": 4}, {"truncated": True}, {"gap": True}]
)
def test_antigravity_incomplete_evidence_stays_partial(tmp_path, kwargs):
    item = _ag_fixture(tmp_path, **kwargs)
    assert item.extra["body_status"] == "partial"
    if kwargs.get("truncated"):
        assert any(x.startswith("transcript_truncated_fields:") for x in item.extra["findings"])
    if kwargs.get("gap"):
        assert any(x.startswith("transcript_missing_steps:") for x in item.extra["findings"])


def test_antigravity_joined_chunks_extend_main_and_preserve_generic_output(tmp_path):
    transcript = tmp_path / "brain" / "sid" / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    first = (
        json.dumps(
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "q"}
        )
        + "\n"
    )
    second = (
        json.dumps({"step_index": 1, "type": "GENERIC", "source": "MODEL", "content": "result"})
        + "\n"
    )
    transcript.write_text(first)
    chunks = transcript.parent / "chunks" / "transcript_full"
    chunks.mkdir(parents=True)
    data = (first + second).encode()
    (chunks / "00000000.jsonl").write_bytes(data[:11])
    (chunks / "00000001.jsonl").write_bytes(data[11:])
    item = next(iter_estate(estate(tmp_path, [("antigravity", "sid", transcript)])))
    assert item.extra["body_status"] == "full"
    assert [(m.role, m.text) for m in item.messages] == [("user", "q"), ("tool", "result")]
    assert item.extra["source_observations"][0]["hash_scope"] == "ordered-chunk-bytes"
    (chunks / "00000000.jsonl").write_bytes(b"different")
    (tmp_path / "estate.sqlite").unlink()
    item = next(iter_estate(estate(tmp_path, [("antigravity", "sid", transcript)])))
    assert item.extra["body_status"] == "partial"
    assert any(x.startswith("transcript_chunk_mismatch:") for x in item.extra["findings"])


def test_antigravity_duplicate_steps_and_chunk_gaps_are_partial(tmp_path):
    transcript = tmp_path / "brain" / "sid" / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    row = {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "q"}
    raw = ((json.dumps(row) + "\n") * 2).encode()
    transcript.write_bytes(raw)
    chunks = transcript.parent / "chunks" / "transcript_full"
    chunks.mkdir(parents=True)
    (chunks / "00000000.jsonl").write_bytes(raw[:10])
    (chunks / "00000002.jsonl").write_bytes(raw[10:])
    item = next(iter_estate(estate(tmp_path, [("antigravity", "sid", transcript)])))
    assert item.extra["body_status"] == "partial"
    assert {x.split(":", 1)[0] for x in item.extra["findings"]} >= {
        "transcript_duplicate_step",
        "transcript_chunk_sequence",
    }


def test_antigravity_unsupported_origin_and_type_are_not_full(tmp_path):
    transcript = tmp_path / "brain" / "sid" / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    jsonl(
        transcript,
        [
            {"step_index": 0, "type": "USER_INPUT", "source": "SYSTEM", "content": "parent"},
            {"step_index": 1, "type": "FUTURE_STEP", "source": "MODEL", "content": "unknown"},
        ],
    )
    item = next(iter_estate(estate(tmp_path, [("antigravity", "sid", transcript)])))
    assert item.extra["body_status"] == "partial"
    assert all(m.role == "system" for m in item.messages)
    assert {x.split(":", 1)[0] for x in item.extra["findings"]} >= {
        "unrecognized_user_origin",
        "unsupported_transcript_step_type",
    }


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is not installed")
@pytest.mark.parametrize("escapes", [False, True])
def test_codex_compressed_rollout_fallback_stays_inside_its_root(tmp_path, escapes):
    home = tmp_path / "home"
    home.mkdir()
    plain = jsonl(tmp_path / "saved.jsonl", [codex_message("u", "body")])
    saved = (tmp_path if escapes else home) / "saved.jsonl.zst"
    subprocess.run(["zstd", "-q", str(plain), "-o", str(saved)], check=True)
    (home / "rollout-s.jsonl.zst").symlink_to(saved)
    source = home / "state.sqlite"
    with sqlite3.connect(source) as c:
        c.execute("CREATE TABLE threads (id TEXT,rollout_path TEXT)")
        c.execute("INSERT INTO threads VALUES (?,?)", ("s", str(home / "rollout-s.jsonl")))
    item = next(iter_estate(estate(tmp_path, [("codex", "s", source)])))
    assert [m.text for m in item.messages] == ([] if escapes else ["body"])
    assert any(f.startswith("native_path_escape") for f in item.extra["findings"]) is escapes

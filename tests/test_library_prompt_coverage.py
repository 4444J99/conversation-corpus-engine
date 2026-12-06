import hashlib
import json
from datetime import date
from subprocess import TimeoutExpired

import pytest

from conversation_corpus_engine.archive_model import Conversation, Message
from conversation_corpus_engine.library_prompt_coverage import reconcile_codex_prompts
from conversation_corpus_engine.library_store import Library

SESSION = "00000000-0000-4000-8000-000000000001"
STAMP = "2025-05-01T00:01:00Z"


def occurrence(text, **fields):
    return {
        "provider": "codex",
        "session_ref": f"rollout-2025-05-01T00-00-01-{SESSION}.jsonl",
        "timestamp": STAMP,
        "content_sha1": hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest(),
        **fields,
    }


def test_reconcile_occurrences_with_current_typed_turns(tmp_path):
    snapshot = tmp_path / "snapshot.json"
    rows = [
        occurrence("question", timestamp="2025-04-30T20:01:00.123-04:00"),
        occurrence("question"),  # Only one matching turn exists.
        occurrence("answer"),
        occurrence("later", session_ref="00000000-0000-4000-8000-000000000002"),
        occurrence("old", timestamp="2025-04-30T23:59:59Z"),
        occurrence("elsewhere", provider="other"),
        occurrence("unknown", session_ref="invalid"),
        occurrence("undated", timestamp=""),
        occurrence("on a branch", session_ref=f"codex-{SESSION}"),
    ]
    rows[0]["content_sha1"] = rows[0]["content_sha1"].upper()
    snapshot.write_text(json.dumps({"occurrences": rows}))
    with Library.create(tmp_path / "library.sqlite") as library:
        record = Conversation(
            provider="codex",
            source_id=SESSION,
            title="Example",
            messages=[
                Message(
                    "user", "question appended material", ts=STAMP, typed_chars=8, channel="typed"
                ),
                Message("assistant", "answer", ts=STAMP, channel="reply"),
            ],
            extra={
                "alternate_messages": [
                    Message("user", "on a branch", ts=STAMP, channel="typed").to_dict()
                ]
            },
        )
        library.put(record)
        result = reconcile_codex_prompts(library, snapshot, date(2025, 5, 1))
    assert result["counts"] == {
        "matched": 2,
        "no_exact_turn": 2,
        "session_missing": 1,
        "unresolved_input": 2,
    }
    assert result["snapshot_sha256"] == hashlib.sha256(snapshot.read_bytes()).hexdigest()
    assert result["older_occurrences"] == 1
    assert [r["occurrence"] for r in result["occurrences"]] == [0, 1, 2, 3, 6, 7, 8]
    assert result["occurrences"][0]["read"] == {
        "uid": record.uid,
        "version": "1.0.0",
        "sequence": "main",
        "message": 0,
    }
    assert result["occurrences"][-1]["read"]["sequence"] == "alternate"
    assert "question" not in json.dumps(result)


@pytest.mark.parametrize("bad", [[], {"occurrences": None}, {"occurrences": [{}]}])
def test_invalid_snapshot_refused(tmp_path, bad):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(bad))
    with Library.create(tmp_path / "library.sqlite") as library, pytest.raises(ValueError):
        reconcile_codex_prompts(library, snapshot, date(2025, 5, 1))


def test_native_prompt_locator_preserves_coverage_and_verifies_exact_response(
    tmp_path, monkeypatch
):
    snapshot = tmp_path / "snapshot.json"
    stamp = "2025-05-01T00:01:00.123Z"
    rows = [
        occurrence("question\nfollow-up", timestamp="2025-04-30T20:01:00.123-04:00"),
        occurrence("question\nfollow-up", timestamp="2025-05-01T00:01:00.124Z"),
        occurrence("assistant answer", timestamp=stamp),
        occurrence("already in library"),
        occurrence("event mirror", timestamp=stamp),
    ]
    snapshot.write_text(json.dumps({"occurrences": rows}))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    source = sessions / rows[0]["session_ref"]
    parent = "00000000-0000-4000-8000-000000000002"
    header = {"type": "session_meta", "payload": {"id": SESSION, "parent_session_id": parent}}
    inherited = {"type": "session_meta", "payload": {"id": parent}}
    response = {
        "timestamp": stamp,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": " question"},
                {"type": "input_image", "text": "ignored"},
                {"type": "input_text", "text": "follow-up "},
            ],
        },
    }
    answer = {
        **response,
        "payload": {"type": "message", "role": "assistant", "content": "assistant answer"},
    }
    mirror = {
        "timestamp": stamp,
        "type": "event_msg",
        "payload": {"type": "user_message", "message": "event mirror"},
    }
    lines = [json.dumps(event).encode() for event in (header, inherited, response, answer, mirror)]
    lines[2] += b" "  # Hash the source bytes, without reserializing the event.
    source.write_bytes(b"\r\n".join(lines) + b"\r\n")
    monkeypatch.setattr(
        "conversation_corpus_engine.library_codex_native_prompts.MAX_COMPRESSED_SOURCE_BYTES", 1
    )
    monkeypatch.setattr(
        "conversation_corpus_engine.library_codex_native_prompts.MAX_LINE_BYTES",
        max(map(len, lines)) + len(b"\r\n"),
    )
    outside = tmp_path / "elsewhere" / source.name
    outside.parent.mkdir()
    outside.write_bytes(source.read_bytes())
    nested = sessions / "ignored"
    nested.symlink_to(outside.parent, target_is_directory=True)
    with Library.create(tmp_path / "library.sqlite") as library:
        library.put(
            Conversation(
                provider="codex",
                source_id=SESSION,
                title="Example",
                messages=[Message("user", "already in library", ts=STAMP, channel="typed")],
            )
        )
        baseline = reconcile_codex_prompts(library, snapshot, date(2025, 5, 1))
        report = reconcile_codex_prompts(
            library, snapshot, date(2025, 5, 1), native_roots=[sessions, sessions]
        )
    assert report["counts"] == baseline["counts"]
    assert report["native_counts"] == {"located": 1, "no_exact_turn": 3}
    assert report["occurrences"][0]["native_read"] == {
        "path": str(source.resolve()),
        "line": 3,
        "line_sha256": hashlib.sha256(lines[2]).hexdigest(),
    }
    assert report["occurrences"][3] == baseline["occurrences"][3]
    assert b"follow-up" not in json.dumps(report).encode()


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("no_source", "source_missing"),
        ("wrong_session", "source_unverified"),
        ("unrelated_header", "source_unverified"),
        ("oversized_line", "source_unverified"),
        ("compressed_timeout", "source_unverified"),
        ("duplicate_lines", "ambiguous"),
        ("duplicate_occurrences", "ambiguous"),
    ],
)
def test_native_prompt_locator_leaves_unverified_coordinates_unset(
    tmp_path, monkeypatch, case, status
):
    snapshot = tmp_path / "snapshot.json"
    row = occurrence("question")
    rows = [row, row] if case == "duplicate_occurrences" else [row]
    snapshot.write_text(json.dumps({"occurrences": rows}))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    if case != "no_source":
        header = {
            "type": "session_meta",
            "payload": {"id": "other" if case == "wrong_session" else SESSION},
        }
        turn = {
            "type": "response_item",
            "timestamp": STAMP,
            "payload": {"type": "message", "role": "user", "content": "question"},
        }
        events = [header, turn, turn] if case == "duplicate_lines" else [header, turn]
        if case == "unrelated_header":
            events.append({"type": "session_meta", "payload": {"id": "unrelated"}})
        source = sessions / row["session_ref"]
        lines = "\n".join(map(json.dumps, events)) + "\n"
        if case == "oversized_line":
            monkeypatch.setattr(
                "conversation_corpus_engine.library_codex_native_prompts.MAX_LINE_BYTES", 256
            )
            lines += " " * 256 + "\n"
        elif case == "compressed_timeout":

            def timeout(*_):
                raise TimeoutExpired("zstd", 2)

            monkeypatch.setattr(
                "conversation_corpus_engine.library_codex_native_prompts.read_native_source_bytes",
                timeout,
            )
            source = source.with_suffix(".jsonl.zst")
        source.write_text(lines)
    with Library.create(tmp_path / "library.sqlite") as library:
        report = reconcile_codex_prompts(
            library, snapshot, date(2025, 5, 1), native_roots=[sessions]
        )
    assert report["native_counts"] == {status: len(rows)}
    assert all("native_read" not in row for row in report["occurrences"])

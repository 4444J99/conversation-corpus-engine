import json

from conversation_corpus_engine.archive_model import SCHEMA, write_jsonl_atomic
from conversation_corpus_engine.cli import build_parser
from conversation_corpus_engine.library_commands import handle_library


def _message(id_, text, timestamp, from_me):
    return {
        "id": id_,
        "role": "user",
        "text": text,
        "ts": timestamp,
        "meta": {"from_me": from_me, "sender": "Example sender"},
    }


def _capture(tmp_path):
    path = tmp_path / "provider-imessage" / "collection-imessage-conversations.jsonl"
    first = _message("first", "Straße corner", "2025-02-01T12:00:00Z", True)
    second = _message("second", "Corner on the Straße", "2025-02-02T12:00:00Z", False)
    unknown = _message("unknown", "Street corner", "2025-02-03T12:00:00Z", None)
    rows = [
        {
            "schema": SCHEMA,
            "provider": "imessage",
            "uid": "record-one",
            "title": "Example chat",
            "messages": [first, unknown],
        },
        {
            "schema": SCHEMA,
            "provider": "imessage",
            "uid": "record-two",
            "title": "Second chat",
            "messages": [second],
        },
    ]
    write_jsonl_atomic(path, rows)
    return path, rows


def _command(root, *argv):
    args = build_parser().parse_args(["library", "messages", *argv, "--capture-root", str(root)])
    return handle_library(args)


def test_search_and_read_reopen_exact_message_after_other_messages_are_inserted(tmp_path, capsys):
    path, rows = _capture(tmp_path)
    assert _command(tmp_path, "search", "STRASSE corner", "--limit", "1") == 0
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert [(hit["uid"], hit["message_id"], hit["from_me"]) for hit in hits] == [
        ("record-two", "second", False)
    ]
    rows[1]["messages"].insert(0, _message("inserted", "A new entry", "", True))
    write_jsonl_atomic(path, rows)
    before = path.read_bytes()
    assert _command(tmp_path, "read", "record-two", "second", "--limit", "6") == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["text"], result["next_offset"], result["from_me"]) == ("Corner", 6, False)
    assert _command(tmp_path, "read", "record-two", "second", "--offset", "6") == 0
    assert json.loads(capsys.readouterr().out)["text"] == " on the Straße"
    assert path.read_bytes() == before


def test_search_only_uses_explicit_sender_evidence_and_requires_a_query(tmp_path, capsys):
    _capture(tmp_path)
    for who, message_id in (("me", "first"), ("others", "second")):
        assert _command(tmp_path, "search", "corner", "--who", who) == 0
        hits = json.loads(capsys.readouterr().out)["hits"]
        assert [hit["message_id"] for hit in hits] == [message_id]
    assert _command(tmp_path, "search", "corner") == 0
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert [hit["from_me"] for hit in hits] == [None, False, True]
    assert _command(tmp_path, "search", "corner", "--limit", "101") == 2
    assert "limit" in capsys.readouterr().err
    assert _command(tmp_path, "search", " ") == 2
    assert "query" in capsys.readouterr().err
    assert _command(tmp_path, "read", "record-one", "second") == 2
    assert "message not found" in capsys.readouterr().err


def test_missing_capture_fails_without_creating_anything(tmp_path, capsys):
    missing = tmp_path / "missing"
    assert _command(missing, "search", "example") == 2
    assert "capture unavailable" in capsys.readouterr().err
    assert not missing.exists()

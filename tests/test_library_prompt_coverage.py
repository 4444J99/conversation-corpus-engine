import hashlib
import json
from datetime import date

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

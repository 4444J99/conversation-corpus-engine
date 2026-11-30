"""Tests for deterministic library Zettel extraction (`cce library extract-zettels`).

Synthetic conversations and invented text only.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from conversation_corpus_engine import library_commands
from conversation_corpus_engine.archive_model import Conversation, Message
from conversation_corpus_engine.attributed_knowledge import ZETTEL_SCHEMA
from conversation_corpus_engine.cli import build_parser
from conversation_corpus_engine.library_commands import handle_library
from conversation_corpus_engine.library_store import Library
from conversation_corpus_engine.library_zettel_extract import extract_library_zettels
from conversation_corpus_engine.library_zettel_notes import export_zettel_notes, lint_note


def _seed_library(tmp_path: Path) -> tuple[Library, Path]:
    store = tmp_path / "store"
    store.mkdir()
    library = Library.create(tmp_path / "library.sqlite")
    library.put(
        Conversation(
            provider="applenotes",
            source_id="harbour-note",
            kind="note",
            title="Harbour Logbook Habits",
            created="2026-04-02T09:00:00+00:00",
            updated="2026-04-03T10:00:00+00:00",
            extra={"wing": "authored", "lane": "notes"},
            messages=[
                Message(
                    id="note-1",
                    role="user",
                    channel="typed",
                    ts="2026-04-02T09:00:00+00:00",
                    text=(
                        "Keep one notebook beside the harbour gate for nightly oil checks.\n\n"
                        '"unclosed quote line should be skipped cleanly.\n\n'
                        "Tiny.\n"
                    ),
                )
            ],
        )
    )
    chat_prompt = "Record each dusk lantern reading before checking the brass seal carefully."
    library.put(
        Conversation(
            provider="chatgpt",
            source_id="lantern-chat",
            kind="chat",
            title="Lantern Seal Maintenance",
            created="2026-04-04T08:00:00+00:00",
            updated="2026-04-05T12:00:00+00:00",
            extra={"wing": "ai", "lane": "conversations"},
            messages=[
                Message(
                    id="chat-0",
                    role="user",
                    channel="typed",
                    typed_chars=len(chat_prompt),
                    ts="2026-04-04T08:00:00+00:00",
                    text=chat_prompt,
                ),
                Message(
                    id="chat-1",
                    role="assistant",
                    channel="reply",
                    ts="2026-04-04T08:01:00+00:00",
                    text=(
                        "<system-reminder>Internal prompt text that must stay out.</system-reminder>\n"
                        "Clean the brass chimney sleeve weekly so soot never clouds the glass.\n"
                        "```sh\n"
                        "echo skip code fence lines from zettel extraction\n"
                        "```\n"
                    ),
                ),
            ],
        )
    )
    library.put(
        Conversation(
            provider="chatgpt",
            source_id="excluded-chat",
            kind="chat",
            title="Private Topic Notes",
            created="2026-04-06T08:00:00+00:00",
            updated="2026-04-06T09:00:00+00:00",
            extra={"wing": "ai", "lane": "conversations"},
            messages=[
                Message(
                    id="excl-0",
                    role="user",
                    channel="typed",
                    typed_chars=80,
                    ts="2026-04-06T08:00:00+00:00",
                    text="This sentence mentions lavender specifically and should be filtered cleanly.",
                )
            ],
        )
    )
    return library, store


def test_extract_library_zettels_derives_human_and_agent_notes(tmp_path: Path) -> None:
    library, store = _seed_library(tmp_path)
    try:
        envelope = extract_library_zettels(
            library,
            limit=10,
            per_record=2,
            exclude_terms=["lavender", "private topic"],
        )
        assert envelope["schema"] == ZETTEL_SCHEMA
        zettels = envelope["zettels"]
        assert len(zettels) == 3
        titles = {item["title"] for item in zettels}
        assert "lavender" not in " ".join(titles).lower()

        out = tmp_path / "zettel-vault"
        receipt = export_zettel_notes(library, zettels, out, store_root=store)
        assert receipt["written"] == 3
        authorships = {entry["authorship"] for entry in receipt["notes"]}
        assert authorships == {"human", "agent"}
        for md in (out / "notes" / "zettel").glob("*.md"):
            report = lint_note(md.read_text(encoding="utf-8"))
            assert report["errors"] == []
            assert report["warnings"] == []
    finally:
        library.close()


def test_extract_zettels_cli_is_idempotent_and_validates_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    library, store = _seed_library(tmp_path)
    monkeypatch.setattr(
        library_commands,
        "open_library",
        lambda _root: (store, Library(tmp_path / "library.sqlite")),
    )
    out = tmp_path / "zettel-out"
    env_out = tmp_path / "zettel-envelope.json"
    argv = [
        "library",
        "extract-zettels",
        "--store-root",
        str(store),
        "--out",
        str(out),
        "--envelope-out",
        str(env_out),
        "--limit",
        "10",
        "--exclude-term",
        "lavender",
        "--exclude-term",
        "private topic",
    ]
    try:
        first = handle_library(build_parser().parse_args(argv))
        assert first == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["schema"] == "cce.zettel-extract-receipt.v1"
        assert payload["extracted"] == 3
        assert payload["notes_receipt"]["written"] == 3
        assert env_out.is_file()

        second = handle_library(build_parser().parse_args(argv))
        assert second == 0
        rerun = json.loads(capsys.readouterr().out)
        assert rerun["notes_receipt"]["written"] == 0
        assert rerun["notes_receipt"]["unchanged"] == 3

        bad_cap = handle_library(
            build_parser().parse_args(
                [
                    "library",
                    "extract-zettels",
                    "--store-root",
                    str(store),
                    "--out",
                    str(out),
                    "--limit",
                    "1001",
                ]
            )
        )
        assert bad_cap == 2
        capsys.readouterr()
    finally:
        library.close()


def test_extract_zettels_refuses_git_visible_destination_before_reading_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("library was opened before private destination was authorized")

    monkeypatch.setattr(library_commands, "open_library", forbidden)
    code = handle_library(
        build_parser().parse_args(
            [
                "library",
                "extract-zettels",
                "--store-root",
                str(tmp_path / "store"),
                "--envelope-out",
                str(repo / "visible.json"),
            ]
        )
    )
    assert code == 2
    assert "Git-visible" in capsys.readouterr().err

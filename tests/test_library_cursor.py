"""Cursor inventory and publication exercised with synthetic transcript files only."""

import json
from pathlib import Path

from conversation_corpus_engine import library_inventory
from conversation_corpus_engine.attribution_rules import CLI_PROVIDERS
from conversation_corpus_engine.cli import build_parser
from conversation_corpus_engine.corpus_store import register_corpus_store
from conversation_corpus_engine.library_build import build_library, publish_library, refresh_library
from conversation_corpus_engine.library_commands import handle_library, open_library
from conversation_corpus_engine.library_inventory import InventorySources, build_inventory
from conversation_corpus_engine.library_native import iter_estate


def write_transcript(path: Path, *records: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    return path


def text(role: str, value: str) -> dict:
    return {"role": role, "message": {"content": [{"type": "text", "text": value}]}}


def test_cursor_transcripts_become_searchable_in_the_existing_library(tmp_path, capsys):
    project, store, empty_archive, projects, archived = (
        tmp_path / name for name in ("project", "store", "empty", "projects", "archived")
    )
    for directory in (project, store, empty_archive, projects, archived):
        directory.mkdir()
    register_corpus_store(project, store)
    manifest = {"schema": "cce.library-sources.v1", "archives": [str(empty_archive)]}
    generation = Path(build_library(manifest, project_root=project, store_root=store)["generation"])
    publish_library(generation, project_root=project, store_root=store)
    transcripts = projects / "sample" / "agent-transcripts"
    root = write_transcript(
        transcripts / "parent" / "parent.jsonl",
        text("user", "Synthetic telescope prompt"),
        text("assistant", "Synthetic telescope reply"),
        {"type": "turn_ended", "status": "success"},
    )
    failure = {"type": "turn_ended", "status": "error", "error": "Synthetic aperture failure"}
    child = write_transcript(transcripts / "parent" / "subagents" / "child.jsonl", failure)
    duplicate = projects / "z-other" / "agent-transcripts" / "parent" / root.name
    duplicate.parent.mkdir(parents=True)
    duplicate.write_bytes(root.read_bytes())
    archived_root = archived / "parent" / "0-parent" / root.name
    archived_root.parent.mkdir(parents=True)
    archived_root.write_bytes(b"\n" + root.read_bytes())
    write_transcript(archived / "separate" / "0-separate.jsonl", failure)
    out = tmp_path / "inventory"
    args = build_parser().parse_args(
        [
            "library",
            "inventory",
            "--cursor-projects",
            str(projects),
            "--cursor-archive-dir",
            str(archived),
            "--out",
            str(out),
        ]
    )
    capsys.readouterr()
    assert handle_library(args) == 0
    receipt = json.loads(capsys.readouterr().out)["families"]["cursor"]
    assert receipt["sessions_by_kind"] == {"root": 1, "subagent": 2}
    assert receipt["folded_duplicates"] == 1
    database = out / "session-corpus.db"
    bodies = {item.source_id: item for item in iter_estate(database)}
    assert all(item.extra["body_status"] == "full" for item in bodies.values())
    assert bodies["child"].extra["parent_session_id"] == "parent"
    assert bodies["separate"].extra["parent_session_id"] is None
    assert bodies["child"].provenance["source_file"] == str(child)
    assert (
        bodies["child"]
        .messages[0]
        .meta["source_locations"][0]["source_locator"]
        .endswith("#line-1")
    )
    assert [m.role for m in bodies["parent"].messages] == ["user", "assistant", "system"]
    assert {
        obj["source_locator"] for obj in bodies["parent"].messages[0].meta["source_locations"]
    } == {
        f"{root}#line-1",
        f"{archived_root}#line-2",
    }
    assert json.loads(bodies["child"].messages[0].text) == failure

    manifest["estate_databases"] = [str(database)]
    refreshed = refresh_library(manifest, project_root=project, store_root=store)
    assert Path(refreshed["generation"]) == generation
    _, reader = open_library(store)
    with reader:
        search = reader.search('"aperture failure"', providers=["cursor"])
        assert {hit["uid"] for hit in search["hits"]} == {"cursor-child", "cursor-separate"}
        digests = {row["uid"]: row["content_digest"] for row in reader.rows()}
        assert digests["cursor-child"] == digests["cursor-separate"]

    # Only the archived copy remains in the next inventory.
    root.unlink()
    duplicate.unlink()
    out = tmp_path / "next-inventory"
    build_inventory(
        InventorySources(cursor_projects=[projects], cursor_archive_dirs=[archived]), out
    )
    manifest["estate_databases"] = [str(out / "session-corpus.db")]
    refresh_library(manifest, project_root=project, store_root=store)
    _, reader = open_library(store)
    with reader:
        assert {row["uid"]: row["content_digest"] for row in reader.rows()} == digests


def test_cursor_reports_lost_rows_and_does_not_follow_outside_paths(tmp_path):
    projects = tmp_path / "projects"
    transcripts = projects / "project" / "agent-transcripts"
    transcript = write_transcript(
        transcripts / "retained" / "retained.jsonl", text("user", "Retained prompt")
    )
    with transcript.open("a", encoding="utf-8") as stream:
        stream.write("{invalid json\n")
        stream.write('{"role":"assistant","message":{"content":[]}}\n')
    outside = write_transcript(tmp_path / "outside.jsonl", text("user", "Out of scope"))
    escaped = transcripts / "escaped" / "escaped.jsonl"
    escaped.parent.mkdir()
    escaped.symlink_to(outside)
    out = tmp_path / "inventory"
    receipt = build_inventory(InventorySources(cursor_projects=[projects]), out)
    assert receipt["families"]["cursor"]["findings_by_code"] == {"symlink_escape": 1}
    (item,) = iter_estate(out / "session-corpus.db")
    assert item.source_id == "retained"
    assert item.extra["body_status"] == "partial"
    assert {value.split(":", 1)[0] for value in item.extra["findings"]} == {
        "invalid_json",
        "cursor_message_body_missing",
    }


def test_grok_agent_host_transcripts_import_by_native_id_in_order(tmp_path, capsys):
    projects = tmp_path / "projects"
    transcripts = projects / "sample" / "agent-transcripts"
    call = {"type": "tool_use", "name": "Read", "input": {"path": "synthetic"}}
    write_transcript(
        transcripts / "talk" / "talk.jsonl",
        text("user", "Synthetic first prompt"),
        {"role": "assistant", "message": {"content": [{"type": "text", "text": "Reading"}, call]}},
        text("user", "Synthetic second prompt"),
        text("assistant", "Synthetic answer"),
    )
    write_transcript(transcripts / "empty" / "empty.jsonl")
    write_transcript(
        transcripts / "broken" / "broken.jsonl",
        text("user", "Synthetic kept prompt"),
        {"role": "assistant", "message": {"content": []}},
    )
    out = tmp_path / "inventory"
    args = build_parser().parse_args(
        ["library", "inventory", "--grok-projects", str(projects), "--out", str(out)]
    )
    capsys.readouterr()
    assert handle_library(args) == 0
    families = json.loads(capsys.readouterr().out)["families"]
    assert families["grok"]["sessions_by_kind"] == {"root": 3}
    assert families["cursor"]["sessions"] == 0
    bodies = {item.source_id: item for item in iter_estate(out / "session-corpus.db")}
    assert {item.provider for item in bodies.values()} == {"grokcli"}
    assert [(m.role, m.channel) for m in bodies["talk"].messages] == [
        ("user", "typed"),
        ("assistant", "reply"),
        ("tool", "tool"),
        ("user", "typed"),
        ("assistant", "reply"),
    ]
    assert bodies["talk"].extra["body_status"] == "full"
    assert bodies["talk"].provenance["reader"] == "library-native@1.1.8"
    assert bodies["empty"].extra["body_status"] == "metadata_only"
    assert bodies["broken"].extra["body_status"] == "partial"
    assert {value.split(":", 1)[0] for value in bodies["broken"].extra["findings"]} == {
        "grok_message_body_missing"
    }
    assert "grokcli" in CLI_PROVIDERS


def test_a_session_held_by_cursor_and_grok_is_stored_once_only_when_it_says_the_same(tmp_path):
    cursor, grok = tmp_path / "cursor", tmp_path / "grok"

    def tool(value: str, **extra: str) -> dict:
        block = {"type": "tool_use", "name": "Read", "input": {"path": value}, **extra}
        return {"role": "assistant", "message": {"content": [block]}}

    def both(sid: str, cursor_rows: list, grok_rows: list) -> None:
        for home, rows in ((cursor, cursor_rows), (grok, grok_rows)):
            write_transcript(home / "p" / "agent-transcripts" / sid / f"{sid}.jsonl", *rows)

    prompt = text("user", "Synthetic shared prompt")
    ended = {"type": "turn_ended", "status": "success"}
    both("same", [prompt, tool("a"), ended], [prompt, tool("a", id="synthetic-tool-call-" * 4)])
    both("other-input", [prompt, tool("a")], [prompt, tool("b", id="call-1")])
    both("longer", [prompt], [prompt, text("assistant", "Synthetic later reply")])
    both("parent", [prompt], [prompt])
    write_transcript(
        grok / "p" / "agent-transcripts" / "parent" / "subagents" / "child.jsonl", prompt
    )
    for sid, broken in (("broken-cursor", cursor), ("broken-grok", grok)):
        both(sid, [prompt], [prompt])
        with (broken / "p" / "agent-transcripts" / sid / f"{sid}.jsonl").open("a") as stream:
            stream.write('{"role": "assis')
    failed = {"type": "turn_ended", "status": "error", "error": "Synthetic failure"}
    both("grok-error", [prompt], [prompt, failed])
    both("bad-bytes", [prompt], [prompt])
    with (cursor / "p" / "agent-transcripts" / "bad-bytes" / "bad-bytes.jsonl").open("ab") as raw:
        raw.write(b'{"note": "\\xff"}\n'.replace(b"\\xff", b"\xff"))
    blank = {"role": "assistant", "message": {"content": []}}
    both("empty-body", [prompt, blank], [prompt, blank])
    for sid, content in (("null-content", None), ("null-block", [None])):
        odd = {"role": "assistant", "message": {"content": content}}
        both(sid, [prompt, odd], [prompt, odd])
    both("cursor-parent", [prompt], [prompt])
    write_transcript(
        cursor / "p" / "agent-transcripts" / "cursor-parent" / "subagents" / "cursor-child.jsonl",
        prompt,
    )
    both("stale-copy", [prompt, tool("a")], [prompt, tool("a")])
    write_transcript(grok / "q" / "agent-transcripts" / "stale-copy" / "stale-copy.jsonl", prompt)
    out = tmp_path / "inventory"
    receipt = build_inventory(InventorySources(cursor_projects=[cursor], grok_projects=[grok]), out)
    held = {(item.provider, item.source_id) for item in iter_estate(out / "session-corpus.db")}
    assert ("cursor", "same") in held and ("grokcli", "same") not in held
    assert {sid for provider, sid in held if provider == "grokcli"} == {
        "other-input",
        "longer",
        "parent",
        "child",
        "broken-cursor",
        "broken-grok",
        "grok-error",
        "bad-bytes",
        "empty-body",
        "null-content",
        "null-block",
        "cursor-parent",
        "stale-copy",
    }
    assert receipt["families"]["grok"]["artifacts_by_classification"] == {
        "same_conversation_as_cursor": 1
    }


def test_a_cursor_copy_larger_than_the_grok_copy_does_not_replace_it(tmp_path):
    cursor, grok = tmp_path / "cursor", tmp_path / "grok"
    prompt = text("user", "Synthetic shared prompt")
    ended = {"type": "turn_ended", "status": "success"}
    for home, rows in ((cursor, [prompt, *[ended] * 30]), (grok, [prompt])):
        write_transcript(home / "p" / "agent-transcripts" / "padded" / "padded.jsonl", *rows)
    out = tmp_path / "inventory"
    build_inventory(InventorySources(cursor_projects=[cursor], grok_projects=[grok]), out)
    # A build may declare any read limit; one between the two sizes must still find the text.
    readable = {
        (item.provider, item.source_id)
        for item in iter_estate(out / "session-corpus.db", max_source_bytes=512)
        if item.messages
    }
    assert readable == {("grokcli", "padded")}


def test_a_cursor_row_with_no_transcript_path_does_not_replace_the_grok_copy(tmp_path, monkeypatch):
    cursor, grok = tmp_path / "cursor", tmp_path / "grok"
    for home in (cursor, grok):
        write_transcript(
            home / "p" / "agent-transcripts" / "bare" / "bare.jsonl",
            text("user", "Synthetic shared prompt"),
        )
    observe = library_inventory._observe

    def without_cursor(conn, family, *args, **kwargs):
        if family != "cursor":
            observe(conn, family, *args, **kwargs)

    monkeypatch.setattr(library_inventory, "_observe", without_cursor)
    out = tmp_path / "inventory"
    receipt = build_inventory(InventorySources(cursor_projects=[cursor], grok_projects=[grok]), out)
    assert receipt["families"]["grok"]["sessions"] == 1

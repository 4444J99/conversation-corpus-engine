import json
from pathlib import Path
from typing import Any

import pytest

from conversation_corpus_engine.cli import build_parser
from conversation_corpus_engine.corpus_store import register_corpus_store
from conversation_corpus_engine.library_build import build_library, publish_library
from conversation_corpus_engine.library_commands import handle_library
from conversation_corpus_engine.library_jules import iter_jules_export, read_jules
from conversation_corpus_engine.library_store import Library


@pytest.fixture
def jules_session(tmp_path: Path) -> Path:
    folder = tmp_path / "sessions" / "123"
    folder.mkdir(parents=True)
    (folder / "summary.md").touch()
    (folder / "session.json").write_text(
        json.dumps(
            {
                "id": "123",
                "title": "Small task",
                "description": "First request",
                "githubIssueId": "123",
                "createdAt": 1000,
            }
        )
    )
    (folder / "activities.json").write_text(
        json.dumps(
            [
                {"id": "step-a", "agentActivity": {"agentMessaged": {"text": "Café ready"}}},
                {
                    "id": "step-b",
                    "createdAt": 1.25,
                    "userActivity": {
                        "feedbackGiven": {"feedback": "Check it again", "origin": "external"}
                    },
                },
                {"id": "step-c", "agentActivity": {"filesRead": {"filePaths": ["excluded"]}}},
                {
                    "id": "step-d",
                    "agentActivity": {"taskFailed": {"userVisibleFailureMessage": "Failed"}},
                },
            ]
        )
    )
    return folder


def test_cli_reads_contents_and_resumes_from_native_identity(
    tmp_path: Path, jules_session: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(*options: str) -> dict[str, Any]:
        args = build_parser().parse_args(
            ["library", "read-jules", "123", "--export-root", str(tmp_path), *options]
        )
        assert handle_library(args) == 0
        return json.loads(capsys.readouterr().out)

    contents = run("--limit", "2")
    assert contents["passage_count"] == 4
    assert contents["activity_count"] == 4
    assert contents["next_offset"] == 2
    assert [row["passage"] for row in contents["passages"]] == ["prompt", "agentMessaged:step-a"]
    assert all("text" not in row for row in contents["passages"])
    assert run("--passage", "prompt")["text"] == "First request"

    rest = run("--offset", "2")
    assert [(row["role"], row["origin"]) for row in rest["passages"]] == [
        ("user", "external"),
        ("system", None),
    ]
    assert rest["next_offset"] is None
    assert rest["passages"][0]["timestamp"] == 1.25

    key = contents["passages"][1]["passage"]
    first = run("--passage", key, "--limit", "4")
    assert first["text"] == "Café"
    assert first["source"] == "activities.json#/0/agentActivity/agentMessaged/text"
    tail = run(
        "--passage", key, "--offset", str(first["next_offset"]), "--digest", first["content_digest"]
    )
    assert tail["text"] == " ready"
    with pytest.raises(ValueError, match="content changed"):
        read_jules(tmp_path, "123", passage=key, digest="stale")


def test_reader_rejects_incomplete_or_misdirected_source(
    tmp_path: Path, jules_session: Path
) -> None:
    with pytest.raises(ValueError, match="ASCII digits"):
        read_jules(tmp_path, "../123")
    with pytest.raises(ValueError, match="limit from 1 to 100"):
        read_jules(tmp_path, "123", limit=101)
    with pytest.raises(ValueError, match="negative offset"):
        read_jules(tmp_path, "123", passage="prompt", offset=-1)
    foreign = tmp_path / "foreign.json"
    foreign.write_text('{"id":"999","description":"foreign text"}')
    task = jules_session / "session.json"
    task.write_bytes(foreign.read_bytes())
    with pytest.raises(ValueError, match="does not match"):
        read_jules(tmp_path, "123", passage="prompt")
    task.unlink()
    task.symlink_to(foreign)
    with pytest.raises(ValueError, match="symlink"):
        read_jules(tmp_path, "123", passage="prompt")
    (jules_session / "summary.md").unlink()
    with pytest.raises(ValueError, match="incomplete"):
        read_jules(tmp_path, "123")


def test_reader_refuses_ambiguous_activity_identity(tmp_path: Path, jules_session: Path) -> None:
    activities = jules_session / "activities.json"
    rows = json.loads(activities.read_text())
    activities.write_text(json.dumps([*rows, rows[0]]))
    with pytest.raises(ValueError, match="duplicate Jules activity ID"):
        read_jules(tmp_path, "123", passage="agentMessaged:step-a")


def test_ingest_propagates_the_build_deadline(
    tmp_path: Path, jules_session: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def expired(root: Path, session: str) -> None:
        raise TimeoutError("library execution deadline exceeded")

    monkeypatch.setattr("conversation_corpus_engine.library_jules._read_session", expired)
    findings: list[dict[str, Any]] = []
    with pytest.raises(TimeoutError, match="library execution deadline exceeded"):
        list(iter_jules_export(tmp_path, findings=findings, check_bound=lambda: None))
    assert not findings


def test_build_search_and_read_saved_jules_passages(
    tmp_path: Path, jules_session: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project, store, export = (tmp_path / name for name in ("project", "store", "export"))
    project.mkdir()
    store.mkdir()
    export.mkdir()
    jules_session.parent.rename(export / "sessions")
    register_corpus_store(project, store)
    manifest = {"schema": "cce.library-sources.v1", "jules_exports": [str(export)]}
    report = build_library(manifest, project_root=project, store_root=store)
    assert report["coverage_complete"]
    assert report["sources"][0] == {"kind": "jules_export", "path": str(export), "records": 1}
    generation = Path(report["generation"])
    publish_library(generation, project_root=project, store_root=store)
    with Library(generation / "library.sqlite") as library:
        indexed = library.record("jules-123")
    assert indexed["created"] == "1970-01-01T00:16:40Z"
    assert indexed["messages"][2]["ts"] == "1970-01-01T00:00:01Z"

    def run(*args: str) -> dict[str, Any]:
        options = build_parser().parse_args(["library", *args, "--store-root", str(store)])
        assert handle_library(options) == 0
        return json.loads(capsys.readouterr().out)

    hits = run("search", "Café", "--provider", "jules")["hits"]
    assert [row["uid"] for row in hits] == ["jules-123"]
    answer = run("read", "jules-123", "--message", "1")
    assert (answer["role"], answer["text"]) == ("assistant", "Café ready")
    prompt = run("read", "jules-123", "--message", "0")
    assert (prompt["role"], prompt["channel"], prompt["typed_chars"]) == ("user", "system", 0)
    assert not run("search", "excluded", "--provider", "jules")["hits"]

    refused_export = tmp_path / "refused"
    refused_export.mkdir()
    (refused_export / "sessions").symlink_to(export / "sessions", target_is_directory=True)
    mixed_manifest = {**manifest, "jules_exports": [str(refused_export), str(export)]}
    mixed = build_library(mixed_manifest, project_root=project, store_root=store)
    assert mixed["coverage_complete"] is False
    assert mixed["accepted_observations"] == 1
    assert [item["code"] for item in mixed["findings"]] == ["jules_sessions_unavailable"]

    activities = export / "sessions" / "123" / "activities.json"
    activities.write_bytes(activities.read_bytes() + b"[]")
    (export / "sessions.json").write_text('[{"id":"123"},{"id":"456"}]')
    broken = build_library(manifest, project_root=project, store_root=store)
    assert broken["coverage_complete"] is False
    assert [item["code"] for item in broken["findings"]] == [
        "jules_session_missing",
        "jules_session_unavailable",
    ]

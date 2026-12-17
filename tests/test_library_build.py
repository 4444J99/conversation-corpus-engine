import json
import re
import sqlite3
from pathlib import Path

import pytest

from conversation_corpus_engine import library_build, library_native
from conversation_corpus_engine.archive_model import Conversation, Message
from conversation_corpus_engine.corpus_store import register_corpus_store
from conversation_corpus_engine.library_build import (
    build_library,
    current_generation,
    publish_library,
)
from conversation_corpus_engine.library_inventory import InventorySources, build_inventory
from conversation_corpus_engine.library_store import Library


def setup_sources(tmp_path):
    project, store, archive, documents = (
        tmp_path / name for name in ("project", "store", "archive", "writing")
    )
    for path in (project, store, archive, documents):
        path.mkdir()
    register_corpus_store(project, store)
    provider = archive / "provider-chatgpt"
    provider.mkdir()
    conversation = Conversation(
        provider="chatgpt",
        source_id="one",
        title="Lattice conversation",
        messages=[
            Message(role="user", text="A lattice of ideas connects the conversation to research.")
        ],
    )
    (provider / "collection-chatgpt-conversations.jsonl").write_text(
        json.dumps(conversation.to_dict()) + "\n"
    )
    (documents / "paper.md").write_text(
        "# Research\n\nA lattice connects this authored research to the conversation."
    )
    manifest = {
        "schema": "cce.library-sources.v1",
        "archives": [str(archive)],
        "documents": [
            {
                "id": "research",
                "root": str(documents),
                "include": ["**/*.md"],
                "wing": "authored",
                "lane": "research",
                "kind": "document",
            }
        ],
    }
    return project, store, manifest


def test_build_publish_and_reopen_share_both_wings(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    result = build_library(manifest, project_root=project, store_root=store, vault_profile="full")
    generation = Path(result["generation"])
    assert current_generation(store) is None
    assert result["status"]["by_wing"] == {"ai": 1, "authored": 1}
    assert (generation / "vault" / "Home.md").is_file()
    assert (generation / "notion-import.zip").is_file()
    assert (generation / "agent-entry.md").stat().st_size < 4096
    assert result["output_bytes"] == sum(
        path.stat().st_size for path in generation.rglob("*") if path.is_file()
    )
    published = publish_library(generation, project_root=project, store_root=store)
    assert published["changed"] is True
    assert current_generation(store) == generation
    with Library(generation / "library.sqlite") as library:
        assert library.search("lattice")["total"] == 2
    assert publish_library(generation, project_root=project, store_root=store)["changed"] is False
    assert (generation.stat().st_mode & 0o777) == 0o700
    assert (generation / "library.sqlite").stat().st_mode & 0o777 == 0o600


def test_build_reuses_completed_index_summary(tmp_path, monkeypatch):
    project, store, manifest = setup_sources(tmp_path)
    original = Library.status
    summaries = []

    def observed_status(self, **kwargs):
        result = original(self, **kwargs)
        summaries.append(result)
        return result

    monkeypatch.setattr(Library, "status", observed_status)
    result = build_library(manifest, project_root=project, store_root=store)
    assert result["status"]["records"] == 2
    assert len(summaries) == 1
    assert result["status"] == summaries[0]


def test_progress_events_cover_every_phase_in_order_with_elapsed_time(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    events = []
    result = build_library(manifest, project_root=project, store_root=store, progress=events.append)
    assert [event["stage"] for event in events] == [
        "index_blocks",
        "fingerprint",
        "verify",
        "export",
        "verify_export",
        "artifacts",
    ]
    elapsed = [event["elapsed_seconds"] for event in events]
    assert all(isinstance(value, float) and value >= 0 for value in elapsed)
    assert elapsed == sorted(elapsed)
    assert elapsed[-1] <= result["elapsed_seconds"]
    # Additive: the keys earlier consumers read are still present and unchanged.
    by_stage = {event["stage"]: event for event in events}
    assert by_stage["index_blocks"]["accepted"] == result["accepted_observations"] == 2
    for stage in ("fingerprint", "verify", "export"):
        assert by_stage[stage]["records"] == result["status"]["records"] == 2
    exported = by_stage["verify_export"]
    assert exported["working_budget"] == result["limits"]["max_output_bytes"] - 4096
    assert 0 < exported["database_bytes"] <= exported["working_budget"]
    assert exported["planned_output_bytes"] > 0
    # Events carry counts and timings only, never record text, titles or paths.
    serialized = json.dumps(events)
    assert "Lattice" not in serialized and str(tmp_path) not in serialized


def test_accepted_events_keep_legacy_keys_and_gain_elapsed_time(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    source = Path(manifest["archives"][0]) / "provider-chatgpt"
    rows = []
    for index in range(100):
        item = Conversation(
            provider="chatgpt",
            source_id=f"bulk-{index}",
            title=f"Synthetic {index}",
            messages=[Message(role="user", text=f"Synthetic body {index} about a lattice.")],
        )
        rows.append(json.dumps(item.to_dict()))
    (source / "collection-chatgpt-conversations.jsonl").write_text("\n".join(rows) + "\n")
    events = []
    build_library(manifest, project_root=project, store_root=store, progress=events.append)
    counted = [event for event in events if "stage" not in event]
    assert [event["accepted"] for event in counted] == [100]
    assert set(counted[0]) == {"accepted", "changed", "elapsed_seconds"}
    assert counted[0]["changed"] == 100
    assert events.index(counted[0]) < next(
        index for index, event in enumerate(events) if event.get("stage") == "index_blocks"
    )


def test_output_byte_limit_error_carries_the_measured_numbers(tmp_path, monkeypatch):
    project, store, manifest = setup_sources(tmp_path)
    manifest["limits"] = {"max_output_bytes": 262144}
    planned = 262144 + 1

    def over_budget(*args, check_callback=None, **kwargs):
        check_callback(bytes_written=planned)
        pytest.fail("exporter exceeded the byte budget without interruption")

    monkeypatch.setattr(library_build.library_export, "export_library", over_budget)
    with pytest.raises(ValueError, match="library output byte limit exceeded") as caught:
        build_library(manifest, project_root=project, store_root=store)
    numbers = re.fullmatch(
        r"library output byte limit exceeded: database=(\d+) planned=(\d+) writing=(\d+) "
        r"receipts=(\d+) budget=(\d+) max_output_bytes=(\d+)",
        str(caught.value),
    )
    assert numbers, str(caught.value)
    database, charged, writing, receipts, budget, maximum = map(int, numbers.groups())
    assert (writing, budget, maximum) == (planned, 262144 - 4096, 262144)
    assert database > 0 and receipts > 0 and charged >= 0
    generation = next((store / "library-all/generations").iterdir())
    state = json.loads((generation / "build-state.json").read_text())
    assert state["state"] == "failed"
    assert state["error"].startswith(f"library output byte limit exceeded: database={database}")
    assert f"writing={planned}" in state["error"]
    assert current_generation(store) is None


def test_other_byte_limit_errors_name_their_numbers(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    manifest["description"] = "x" * 300000
    manifest["limits"] = {"max_output_bytes": 262144}
    with pytest.raises(ValueError, match="library output byte limit exceeded by receipt") as caught:
        build_library(manifest, project_root=project, store_root=store)
    assert re.search(
        r"current=\d+ writing=\d{6,} ceiling=\d+ max_output_bytes=262144", str(caught.value)
    )
    manifest["limits"] = {"max_output_bytes": 4096}
    manifest.pop("description")
    with pytest.raises(ValueError, match="cannot reserve failure evidence") as reserve:
        build_library(manifest, project_root=project, store_root=store)
    assert "max_output_bytes=4096 failure_reserve=4096" in str(reserve.value)


def test_changed_source_adds_revision_and_retains_missing_source(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    first = build_library(manifest, project_root=project, store_root=store)
    publish_library(Path(first["generation"]), project_root=project, store_root=store)
    (Path(manifest["documents"][0]["root"]) / "paper.md").write_text("A revised lattice study.")
    second = build_library(manifest, project_root=project, store_root=store)
    with Library(Path(second["generation"]) / "library.sqlite") as library:
        uid = library.search("revised")["hits"][0]["uid"]
        assert len(library.history(uid)) == 2
        assert library.history(uid)[-1]["version"] == "1.1.0"
    publish_library(Path(second["generation"]), project_root=project, store_root=store)
    manifest["archives"] = [str(tmp_path / "missing")]
    third = build_library(manifest, project_root=project, store_root=store)
    assert third["status"]["records"] == 2
    assert any(f["code"] == "archive_missing" for f in third["findings"])
    assert current_generation(store) == Path(second["generation"])


def test_publication_refuses_modified_candidate_and_foreign_parent(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    first = build_library(manifest, project_root=project, store_root=store, vault_profile="full")
    generation = Path(first["generation"])
    (generation / "vault" / "Home.md").write_text("tampered")
    with pytest.raises(ValueError, match="hash"):
        publish_library(generation, project_root=project, store_root=store)
    assert current_generation(store) is None


def test_bounded_build_does_not_publish_partial_work(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    manifest["limits"] = {"max_records": 1}
    with pytest.raises(ValueError, match="record limit"):
        build_library(manifest, project_root=project, store_root=store)
    assert current_generation(store) is None


@pytest.mark.parametrize("extra", ["file", "symlink", "directory_symlink"])
def test_publication_refuses_unlisted_files_and_symlinks(tmp_path, extra):
    project, store, manifest = setup_sources(tmp_path)
    result = build_library(manifest, project_root=project, store_root=store, vault_profile="full")
    generation = Path(result["generation"])
    unexpected = generation / "vault" / "unverified.md"
    if extra == "file":
        unexpected.write_text("unverified source")
    else:
        unexpected.symlink_to(
            generation / ("vault" if extra == "directory_symlink" else "sources.json")
        )
    with pytest.raises(ValueError, match="unexpected|symlink"):
        publish_library(generation, project_root=project, store_root=store)
    assert current_generation(store) is None


def test_source_inventory_receipts_cannot_exceed_output_budget(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    document_root = Path(manifest["documents"][0]["root"])
    manifest["documents"][0]["exclude"] = ["**/excluded-*.md"]
    for index in range(2500):
        (document_root / f"excluded-{index}.md").touch()
    manifest["limits"] = {"max_output_bytes": 262144}
    with pytest.raises(ValueError, match="output byte limit"):
        build_library(manifest, project_root=project, store_root=store)
    assert current_generation(store) is None
    generations = list((store / "library-all/generations").iterdir())
    assert len(generations) == 1
    total = sum(path.stat().st_size for path in generations[0].rglob("*") if path.is_file())
    assert total <= manifest["limits"]["max_output_bytes"]
    failure = json.loads((generations[0] / "build-state.json").read_text())
    assert failure["state"] == "failed"
    assert failure["resumable"] is False and failure["report_omitted"] is True
    assert (generations[0] / "build-state.json").stat().st_size < 4096
    assert not (generations[0] / "report.json").exists()


def test_oversized_initial_manifest_leaves_bounded_failure_evidence(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    manifest["description"] = "x" * 300000
    manifest["limits"] = {"max_output_bytes": 262144}
    with pytest.raises(ValueError, match="output byte limit"):
        build_library(manifest, project_root=project, store_root=store)
    generation = next((store / "library-all/generations").iterdir())
    assert sum(p.stat().st_size for p in generation.rglob("*") if p.is_file()) <= 262144
    assert json.loads((generation / "build-state.json").read_text())["state"] == "failed"
    assert not (generation / "library.sqlite").exists()


def test_publication_checks_receipts_and_failed_state(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    result = build_library(manifest, project_root=project, store_root=store)
    generation = Path(result["generation"])
    report = json.loads((generation / "report.json").read_text())
    report["limits"]["max_output_bytes"] = report["artifact_bytes"]
    (generation / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    with pytest.raises(ValueError, match="output byte limit"):
        publish_library(generation, project_root=project, store_root=store)
    report["limits"]["max_output_bytes"] = 8 * 1024**3
    (generation / "report.json").write_text(json.dumps(report))
    (generation / "build-state.json").write_text(json.dumps({"state": "failed"}))
    with pytest.raises(ValueError, match="not verified"):
        publish_library(generation, project_root=project, store_root=store)
    assert current_generation(store) is None


def test_final_report_budget_failure_never_leaves_publishable_candidate(tmp_path, monkeypatch):
    project, store, manifest = setup_sources(tmp_path)
    manifest["limits"] = {"max_output_bytes": 262144}
    original = library_build.library_export.export_library

    def oversized_report(*args, **kwargs):
        return {**original(*args, **kwargs), "diagnostic": "x" * 300000}

    monkeypatch.setattr(library_build.library_export, "export_library", oversized_report)
    with pytest.raises(ValueError, match="output byte limit"):
        build_library(manifest, project_root=project, store_root=store)
    generation = next((store / "library-all/generations").iterdir())
    assert sum(p.stat().st_size for p in generation.rglob("*") if p.is_file()) <= 262144
    state = json.loads((generation / "build-state.json").read_text())
    assert state["state"] == "failed" and state["resumable"] is False
    assert not (generation / "report.json").exists()
    assert current_generation(store) is None


def test_direct_publication_accepts_relative_paths(tmp_path, monkeypatch):
    project, store, manifest = setup_sources(tmp_path)
    result = build_library(manifest, project_root=project, store_root=store)
    monkeypatch.chdir(tmp_path)
    published = publish_library(
        Path(result["generation"]).relative_to(tmp_path),
        project_root=Path("project"),
        store_root=Path("store"),
    )
    assert published["changed"] is True


def test_historical_archive_adds_snapshot_without_replacing_current_body(tmp_path):
    project, store, manifest = setup_sources(tmp_path)
    first = build_library(manifest, project_root=project, store_root=store)
    publish_library(Path(first["generation"]), project_root=project, store_root=store)
    source = (
        Path(manifest["archives"][0])
        / "provider-chatgpt"
        / "collection-chatgpt-conversations.jsonl"
    )
    historical = json.loads(source.read_text())
    historical["messages"][0]["text"] = "An older source variant omitted by a first-wins importer."
    source.write_text(json.dumps(historical) + "\n")
    manifest["snapshot_archives"] = manifest.pop("archives")
    second = build_library(manifest, project_root=project, store_root=store)
    with Library(Path(second["generation"]) / "library.sqlite") as library:
        uid = Conversation.from_dict(historical).uid
        assert "lattice" in library.record(uid)["messages"][0]["text"]
        assert len(library.history(uid)) == 1
        snapshots = library.snapshots(uid)
        assert len(snapshots) == 2
        old = next(row for row in snapshots if row["disposition"] == "historical_snapshot")
        assert (
            "older source variant"
            in library.record(uid, digest=old["digest"])["messages"][0]["text"]
        )
    assert second["inherited_report"]["path"] == str(Path(first["generation"]) / "report.json")


@pytest.mark.parametrize("incomplete", ["truncated", "unknown_type", "legacy_json"])
def test_antigravity_partial_growth_publishes_searchable_turns(tmp_path, monkeypatch, incomplete):
    project, store, root = (tmp_path / name for name in ("project", "store", "antigravity"))
    project.mkdir()
    store.mkdir(mode=0o700)
    register_corpus_store(project, store)
    transcript = root / "brain/sid/.system_generated/logs/transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    db = root / "conversations/sid.db"
    db.parent.mkdir()
    with sqlite3.connect(db) as connection:
        connection.executescript(
            "CREATE TABLE trajectory_meta (cascade_id TEXT);"
            "INSERT INTO trajectory_meta VALUES ('sid');"
            "CREATE TABLE steps (idx INTEGER, step_payload BLOB);"
        )
        db_payload = (
            json.dumps({"role": "assistant", "content": "answer"})
            if incomplete == "legacy_json"
            else b"\x0a\x06answer"
        )
        connection.execute("INSERT INTO steps VALUES (?, ?)", (0, db_payload))

    def manifest(name, steps):
        if steps:
            transcript.write_text("".join(json.dumps(step) + "\n" for step in steps))
        output = tmp_path / name
        build_inventory(InventorySources(antigravity_sources=[root]), output)
        return {
            "schema": library_build.SOURCES_SCHEMA,
            "estate_databases": [str(output / "session-corpus.db")],
        }

    first = {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "answer"}
    with monkeypatch.context() as patch:
        if incomplete == "legacy_json":
            # Build from JSON rows only, with the provenance emitted by main's reader.
            patch.setattr(library_native, "ANTIGRAVITY_TRANSCRIPT_READER", "library-native@1.1.2")
        initial = build_library(
            manifest("initial", [] if incomplete == "legacy_json" else [first]),
            project_root=project,
            store_root=store,
        )
    publish_library(Path(initial["generation"]), project_root=project, store_root=store)
    with Library(current_generation(store) / "library.sqlite") as library:
        uid = library.connection.execute("SELECT uid FROM records").fetchone()[0]
        original = library.record(uid)
        assert original["extra"]["body_status"] == "full"
        if incomplete == "legacy_json":
            assert original["provenance"]["reader"] == "library-native@1.1.2"
        assert library.search("newly appended")["total"] == 0

    new_turn = {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "newly appended"}
    if incomplete == "unknown_type":
        new_turn["type"] = "FUTURE_STEP"
    else:
        new_turn["truncated_fields"] = ["content"]
    if incomplete == "legacy_json":
        with sqlite3.connect(db) as connection:
            connection.execute(
                "INSERT INTO steps VALUES (?, ?)",
                (1, json.dumps({"role": "assistant", "content": "newly appended"})),
            )
    library_build.refresh_library(
        manifest("grown", [first, new_turn]),
        project_root=project,
        store_root=store,
    )
    with Library(current_generation(store) / "library.sqlite") as library:
        record = library.record(uid)
        assert record["extra"]["body_status"] == "partial"
        assert list(dict.fromkeys(m["text"] for m in record["messages"])) == [
            "answer",
            "newly appended",
        ]
        assert len(library.history(uid)) == 2
        assert library.search("newly appended")["total"] == 1

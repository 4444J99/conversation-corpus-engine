"""Synthetic tests for explicit in-place incremental library refresh."""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from conversation_corpus_engine import library_build, library_serve
from conversation_corpus_engine.archive_model import Conversation, Message
from conversation_corpus_engine.cli import build_parser
from conversation_corpus_engine.corpus_store import CorpusStoreError, register_corpus_store
from conversation_corpus_engine.library_build import (
    DIRECTORY,
    HISTORY,
    POINTER,
    REFRESH_STATE,
    build_library,
    current_generation,
    load_published_manifest,
    publish_library,
    refresh_library,
    verify_candidate,
)
from conversation_corpus_engine.library_commands import handle_library
from conversation_corpus_engine.library_export import (
    clear_export_files,
    export_library,
    verify_export,
)
from conversation_corpus_engine.library_store import LEGACY_LIBRARY_SCHEMA, Library


def _prose(tag: str) -> str:
    return (
        f"Synthetic passage {tag} providing well over one hundred and twenty characters of "
        "ordinary prose so block condensation indexes it deterministically."
    )


def _write_archive(archive_dir: Path, conversations: list[Conversation]) -> None:
    provider = archive_dir / "provider-chatgpt"
    provider.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps(item.to_dict()) for item in conversations]
    (provider / "collection-chatgpt-conversations.jsonl").write_text(
        "\n".join(rows) + ("\n" if rows else ""), encoding="utf-8"
    )


def _setup_fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict[str, Any]]:
    project = tmp_path / "project"
    store = tmp_path / "store"
    archive = tmp_path / "archive"
    documents = tmp_path / "writing"
    for path in (project, store, archive, documents):
        path.mkdir(parents=True, exist_ok=True)
    register_corpus_store(project, store)
    _write_archive(
        archive,
        [
            Conversation(
                provider="chatgpt",
                source_id="alpha",
                title="Synthetic Alpha",
                messages=[Message(role="user", text=_prose("alpha-initial"))],
            )
        ],
    )
    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("note-initial"), encoding="utf-8"
    )
    manifest: dict[str, Any] = {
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
    return project, store, archive, documents, manifest


def _publish_initial(
    tmp_path: Path, *, vault_profile: str = "none"
) -> tuple[Path, Path, Path, Path, dict[str, Any], Path]:
    project, store, archive, documents, manifest = _setup_fixture(tmp_path)
    built = build_library(
        manifest, project_root=project, store_root=store, vault_profile=vault_profile
    )
    generation = Path(built["generation"])
    publish_library(generation, project_root=project, store_root=store)
    return project, store, archive, documents, manifest, generation


def test_refresh_updates_published_generation_in_place_without_second_copy(tmp_path: Path) -> None:
    project, store, archive, documents, manifest, generation = _publish_initial(tmp_path)
    db_path = generation / "library.sqlite"
    initial_inode = db_path.stat().st_ino

    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("note-revised"), encoding="utf-8"
    )
    _write_archive(
        archive,
        [
            Conversation(
                provider="chatgpt",
                source_id="alpha",
                title="Synthetic Alpha",
                messages=[Message(role="user", text=_prose("alpha-initial"))],
            ),
            Conversation(
                provider="chatgpt",
                source_id="beta",
                title="Synthetic Beta",
                messages=[Message(role="user", text=_prose("beta-added"))],
            ),
        ],
    )

    events: list[dict[str, Any]] = []
    refreshed = refresh_library(
        manifest, project_root=project, store_root=store, progress=events.append
    )

    generations = list((store / DIRECTORY / "generations").iterdir())
    assert generations == [generation]
    assert Path(refreshed["generation"]) == generation
    assert current_generation(store) == generation
    assert db_path.stat().st_ino == initial_inode
    assert refreshed["changed"] is True
    assert refreshed["snapshot"] == 2
    assert refreshed["accepted_observations"] == 3
    assert refreshed["changed_records"] == 2

    pointer = json.loads((store / DIRECTORY / POINTER).read_text(encoding="utf-8"))
    assert pointer["snapshot"] == 2
    assert pointer["record_fingerprint"] == refreshed["record_fingerprint"]
    assert pointer["evidence_fingerprint"] == refreshed["evidence_fingerprint"]

    report = json.loads((generation / "report.json").read_text(encoding="utf-8"))
    assert report["snapshot"] == 2
    assert report["refresh"]["in_place"] is True
    assert report["database_verification"] == "logical"
    assert report["journal"]["mode"] == "wal"
    non_sidecar_bytes = sum(
        path.stat().st_size
        for path in generation.rglob("*")
        if path.is_file() and path.name not in {"library.sqlite-wal", "library.sqlite-shm"}
    )
    assert report["output_bytes"] == non_sidecar_bytes

    history_files = list((generation / HISTORY).glob("snapshot-1-*.json"))
    assert len(history_files) == 1
    verified = verify_candidate(generation)
    assert verified["snapshot"] == 2
    assert verify_export(generation) == []
    with Library(db_path) as library:
        assert library.verify(full=True) == []
        assert library.search("beta-added")["total"] == 1
        assert library.search("note-revised")["total"] == 1

    serialized_events = json.dumps(events)
    assert str(tmp_path) not in serialized_events
    assert "Synthetic" not in serialized_events


def test_refresh_retains_revisions_snapshots_and_omitted_sources(tmp_path: Path) -> None:
    project, store, archive, documents, manifest, generation = _publish_initial(tmp_path)
    (documents / "note.md").write_text("# Synthetic Note\n\n" + _prose("note-v2"), encoding="utf-8")
    snap_archive = tmp_path / "snapshot-archive"
    _write_archive(
        snap_archive,
        [
            Conversation(
                provider="chatgpt",
                source_id="alpha",
                title="Synthetic Alpha",
                messages=[Message(role="user", text=_prose("alpha-older-variant"))],
            )
        ],
    )
    manifest["archives"] = []
    manifest["snapshot_archives"] = [str(snap_archive)]

    first = refresh_library(manifest, project_root=project, store_root=store)
    assert first["changed"] is True
    assert first["snapshot"] == 2

    with Library(generation / "library.sqlite") as library:
        assert library.status()["records"] == 2
        doc_uid = library.search("note-v2")["hits"][0]["uid"]
        assert [row["version"] for row in library.history(doc_uid)] == ["1.0.0", "1.1.0"]
        assert "note-initial" in library.record(doc_uid, version="1.0.0")["messages"][0]["text"]
        assert "note-v2" in library.record(doc_uid, version="1.1.0")["messages"][0]["text"]
        alpha_uid = "chatgpt-alpha"
        assert "alpha-initial" in library.record(alpha_uid)["messages"][0]["text"]
        snapshots = library.snapshots(alpha_uid)
        assert len(snapshots) == 2
        historical = next(row for row in snapshots if row["disposition"] == "historical_snapshot")
        assert (
            "alpha-older-variant"
            in library.record(alpha_uid, digest=historical["digest"])["messages"][0]["text"]
        )

    unchanged = refresh_library(manifest, project_root=project, store_root=store)
    assert unchanged["changed"] is False
    assert unchanged["snapshot"] == 3
    unchanged_report = json.loads((generation / "report.json").read_text(encoding="utf-8"))
    assert unchanged_report["exports"]["reused"] is True
    assert verify_candidate(generation)["snapshot"] == 3


def test_refresh_preserves_readers_and_updates_wiki_server(tmp_path: Path) -> None:
    project, store, archive, _, manifest, generation = _publish_initial(tmp_path)
    db_path = generation / "library.sqlite"

    # First switch from rollback journal to WAL fails fast when another connection holds a shared lock.
    blocker = Library(db_path)
    blocker.connection.execute("BEGIN")
    blocker.connection.execute("SELECT COUNT(*) FROM records").fetchone()
    with pytest.raises(ValueError, match="stop connected readers once"):
        refresh_library(manifest, project_root=project, store_root=store)
    blocker.connection.execute("ROLLBACK")
    blocker.close()

    # Transition to persistent WAL cleanly on first refresh.
    refresh_library(manifest, project_root=project, store_root=store)

    server, thread = library_serve.start_in_thread(store)
    port = server.server_address[1]
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        home_before = conn.getresponse().read().decode("utf-8")
        conn.close()
        assert "2 records" in home_before

        # Keep a concurrent snapshot reader open throughout the second refresh (already WAL mode).
        snapshot_reader = Library(db_path)
        snapshot_reader.connection.execute("BEGIN")
        assert snapshot_reader.connection.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 2

        _write_archive(
            archive,
            [
                Conversation(
                    provider="chatgpt",
                    source_id="alpha",
                    title="Synthetic Alpha",
                    messages=[Message(role="user", text=_prose("alpha-initial"))],
                ),
                Conversation(
                    provider="chatgpt",
                    source_id="gamma",
                    title="Synthetic Gamma",
                    messages=[Message(role="user", text=_prose("gamma-concurrent"))],
                ),
            ],
        )
        refreshed = refresh_library(manifest, project_root=project, store_root=store)
        report = json.loads((generation / "report.json").read_text(encoding="utf-8"))
        assert report["journal"]["mode"] == "wal"
        assert report["journal"]["checkpoint"] == "deferred"

        # Existing reader still sees its snapshot cleanly; new readers see the new snapshot immediately.
        assert snapshot_reader.connection.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 2
        with Library(db_path) as new_reader:
            assert new_reader.search("gamma-concurrent")["total"] == 1
        assert verify_candidate(generation)["snapshot"] == refreshed["snapshot"]

        snapshot_reader.connection.execute("ROLLBACK")
        snapshot_reader.close()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        home_after = conn.getresponse().read().decode("utf-8")
        conn.close()
        assert "3 records" in home_after
        assert verify_candidate(generation)["snapshot"] == refreshed["snapshot"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_refresh_recovers_after_mid_ingest_export_and_publish_interruptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, archive, documents, manifest, generation = _publish_initial(
        tmp_path, vault_profile="cards"
    )
    db_path = generation / "library.sqlite"

    # 1. Crash mid-indexing after alpha loses all eligible prose and note updates to new prose.
    _write_archive(
        archive,
        [
            Conversation(
                provider="chatgpt",
                source_id="alpha",
                title="Synthetic Alpha",
                messages=[Message(role="user", text="short")],
            ),
            Conversation(
                provider="chatgpt",
                source_id="delta",
                title="Synthetic Delta",
                messages=[Message(role="user", text=_prose("delta-added"))],
            ),
        ],
    )
    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("note-interrupted"), encoding="utf-8"
    )

    real_index_blocks = Library.index_blocks

    def fail_index_blocks(self: Library, **kwargs: Any) -> dict[str, Any]:
        raise KeyboardInterrupt("simulated interrupt before reindex")

    monkeypatch.setattr(Library, "index_blocks", fail_index_blocks)
    with pytest.raises(KeyboardInterrupt):
        refresh_library(manifest, project_root=project, store_root=store)
    monkeypatch.undo()

    state = json.loads((store / DIRECTORY / REFRESH_STATE).read_text(encoding="utf-8"))
    assert state["state"] == "interrupted"
    assert state["exports_cleared"] is False
    assert current_generation(store) == generation

    recovered = refresh_library(manifest, project_root=project, store_root=store)
    assert recovered["snapshot"] == 2
    assert verify_candidate(generation)["snapshot"] == 2
    with Library(db_path) as library:
        assert library.verify(full=True) == []
        assert library.search("alpha-initial", unit="passage")["total"] == 0
        assert library.search("delta-added", unit="passage")["total"] == 1
        assert library.search("note-interrupted", unit="passage")["total"] == 1
        assert library.search("short")["total"] == 1

    # 2. Crash during export after clear_export_files deleted vault/.
    _write_archive(
        archive,
        [
            Conversation(
                provider="chatgpt",
                source_id="epsilon",
                title="Synthetic Epsilon",
                messages=[Message(role="user", text=_prose("epsilon-added"))],
            )
        ],
    )

    def fail_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("simulated export crash")

    monkeypatch.setattr(library_build.library_export, "export_library", fail_export)
    with pytest.raises(RuntimeError, match="simulated export crash"):
        refresh_library(manifest, project_root=project, store_root=store)
    monkeypatch.undo()

    state = json.loads((store / DIRECTORY / REFRESH_STATE).read_text(encoding="utf-8"))
    assert state["state"] == "interrupted"
    assert state["phase"] == "exporting"
    assert state["exports_cleared"] is True
    assert not (generation / "vault").exists()

    recovered_export = refresh_library(manifest, project_root=project, store_root=store)
    assert recovered_export["snapshot"] == 3
    assert (generation / "vault" / "Home.md").is_file()
    assert verify_candidate(generation)["snapshot"] == 3

    # 3. Crash after writing new report.json before replacing current.json.
    real_private_json = library_build.private_json

    def fail_pointer_write(path: Path, value: Any) -> None:
        if path.name == POINTER:
            raise OSError("simulated pointer crash")
        real_private_json(path, value)

    monkeypatch.setattr(library_build, "private_json", fail_pointer_write)
    with pytest.raises(OSError, match="simulated pointer crash"):
        refresh_library(manifest, project_root=project, store_root=store)
    monkeypatch.undo()

    state = json.loads((store / DIRECTORY / REFRESH_STATE).read_text(encoding="utf-8"))
    assert state["state"] == "interrupted"
    assert state["phase"] == "publishing"
    # Readers still work cleanly without hash mismatch during interrupted publish!
    assert current_generation(store) == generation

    recovered_pub = refresh_library(manifest, project_root=project, store_root=store)
    assert recovered_pub["snapshot"] == 4
    final_state = json.loads((store / DIRECTORY / REFRESH_STATE).read_text(encoding="utf-8"))
    assert final_state["state"] == "published" and final_state["phase"] == "published"
    assert verify_candidate(generation)["snapshot"] == 4
    assert real_index_blocks is Library.index_blocks


def test_refresh_reindexes_only_dirty_uids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, store, archive, documents, manifest, _ = _publish_initial(tmp_path)
    _write_archive(
        archive,
        [
            Conversation(
                provider="chatgpt",
                source_id="alpha",
                title="Synthetic Alpha",
                messages=[Message(role="user", text=_prose("alpha-initial"))],
            ),
            Conversation(
                provider="chatgpt",
                source_id="beta",
                title="Synthetic Beta",
                messages=[Message(role="user", text=_prose("beta-new"))],
            ),
        ],
    )
    recorded_calls: list[list[str] | None] = []
    original = Library.index_blocks

    def spy_index_blocks(
        self: Library, *, check_callback: Any = None, uids: list[str] | None = None
    ) -> dict[str, Any]:
        recorded_calls.append(uids)
        return original(self, check_callback=check_callback, uids=uids)

    monkeypatch.setattr(Library, "index_blocks", spy_index_blocks)
    refresh_library(manifest, project_root=project, store_root=store)
    assert recorded_calls == [["chatgpt-beta"]]


@pytest.mark.parametrize("profile", ["none", "cards", "full"])
def test_refresh_vault_profiles_and_switching(tmp_path: Path, profile: str) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(
        tmp_path, vault_profile=profile
    )
    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose(f"updated-{profile}"), encoding="utf-8"
    )
    refreshed = refresh_library(manifest, project_root=project, store_root=store)
    assert refreshed["vault_profile"] == profile
    assert verify_candidate(generation)["vault_profile"] == profile
    if profile == "none":
        assert not (generation / "vault").exists()
    else:
        assert (generation / "vault" / "Home.md").is_file()

    target = "none" if profile != "none" else "cards"
    switched = refresh_library(
        manifest, project_root=project, store_root=store, vault_profile=target
    )
    assert switched["changed"] is True
    assert switched["vault_profile"] == target
    assert verify_candidate(generation)["vault_profile"] == target
    assert ((generation / "vault" / "Home.md").is_file()) is (target != "none")


def test_refresh_refuses_legacy_export_with_zettels_and_accepts_legacy_without(
    tmp_path: Path,
) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    # Replace export files with a legacy export (no reviewed Zettels) and matching report.
    clear_export_files(generation)
    with Library(generation / "library.sqlite") as library:
        export_library(library, generation, vault_profile="legacy")
    report = json.loads((generation / "report.json").read_text(encoding="utf-8"))
    report.pop("vault_profile", None)
    artifacts = {
        file.relative_to(generation).as_posix(): {
            "sha256": library_build.sha256_file(file),
            "bytes": file.stat().st_size,
        }
        for file in sorted(generation.rglob("*"))
        if file.is_file() and file.name not in {"report.json", "build-state.json"}
    }
    report["artifacts"] = artifacts
    report["artifact_bytes"] = sum(item["bytes"] for item in artifacts.values())
    (generation / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    pointer = json.loads((store / DIRECTORY / POINTER).read_text(encoding="utf-8"))
    pointer["report_sha256"] = library_build.sha256_file(generation / "report.json")
    (store / DIRECTORY / POINTER).write_text(
        json.dumps(pointer, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("legacy-ok"), encoding="utf-8"
    )
    refreshed = refresh_library(manifest, project_root=project, store_root=store)
    assert refreshed["vault_profile"] == "legacy"

    # If the legacy export declares reviewed Zettels, refresh refuses before mutating the store.
    export_manifest = json.loads((generation / "export-manifest.json").read_text(encoding="utf-8"))
    export_manifest["zettels"] = 1
    (generation / "export-manifest.json").write_text(json.dumps(export_manifest))
    with pytest.raises(ValueError, match="reviewed Zettels"):
        refresh_library(manifest, project_root=project, store_root=store)


def test_refresh_guards_tamper_and_history_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, _, documents, manifest = _setup_fixture(tmp_path)

    # Unpublished store creates neither lock nor state file.
    with pytest.raises(ValueError, match="no library generation"):
        refresh_library(manifest, project_root=project, store_root=store)
    assert not (store / DIRECTORY / "publication.lock").exists()
    assert not (store / DIRECTORY / REFRESH_STATE).exists()

    # Git-visible store is refused before creating lock files.
    git_store = tmp_path / "git-repo" / "store"
    git_store.mkdir(parents=True)
    subprocess.run(["git", "-C", str(git_store.parent), "init", "-q"], check=True)
    with pytest.raises(CorpusStoreError, match="Git-visible|registration"):
        refresh_library(manifest, project_root=project, store_root=git_store)
    assert not (git_store / DIRECTORY / "publication.lock").exists()

    # Publish a valid generation.
    built = build_library(manifest, project_root=project, store_root=store)
    generation = Path(built["generation"])
    publish_library(generation, project_root=project, store_root=store)

    # Reject resume manifest fields.
    with pytest.raises(ValueError, match="resume"):
        refresh_library(
            {**manifest, "resume_generation": str(generation), "resume_mode": "indexed"},
            project_root=project,
            store_root=store,
        )

    # Reject held publication.lock.
    lock_fd = os.open(store / DIRECTORY / "publication.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(ValueError, match="another library publication or refresh"):
                refresh_library(manifest, project_root=project, store_root=store)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)

    # Reject v1 schema database without mutating it or creating history/.
    with Library(generation / "library.sqlite", writable=True) as lib:
        lib.connection.execute(
            "UPDATE meta SET value=? WHERE key='schema'", (LEGACY_LIBRARY_SCHEMA,)
        )
        lib.connection.commit()
    v1_report = json.loads((generation / "report.json").read_text(encoding="utf-8"))
    v1_report["artifacts"]["library.sqlite"] = {
        "sha256": library_build.sha256_file(generation / "library.sqlite"),
        "bytes": (generation / "library.sqlite").stat().st_size,
    }
    (generation / "report.json").write_text(
        json.dumps(v1_report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    v1_pointer = json.loads((store / DIRECTORY / POINTER).read_text(encoding="utf-8"))
    v1_pointer["report_sha256"] = library_build.sha256_file(generation / "report.json")
    (store / DIRECTORY / POINTER).write_text(
        json.dumps(v1_pointer, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="v2 library"):
        refresh_library(manifest, project_root=project, store_root=store)
    assert not (generation / HISTORY).exists()
    assert not (generation / "library.sqlite-wal").exists()

    with Library(generation / "library.sqlite", writable=True) as lib:
        lib.connection.execute(
            "UPDATE meta SET value='cce.knowledge-library.v2' WHERE key='schema'"
        )
        lib.connection.commit()
    v1_report["artifacts"]["library.sqlite"] = {
        "sha256": library_build.sha256_file(generation / "library.sqlite"),
        "bytes": (generation / "library.sqlite").stat().st_size,
    }
    (generation / "report.json").write_text(
        json.dumps(v1_report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    v1_pointer["report_sha256"] = library_build.sha256_file(generation / "report.json")
    (store / DIRECTORY / POINTER).write_text(
        json.dumps(v1_pointer, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    # History pruning keeps at most MAX_SNAPSHOT_HISTORY snapshots.
    monkeypatch.setattr(library_build, "MAX_SNAPSHOT_HISTORY", 2)
    for step in range(4):
        (documents / "note.md").write_text(
            "# Synthetic Note\n\n" + _prose(f"history-{step}"), encoding="utf-8"
        )
        refresh_library(manifest, project_root=project, store_root=store)
    assert len(list((generation / HISTORY).glob("snapshot-*.json"))) == 2

    # Tamper detection on refreshed generation.
    (generation / "agent-entry.md").write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        verify_candidate(generation)


def test_prune_retired_and_subsequent_candidate_build_resets_wal(tmp_path: Path) -> None:
    project, store, _, documents, manifest, gen1 = _publish_initial(tmp_path)
    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("second-gen"), encoding="utf-8"
    )
    gen2 = Path(build_library(manifest, project_root=project, store_root=store)["generation"])
    publish_library(gen2, project_root=project, store_root=store)
    assert len(list((store / DIRECTORY / "generations").iterdir())) == 2

    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("in-place-after-gen2"), encoding="utf-8"
    )
    refreshed = refresh_library(
        manifest, project_root=project, store_root=store, prune_retired=True
    )
    assert [item["generation"] for item in refreshed["retired"]] == [gen1.name]
    assert refreshed["prune_errors"] == []
    assert list((store / DIRECTORY / "generations").iterdir()) == [gen2]

    # A subsequent staged build_library from the WAL-mode published store must reset to DELETE mode.
    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("gen3-from-wal"), encoding="utf-8"
    )
    gen3 = Path(build_library(manifest, project_root=project, store_root=store)["generation"])
    with sqlite3.connect(f"file:{gen3 / 'library.sqlite'}?mode=ro", uri=True) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    assert verify_candidate(gen3)["complete"] is True
    assert not (gen3 / "library.sqlite-wal").exists()
    assert not (gen3 / "library.sqlite-shm").exists()


def test_cli_refresh_and_verify_end_to_end(tmp_path: Path, capsys: Any) -> None:
    project, store, _, documents, manifest, gen1 = _publish_initial(tmp_path)
    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("cli-gen2"), encoding="utf-8"
    )
    gen2 = Path(build_library(manifest, project_root=project, store_root=store)["generation"])
    assert publish_library(gen2, project_root=project, store_root=store)["changed"] is True

    (documents / "note.md").write_text(
        "# Synthetic Note\n\n" + _prose("cli-updated"), encoding="utf-8"
    )
    parser = build_parser()
    args = parser.parse_args(
        [
            "library",
            "refresh",
            "--store-root",
            str(store),
            "--project-root",
            str(project),
            "--prune-retired",
        ]
    )
    assert handle_library(args) == 0
    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert receipt["generation"] == str(gen2)
    assert receipt["snapshot"] == 2
    assert len(receipt["retired"]) == 1
    assert list((store / DIRECTORY / "generations").iterdir()) == [gen2]
    assert str(tmp_path) not in captured.err

    verify_args = parser.parse_args(
        ["library", "verify", "--store-root", str(store), "--project-root", str(project)]
    )
    assert handle_library(verify_args) == 0
    verify_receipt = json.loads(capsys.readouterr().out)
    assert verify_receipt["valid"] is True

    # Resume-only sources.json cannot be used as the implicit refresh manifest.
    sources_path = gen2 / "sources.json"
    bad_sources = json.loads(sources_path.read_text(encoding="utf-8"))
    bad_sources["resume_generation"] = str(gen2)
    sources_path.write_text(json.dumps(bad_sources), encoding="utf-8")
    with pytest.raises(ValueError, match="resume manifest"):
        load_published_manifest(store)

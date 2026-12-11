"""Synthetic tests for explicit in-place incremental library refresh."""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import sqlite3
import subprocess
import time
import zlib
from argparse import Namespace
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import Any

import pytest

from conversation_corpus_engine import (
    archive_read_library,
    attribution_commands,
    library_build,
    library_commands,
    library_lease,
    library_mcp,
    library_serve,
)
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
from conversation_corpus_engine.library_commands import handle_library, open_library
from conversation_corpus_engine.library_export import (
    clear_export_files,
    export_library,
    verify_export,
)
from conversation_corpus_engine.library_store import LEGACY_LIBRARY_SCHEMA, Library
from conversation_corpus_engine.mcp_server import CceMcpServer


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


def test_refresh_lease_waits_for_existing_readers_and_refuses_new_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, _, _, manifest, generation = _publish_initial(tmp_path)

    with monkeypatch.context() as patch:
        patch.setattr(library_lease, "READER_DRAIN_SECONDS", 0.05)
        _, reader = open_library(store)
        with reader, pytest.raises(ValueError, match="readers did not close"):
            refresh_library(manifest, project_root=project, store_root=store)
    assert not (store / DIRECTORY / REFRESH_STATE).exists()

    def wait_for_writer() -> None:
        _, reader = open_library(store)
        with reader:
            reader_ready.set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    _, newcomer = open_library(store)
                except library_lease.RefreshInProgress:
                    # The writer is waiting for precisely this lease. Existing readers stay usable.
                    assert reader.search("alpha-initial")["total"] == 1
                    return
                newcomer.close()
                time.sleep(0.01)
            pytest.fail("refresh did not gate new readers")

    def during_refresh(event: dict[str, Any]) -> None:
        if event["stage"] == "ingest":
            with pytest.raises(library_lease.RefreshInProgress, match="refresh in progress"):
                open_library(store)
            with pytest.raises(library_lease.RefreshInProgress):
                archive_read_library.open_target(generation / "library.sqlite")

    reader_ready = Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        existing = executor.submit(wait_for_writer)
        assert reader_ready.wait(3)
        result = refresh_library(
            manifest, project_root=project, store_root=store, progress=during_refresh
        )
        existing.result(timeout=3)
    assert result["snapshot"] == 2
    _, reader = open_library(store)
    reader.close()


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "case-probe"
    probe.touch()
    try:
        return (directory / "CASE-PROBE").exists()
    finally:
        probe.unlink()


_MISCASED = [
    ("library-all", "LIBRARY-ALL"),
    ("generations", "Generations"),
    ("library-all/generations", "Library-All/GENERATIONS"),
]


@pytest.mark.parametrize(("canonical", "variant"), _MISCASED)
def test_miscased_generation_path_takes_the_reader_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, canonical: str, variant: str
) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive volume")
    _, store, _, _, _, generation = _publish_initial(tmp_path)
    miscased = Path(str(generation).replace(f"/{canonical}/", f"/{variant}/"))
    database = miscased / "library.sqlite"
    assert miscased != generation and database.is_file()

    monkeypatch.setattr(library_lease, "READER_DRAIN_SECONDS", 0.05)
    reader, *_ = archive_read_library.open_target(database)
    with (
        reader,
        pytest.raises(ValueError, match="readers did not close"),
        library_lease.refresh_lease(store / DIRECTORY),
    ):
        pytest.fail("the mis-cased reader held no lease")

    with library_lease.refresh_lease(store / DIRECTORY):
        for target in (database, miscased, store / "LIBRARY-ALL"):
            with pytest.raises(library_lease.RefreshInProgress):
                archive_read_library.open_target(target)
        with pytest.raises(library_lease.RefreshInProgress):
            archive_read_library.locate(miscased)
        with (
            pytest.raises(library_lease.RefreshInProgress),
            library_lease.read_generation_lease(miscased),
        ):
            pytest.fail("the mis-cased generation was not leased")
    assert library_lease.generation_store(database) == store / DIRECTORY


@pytest.mark.parametrize(("canonical", "variant"), _MISCASED)
def test_miscased_generation_path_refuses_an_interrupted_refresh(
    tmp_path: Path, canonical: str, variant: str
) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive volume")
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    (documents / "note.md").write_text("# Note\n\n" + _prose("pending-change"), encoding="utf-8")

    def interrupt(event: dict[str, Any]) -> None:
        if event["stage"] == "index_blocks":
            raise RuntimeError("synthetic interruption")

    with pytest.raises(RuntimeError, match="synthetic interruption"):
        refresh_library(manifest, project_root=project, store_root=store, progress=interrupt)

    miscased = Path(str(generation).replace(f"/{canonical}/", f"/{variant}/"))
    for target in (generation, miscased):
        with pytest.raises(library_lease.RefreshInProgress):
            archive_read_library.open_target(target / "library.sqlite")
        with (
            pytest.raises(library_lease.RefreshInProgress),
            library_lease.read_generation_lease(target),
        ):
            pytest.fail("the pending generation was readable")


def test_distinct_case_variant_directory_is_not_a_published_generation(tmp_path: Path) -> None:
    if _case_insensitive(tmp_path):
        pytest.skip("needs a case-sensitive volume")
    (tmp_path / DIRECTORY / "generations").mkdir(parents=True)
    other = tmp_path / "LIBRARY-ALL" / "generations" / "unrelated"
    other.mkdir(parents=True)
    assert library_lease.generation_store(other / "library.sqlite") is None


def test_unclassifiable_generation_path_is_not_read_without_a_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Path, other: Path) -> bool:
        raise PermissionError("synthetic stat refusal")

    monkeypatch.setattr(Path, "samefile", refuse)
    with pytest.raises(PermissionError, match="synthetic stat refusal"):
        library_lease.read_generation_lease(tmp_path / "library.sqlite")


def test_new_generation_publication_keeps_readers_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, _, documents, manifest, first = _publish_initial(tmp_path)
    (documents / "note.md").write_text("# Note\n\n" + _prose("second-generation"), encoding="utf-8")
    second = Path(build_library(manifest, project_root=project, store_root=store)["generation"])
    private_json = library_build.private_json

    def observe_pointer_write(path: Path, value: Any) -> None:
        if path.name == POINTER:
            generation, reader = open_library(store)
            with reader:
                assert generation == first
                assert reader.search("second-generation")["total"] == 0
        private_json(path, value)

    monkeypatch.setattr(library_build, "private_json", observe_pointer_write)
    _, existing = open_library(store)
    with existing:
        publish_library(second, project_root=project, store_root=store)
        generation, newcomer = open_library(store)
        with newcomer:
            assert generation == second
            assert newcomer.search("second-generation")["total"] == 1
        assert existing.search("second-generation")["total"] == 0


@pytest.mark.parametrize("refreshed", [False, True])
def test_reader_lease_needs_no_store_write_access(tmp_path: Path, refreshed: bool) -> None:
    project, store, _, _, manifest, generation = _publish_initial(tmp_path)
    if refreshed:
        refresh_library(manifest, project_root=project, store_root=store)
    directories = [store / DIRECTORY, generation]
    for directory in directories:
        directory.chmod(0o500)
    try:
        _, library = open_library(store)
        with library:
            assert library.search("alpha-initial")["total"] == 1
        assert (store / DIRECTORY / library_lease.WRITER_INTENT).exists() is refreshed
    finally:
        for directory in directories:
            directory.chmod(0o700)


def _assert_published_reads_unavailable(
    store: Path, capsys: Any, server: Any, *, uid: str = "chatgpt-alpha"
) -> None:
    for action, operand in (("read", uid), ("search", "alpha-initial")):
        args = build_parser().parse_args(["library", action, operand, "--store-root", str(store)])
        assert handle_library(args) == 2
        assert "refresh in progress" in capsys.readouterr().err
    mcp = CceMcpServer(library_store_root=store)
    for tool, arguments in (
        (library_mcp.READ_TOOL, {"uid": uid}),
        (library_mcp.SEARCH_TOOL, {"query": "alpha-initial"}),
    ):
        response = mcp.call_tool(tool, arguments)
        assert response["isError"] is True
        assert "refresh in progress" in response["structuredContent"]["error"]
    for target in (store, store / DIRECTORY):
        with pytest.raises(ValueError, match="refresh in progress"):
            archive_read_library.locate(target)
        with pytest.raises(ValueError, match="refresh in progress"):
            archive_read_library.open_target(target)
    for target in (None, store, current_generation(store) / "library.sqlite"):
        args = Namespace(library=target, store_root=store)
        with pytest.raises(ValueError, match="refresh in progress"):
            attribution_commands._open_target(args)  # noqa: SLF001
    port = server.server_address[1]
    for path in (f"/api/read/{uid}", "/api/search?q=alpha-initial"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            assert response.status == 503
            assert b"refresh in progress" in response.read()
        finally:
            conn.close()


@pytest.fixture
def published_server() -> Iterator[Callable[[Path], ThreadingHTTPServer]]:
    running: list[tuple[ThreadingHTTPServer, Thread]] = []

    def start(store: Path) -> ThreadingHTTPServer:
        server, thread = library_serve.start_in_thread(store)
        running.append((server, thread))
        return server

    yield start
    for server, thread in running:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_refresh_recovers_after_mid_ingest_export_and_publish_interruptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, published_server: Any
) -> None:
    project, store, archive, documents, manifest, generation = _publish_initial(
        tmp_path, vault_profile="cards"
    )
    db_path = generation / "library.sqlite"

    server = published_server(store)
    pointer_path = store / DIRECTORY / POINTER
    initial_pointer = pointer_path.read_bytes()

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

    assert pointer_path.read_bytes() == initial_pointer
    _assert_published_reads_unavailable(store, capsys, server)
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

    _assert_published_reads_unavailable(store, capsys, server)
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
    _assert_published_reads_unavailable(store, capsys, server)
    # Refresh can still resolve the generation to recover.
    assert current_generation(store) == generation

    recovered_pub = refresh_library(manifest, project_root=project, store_root=store)
    assert recovered_pub["snapshot"] == 4
    final_state = json.loads((store / DIRECTORY / REFRESH_STATE).read_text(encoding="utf-8"))
    assert final_state["state"] == "published" and final_state["phase"] == "published"
    assert verify_candidate(generation)["snapshot"] == 4
    assert real_index_blocks is Library.index_blocks


@pytest.mark.parametrize("publish_candidate", [False, True])
def test_interruption_after_pointer_commit_allows_readers_and_future_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publish_candidate: bool
) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    private_json = library_build.private_json

    def fail_after_pointer(path: Path, value: Any) -> None:
        if path.name == REFRESH_STATE and value["phase"] == "published":
            raise OSError("simulated stop after pointer commit")
        private_json(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(library_build, "private_json", fail_after_pointer)
        with pytest.raises(OSError, match="after pointer commit"):
            refresh_library(manifest, project_root=project, store_root=store)
    root = store / DIRECTORY
    state = json.loads((root / REFRESH_STATE).read_text(encoding="utf-8"))
    pointer = json.loads((root / POINTER).read_text(encoding="utf-8"))
    assert state["phase"] == "publishing"
    assert pointer["report_sha256"] == state["report_sha256"]
    resolved, reader = open_library(store)
    with reader:
        assert resolved == generation
        assert reader.search("alpha-initial")["total"] == 1
    if publish_candidate:
        (documents / "note.md").write_text(
            "# Note\n\n" + _prose("later-candidate"), encoding="utf-8"
        )
        candidate = Path(
            build_library(manifest, project_root=project, store_root=store)["generation"]
        )
        publish_library(candidate, project_root=project, store_root=store)
        resolved, reader = open_library(store)
        with reader:
            assert resolved == candidate
            assert reader.search("later-candidate")["total"] == 1
    else:
        assert refresh_library(manifest, project_root=project, store_root=store)["snapshot"] == 3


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

    # A registered store that later becomes Git-visible is refused before creating lock files.
    git_project = tmp_path / "git-project"
    git_store = tmp_path / "git-repo" / "store"
    git_project.mkdir()
    git_store.mkdir(parents=True)
    register_corpus_store(git_project, git_store)
    subprocess.run(["git", "-C", str(git_store.parent), "init", "-q"], check=True)
    with pytest.raises(CorpusStoreError, match="Git-visible"):
        refresh_library(manifest, project_root=git_project, store_root=git_store)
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


def _extra_documents(tmp_path: Path, manifest: dict[str, Any], tag: str) -> dict[str, Any]:
    extra = tmp_path / f"extra-{tag}"
    extra.mkdir()
    (extra / "added.md").write_text("# Added\n\n" + _prose(tag), encoding="utf-8")
    return {
        **manifest,
        "documents": [
            *manifest["documents"],
            {
                "id": f"extra-{tag}",
                "root": str(extra),
                "include": ["**/*.md"],
                "wing": "authored",
                "lane": "research",
                "kind": "document",
            },
        ],
    }


def _fail_pointer_write(monkeypatch: pytest.MonkeyPatch) -> None:
    real_private_json = library_build.private_json

    def fail(path: Path, value: Any) -> None:
        if path.name == POINTER:
            raise OSError("simulated pointer crash")
        real_private_json(path, value)

    monkeypatch.setattr(library_build, "private_json", fail)


def _refresh_cli(store: Path, project: Path) -> int:
    args = build_parser().parse_args(
        ["library", "refresh", "--store-root", str(store), "--project-root", str(project)]
    )
    return handle_library(args)


def test_prune_retired_keeps_unpublished_and_failed_candidates(tmp_path: Path) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    (documents / "note.md").write_text("# Note\n\n" + _prose("staged-only"), encoding="utf-8")
    staged = Path(build_library(manifest, project_root=project, store_root=store)["generation"])
    failed = store / DIRECTORY / "generations" / "generation-failed-for-resume"
    failed.mkdir(mode=0o700)
    (failed / "build-state.json").write_text('{"state": "failed"}\n', encoding="utf-8")

    refreshed = refresh_library(
        manifest, project_root=project, store_root=store, prune_retired=True
    )
    assert refreshed["retired"] == []
    assert refreshed["prune_errors"] == []
    assert staged.is_dir() and verify_candidate(staged)["complete"] is True
    assert (failed / "build-state.json").is_file()
    assert current_generation(store) == generation


@pytest.mark.parametrize("history_written", [True, False])
def test_stop_around_snapshot_history_write_is_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history_written: bool
) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    (documents / "note.md").write_text("# Note\n\n" + _prose("after-history"), encoding="utf-8")
    real = library_build._write_snapshot_history  # noqa: SLF001

    def stop(*args: Any, **kwargs: Any) -> None:
        if history_written:
            real(*args, **kwargs)
        raise KeyboardInterrupt("simulated stop around the history write")

    with monkeypatch.context() as patch:
        patch.setattr(library_build, "_write_snapshot_history", stop)
        with pytest.raises(KeyboardInterrupt):
            refresh_library(manifest, project_root=project, store_root=store)
    assert refresh_library(manifest, project_root=project, store_root=store)["snapshot"] == 2
    assert len(list((generation / HISTORY).glob("snapshot-1-*.json"))) == 1
    assert verify_candidate(generation)["snapshot"] == 2


def test_verify_candidate_checks_refreshed_revision_payloads(tmp_path: Path) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    (documents / "note.md").write_text("# Note\n\n" + _prose("payload-check"), encoding="utf-8")
    refresh_library(manifest, project_root=project, store_root=store)
    assert verify_candidate(generation)["snapshot"] == 2
    connection = sqlite3.connect(generation / "library.sqlite")
    try:
        connection.execute("UPDATE objects SET payload=?", (zlib.compress(b"x"),))
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    with pytest.raises(ValueError, match="revision object hash mismatch"):
        verify_candidate(generation)


@pytest.mark.parametrize("column", ["title", "body"])
def test_verify_candidate_checks_refreshed_search_text(tmp_path: Path, column: str) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    (documents / "note.md").write_text("# Note\n\n" + _prose("search-check"), encoding="utf-8")
    refresh_library(manifest, project_root=project, store_root=store)
    assert verify_candidate(generation)["snapshot"] == 2
    connection = sqlite3.connect(generation / "library.sqlite")
    try:
        connection.execute(f"UPDATE record_fts SET {column}='fabricated'")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    with pytest.raises(ValueError, match="search text differs from its record"):
        verify_candidate(generation, full=True)
    # The next refresh must not carry the altered row forward.
    with pytest.raises(ValueError, match="search text differs from its record"):
        refresh_library(manifest, project_root=project, store_root=store)


def test_export_ledger_ignores_and_removes_a_torn_tail(tmp_path: Path) -> None:
    ledger = tmp_path / "owned"
    ledger.write_text("base.json\ncard/", encoding="utf-8")
    owned = library_build._read_export_owned(ledger)
    assert owned == {"base.json"}
    library_build._write_export_owned(ledger, owned)
    with library_build._export_owned_ledger(ledger) as record:
        record("card/alpha.json")
    assert library_build._read_export_owned(ledger) == {"base.json", "card/alpha.json"}


def test_refresh_refuses_inconsistent_passages_before_writing_its_journal(
    tmp_path: Path,
) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    (documents / "note.md").write_text("# Note\n\n" + _prose("passage-check"), encoding="utf-8")
    refresh_library(manifest, project_root=project, store_root=store)
    state_path = store / DIRECTORY / REFRESH_STATE
    journal = state_path.read_bytes()
    connection = sqlite3.connect(generation / "library.sqlite")
    try:
        connection.execute("UPDATE passage_fts SET body=body || ' altered'")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    (documents / "note.md").write_text("# Note\n\n" + _prose("after-tamper"), encoding="utf-8")
    with pytest.raises(ValueError, match="passage search text differs from its block"):
        refresh_library(manifest, project_root=project, store_root=store)
    # The refused refresh never began: the journal is the published one, byte for byte.
    assert state_path.read_bytes() == journal
    assert json.loads(journal)["state"] == "published"
    assert len(list((generation / HISTORY).glob("snapshot-2-*.json"))) == 0
    with pytest.raises(ValueError, match="passage search text differs from its block"):
        verify_candidate(generation, full=True)


def test_export_retry_keeps_unowned_files_and_recovers_partial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, archive, _, manifest, generation = _publish_initial(
        tmp_path, vault_profile="cards"
    )
    _write_archive(
        archive,
        [
            Conversation(
                provider="chatgpt",
                source_id="zeta",
                title="Synthetic Zeta",
                messages=[Message(role="user", text=_prose("zeta-added"))],
            )
        ],
    )
    real_text = library_build.library_export._Writer.text  # noqa: SLF001
    written: list[str] = []

    def stop_partway(self: Any, relative: str, chunks: Any) -> None:
        real_text(self, relative, chunks)
        written.append(relative)
        if len(written) == 3:
            raise KeyboardInterrupt("simulated stop partway through the export")

    with monkeypatch.context() as patch:
        patch.setattr(library_build.library_export._Writer, "text", stop_partway)  # noqa: SLF001
        with pytest.raises(KeyboardInterrupt):
            refresh_library(manifest, project_root=project, store_root=store)
    state = json.loads((store / DIRECTORY / REFRESH_STATE).read_text(encoding="utf-8"))
    assert state["phase"] == "exporting" and state["exports_cleared"] is True
    assert all((generation / relative).is_file() for relative in written)

    unrelated = generation / "notes.tmp"
    unrelated.write_text("kept", encoding="utf-8")
    with pytest.raises(ValueError, match=r"did not write: notes\.tmp"):
        refresh_library(manifest, project_root=project, store_root=store)
    assert unrelated.read_text(encoding="utf-8") == "kept"
    # The refusal came before cleanup, so the partial output is still there to recover.
    assert all((generation / relative).is_file() for relative in written)

    unrelated.unlink()
    assert refresh_library(manifest, project_root=project, store_root=store)["snapshot"] == 2
    assert verify_candidate(generation, full=True)["snapshot"] == 2
    assert not (store / DIRECTORY / library_build.REFRESH_EXPORT_OWNED).exists()
    with Library(generation / "library.sqlite") as library:
        assert library.search("zeta-added", unit="passage")["total"] == 1


def test_refresh_retry_removes_abandoned_receipt_temporaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, _, _, manifest, generation = _publish_initial(tmp_path)
    with monkeypatch.context() as patch:
        _fail_pointer_write(patch)
        with pytest.raises(OSError, match="simulated pointer crash"):
            refresh_library(manifest, project_root=project, store_root=store)
    # A stop inside private_json leaves its temporary beside the receipt it was replacing.
    (generation / f".report.json.{'a' * 32}.tmp").write_text("{", encoding="utf-8")
    history = next((generation / HISTORY).glob("snapshot-*.json"))
    (history.parent / f".{history.name}.{'b' * 32}.tmp").write_text("{", encoding="utf-8")
    unrelated = generation / "notes.tmp"
    unrelated.write_text("kept", encoding="utf-8")
    with pytest.raises(ValueError, match="notes.tmp"):
        refresh_library(manifest, project_root=project, store_root=store)
    unrelated.unlink()

    assert refresh_library(manifest, project_root=project, store_root=store)["snapshot"] == 2
    assert not list(generation.glob(".*.tmp"))
    assert not list((generation / HISTORY).glob(".*.tmp"))
    assert verify_candidate(generation)["snapshot"] == 2


def test_cli_implicit_manifest_is_bound_to_the_snapshot_selected_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    project, store, _, _, manifest, _ = _publish_initial(tmp_path)
    newer = _extra_documents(tmp_path, manifest, "published-meanwhile")
    real_load = library_commands.load_published_manifest
    published: list[Path] = []

    def load_then_publish_elsewhere(store_root: Path) -> dict[str, Any]:
        loaded = real_load(store_root)
        candidate = Path(build_library(newer, project_root=project, store_root=store)["generation"])
        publish_library(candidate, project_root=project, store_root=store)
        published.append(candidate)
        return loaded

    monkeypatch.setattr(library_commands, "load_published_manifest", load_then_publish_elsewhere)
    assert _refresh_cli(store, project) == 2
    assert "source manifest changed" in capsys.readouterr().err
    (candidate,) = published
    assert json.loads((candidate / "sources.json").read_text(encoding="utf-8")) == newer
    assert not (candidate / HISTORY).exists()
    assert not (store / DIRECTORY / REFRESH_STATE).exists()

    monkeypatch.undo()
    assert _refresh_cli(store, project) == 0
    capsys.readouterr()
    assert json.loads((candidate / "sources.json").read_text(encoding="utf-8")) == newer


def test_implicit_retry_uses_the_interrupted_attempts_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    project, store, _, _, manifest, generation = _publish_initial(tmp_path)
    newer = _extra_documents(tmp_path, manifest, "added-source")

    def stop(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt("simulated stop before the documents are read")

    with monkeypatch.context() as patch:
        patch.setattr(library_build, "iter_documents", stop)
        with pytest.raises(KeyboardInterrupt):
            refresh_library(newer, project_root=project, store_root=store)
    assert load_published_manifest(store) == newer
    assert _refresh_cli(store, project) == 0
    capsys.readouterr()
    assert json.loads((generation / "sources.json").read_text(encoding="utf-8")) == newer
    with Library(generation / "library.sqlite") as library:
        assert library.search("added-source", unit="passage")["total"] == 1


def test_implicit_retry_refuses_an_unrecoverable_pending_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, _, _, manifest, _ = _publish_initial(tmp_path)
    newer = _extra_documents(tmp_path, manifest, "unrecorded")

    def stop(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt("simulated stop before the documents are read")

    with monkeypatch.context() as patch:
        patch.setattr(library_build, "iter_documents", stop)
        with pytest.raises(KeyboardInterrupt):
            refresh_library(newer, project_root=project, store_root=store)
    # A journal written before pending manifests were recorded names only the manifest hash.
    state_path = store / DIRECTORY / REFRESH_STATE
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.pop("pending_manifest")
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ValueError, match="--manifest"):
        load_published_manifest(store)
    assert refresh_library(newer, project_root=project, store_root=store)["snapshot"] == 2


def test_retry_after_profile_switch_keeps_report_and_export_profile_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, _, _, manifest, generation = _publish_initial(tmp_path, vault_profile="cards")
    with monkeypatch.context() as patch:
        _fail_pointer_write(patch)
        with pytest.raises(OSError, match="simulated pointer crash"):
            refresh_library(manifest, project_root=project, store_root=store, vault_profile="none")
    refresh_library(manifest, project_root=project, store_root=store)
    report = verify_candidate(generation)
    export_manifest = json.loads((generation / "export-manifest.json").read_text(encoding="utf-8"))
    assert report["vault_profile"] == export_manifest["profile"]
    assert (generation / "vault" / "Home.md").is_file() is (report["vault_profile"] != "none")


def _make_legacy_published(store: Path, generation: Path) -> None:
    """Rewrite a published generation as a legacy export whose report names no profile."""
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


def test_legacy_profile_survives_an_interrupted_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, _, documents, manifest, generation = _publish_initial(tmp_path)
    _make_legacy_published(store, generation)
    (documents / "note.md").write_text("# Note\n\n" + _prose("legacy-retry"), encoding="utf-8")

    def fail_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("simulated export crash")

    with monkeypatch.context() as patch:
        patch.setattr(library_build.library_export, "export_library", fail_export)
        with pytest.raises(RuntimeError, match="simulated export crash"):
            refresh_library(manifest, project_root=project, store_root=store)
    assert not (generation / "export-manifest.json").exists()
    refreshed = refresh_library(manifest, project_root=project, store_root=store)
    assert refreshed["vault_profile"] == "legacy"
    assert verify_candidate(generation)["vault_profile"] == "legacy"


def test_rows_from_a_rejected_archive_scan_are_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, store, archive, _, manifest, generation = _publish_initial(tmp_path)
    alpha = Conversation(
        provider="chatgpt",
        source_id="alpha",
        title="Synthetic Alpha",
        messages=[Message(role="user", text=_prose("alpha-initial"))],
    )
    gamma = Conversation(
        provider="chatgpt",
        source_id="gamma",
        title="Synthetic Gamma",
        messages=[Message(role="user", text=_prose("gamma-rejected"))],
    )
    _write_archive(archive, [alpha, gamma])
    source = archive / "provider-chatgpt" / "collection-chatgpt-conversations.jsonl"
    real_put = Library.put

    def put_then_replace_source(self: Library, item: Conversation, **kwargs: Any) -> Any:
        result = real_put(self, item, **kwargs)
        if item.source_id == "gamma":
            # The producer atomically replaces the file without gamma after it was accepted.
            replacement = source.with_name("replacement.part")
            replacement.write_text(json.dumps(alpha.to_dict()) + "\n", encoding="utf-8")
            replacement.replace(source)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Library, "put", put_then_replace_source)
        with pytest.raises(ValueError, match="changed during read"):
            refresh_library(manifest, project_root=project, store_root=store)
    refresh_library(manifest, project_root=project, store_root=store)
    with Library(generation / "library.sqlite") as library:
        assert "chatgpt-gamma" not in {row["uid"] for row in library.rows()}
        assert library.search("gamma-rejected", unit="passage")["total"] == 0
        assert library.verify(full=True) == []

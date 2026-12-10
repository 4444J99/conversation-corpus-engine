"""The library bridge: a published generation becomes archive providers, one atom each."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conversation_corpus_engine import archive_read_library as bridge
from conversation_corpus_engine.archive_author import HUMAN, MACHINE, reconcile
from conversation_corpus_engine.archive_commands import open_context, reconcile_source
from conversation_corpus_engine.archive_ingest import (
    PROVIDER_SPECS,
    SOURCE_LIBRARY,
    ProviderDropRefused,
    ingest,
    iter_store,
    load_manifest,
    resolve_sources,
)
from conversation_corpus_engine.archive_model import (
    Conversation,
    Message,
    SourceTracker,
    sha256_file,
)
from conversation_corpus_engine.archive_search import build_search_store
from conversation_corpus_engine.archive_search import search as search_archive
from conversation_corpus_engine.corpus_store import register_corpus_store
from conversation_corpus_engine.library_lease import RefreshInProgress
from conversation_corpus_engine.library_store import Library

GENERATION = "generations/generation-test-aaaa"


def _conversation(
    provider: str,
    source_id: str,
    messages: list[Message],
    *,
    kind: str = "chat",
    wing: str = "ai",
    lane: str = "coding",
    **extra: Any,
) -> Conversation:
    return Conversation(
        provider=provider,
        source_id=source_id,
        title=f"{provider} {source_id}",
        created="2026-03-04T10:00:00Z",
        kind=kind,
        messages=messages,
        provenance={"source_file": f"{source_id}.json", "source_sha256": "a" * 64},
        extra={"wing": wing, "lane": lane, "body_status": "full", **extra},
    )


def _turn(role: str, text: str, channel: str, n: int, **meta: Any) -> Message:
    return Message(
        role=role,
        text=text,
        id=f"m{n}",
        channel=channel,
        ts=f"2026-03-04T10:0{n}:00Z",
        meta=meta,
    )


def _records() -> list[Conversation]:
    return [
        _conversation(
            "claudecode",
            "root-1",
            [
                _turn("user", "please refactor the parser", "typed", 1),
                _turn("user", "<system-reminder>stay brief</system-reminder>", "typed", 2),
                _turn("assistant", "done", "reply", 3),
                _turn("tool", "ok", "tool", 4, kind="tool"),
            ],
            session_kind="root",
        ),
        _conversation(
            "claudecode",
            "sub-1",
            [
                _turn("user", "research the thing and report back", "typed", 1),
                _turn("assistant", "reported", "reply", 2),
            ],
            session_kind="subagent",
        ),
        _conversation(
            "codex",
            "cx-1",
            [
                _turn("user", "# AGENTS.md instructions for /repo", "typed", 1),
                _turn("user", "run the tests", "typed", 2),
                _turn("assistant", "passed", "reply", 3),
            ],
            session_kind="root",
        ),
        _conversation(
            "applenotes",
            "note-1",
            [
                _turn("user", "grocery list", "typed", 1, source_field="body"),
                _turn("user", "eggs", "project", 2, table_order=0),
            ],
            kind="note",
            wing="authored",
            lane="notes",
        ),
        _conversation(
            "googledrive",
            "doc-1",
            [_turn("user", "a chapter draft", "typed", 1)],
            kind="document",
            wing="authored",
            lane="writing",
        ),
        _conversation(
            "documents",
            "file-authored",
            [_turn("user", "an essay the person wrote", "project", 1, kind="document")],
            kind="document",
            wing="authored",
            lane="research",
        ),
        _conversation(
            "documents",
            "file-memory",
            [_turn("user", "a remembered preference", "project", 1, kind="memory")],
            kind="memory",
            lane="support",
        ),
        _conversation(
            "documents",
            "file-plan",
            [_turn("user", "step one then step two", "project", 1, kind="plan")],
            kind="plan",
            lane="support",
        ),
        _conversation(
            "documents",
            "file-empty",
            [],
            kind="document",
            wing="authored",
            lane="writing",
            body_status="metadata_only",
        ),
        _conversation(
            "chatgpt",
            "page-1",
            [_turn("user", "a shared page question", "typed", 1)],
            kind="page",
            wing="ai",
            lane="conversations",
        ),
        _conversation(
            "chatgpt",
            "chat-1",
            [_turn("user", "not bridged: a plain chat", "typed", 1)],
            kind="chat",
            wing="ai",
            lane="conversations",
        ),
    ]


@pytest.fixture
def library_root(tmp_path: Path) -> Path:
    root = tmp_path / "library-all"
    database = root / GENERATION / "library.sqlite"
    database.parent.mkdir(parents=True)
    with Library.create(database) as library:
        for record in _records():
            library.put(record)
    (root / "current.json").write_text(
        json.dumps(
            {
                "generation": GENERATION,
                "record_fingerprint": "r" * 64,
                "evidence_fingerprint": "e" * 64,
                "report_sha256": "p" * 64,
            }
        ),
        encoding="utf-8",
    )
    return root


def _ingest(archive_env, library_root: Path, providers: list[str], **kwargs: Any) -> dict:
    return ingest(
        export_root=archive_env.export,
        paths=archive_env.paths,
        authorization=archive_env.auth,
        providers=providers,
        library_root=library_root,
        **kwargs,
    )


def test_locate_resolves_a_pointer_a_store_folder_and_a_bare_generation(
    library_root: Path,
) -> None:
    database = library_root / GENERATION / "library.sqlite"
    assert bridge.locate(library_root)[0] == database
    assert bridge.locate(library_root.parent)[0] == database  # the folder holding library-all
    assert bridge.locate(database.parent) == (database, None)
    assert bridge.detect(library_root) and not bridge.detect(library_root / "nowhere")


def test_every_library_family_is_a_provider_that_reads_the_library_root() -> None:
    names = {family.name for family in bridge.FAMILIES}
    assert names == {
        "claudecode",
        "codex",
        "opencode",
        "antigravity",
        "geminicli",
        "copilotcli",
        "applenotes",
        "googledrive",
        "documents",
        "agentmemory",
        "agentplans",
        "webcapture",
    }
    assert all(PROVIDER_SPECS[name].source == SOURCE_LIBRARY for name in names)


def test_resolve_sources_hands_a_library_family_the_library_root(
    tmp_path: Path, library_root: Path
) -> None:
    export = tmp_path / "export"
    sources = resolve_sources(export, ["codex", "chatgpt"], library_root=library_root)
    assert sources["codex"] == library_root.resolve()
    assert sources["chatgpt"] == (export / "chatgpt").resolve()
    other = tmp_path / "elsewhere"
    assert resolve_sources(export, ["codex"], {"codex": other}, library_root)["codex"] == (
        other.resolve()
    )


def test_a_coding_session_lands_as_turns_with_an_author_a_provider_and_a_kind(
    archive_env, library_root: Path
) -> None:
    manifest = _ingest(archive_env, library_root, ["claudecode", "codex"])
    claude = manifest["providers"]["claudecode"]
    assert (claude["conversations"], claude["messages"]) == (2, 6)
    assert claude["kinds"] == {"session": 2}
    # root-1: one typed prompt is human; the reminder, reply and tool are machine; sub-1's prompt
    # was written by the parent agent, so it is machine too.
    assert claude["authors"] == {HUMAN: 1, MACHINE: 5}
    assert claude["author_basis"] == {
        "human": {"typed": 1},
        "machine": {"injected:system-reminder": 1, "subagent-prompt": 1},
    }
    codex = manifest["providers"]["codex"]
    assert codex["authors"] == {HUMAN: 1, MACHINE: 2}
    assert codex["author_basis"]["machine"] == {"harness-text": 1}
    for info in (claude, codex):
        assert reconcile(info["authors"], info["messages"]) == []
        assert reconcile_source("x", info) == []
    stored = {c.uid: c for c in iter_store(archive_env.paths, ["claudecode"])}
    assert set(stored) == {"claudecode-root-1", "claudecode-sub-1"}
    root = stored["claudecode-root-1"]
    assert [(m.channel, m.author) for m in root.messages] == [
        ("typed", HUMAN),
        ("system", MACHINE),
        ("reply", MACHINE),
        ("tool", MACHINE),
    ]
    assert root.provenance["library_uid"] == "claudecode-root-1"
    assert root.provenance["bridge_reader"] == bridge.READER
    assert root.extra["library"]["wing"] == "ai"


def test_notes_and_drive_are_the_persons_including_table_cells(
    archive_env, library_root: Path
) -> None:
    manifest = _ingest(archive_env, library_root, ["applenotes", "googledrive"])
    notes = manifest["providers"]["applenotes"]
    assert notes["kinds"] == {"note": 1}
    assert notes["authors"] == {HUMAN: 2, MACHINE: 0}
    assert notes["turn_channels"] == {"typed": 1, "written": 1}
    drive = manifest["providers"]["googledrive"]
    assert (drive["kinds"], drive["authors"]) == ({"document": 1}, {HUMAN: 1, MACHINE: 0})
    # A Drive document is `written` by contract, not `typed` (#95); author unchanged.
    assert drive["turn_channels"] == {"written": 1}


def test_the_librarys_documents_split_by_who_wrote_them(archive_env, library_root: Path) -> None:
    manifest = _ingest(archive_env, library_root, ["documents", "agentmemory", "agentplans"])
    documents = manifest["providers"]["documents"]
    # The authored essay is human text; the metadata-only file is a conversation with no turn.
    assert (documents["conversations"], documents["messages"]) == (2, 1)
    assert documents["empty_conversations"] == 1
    assert documents["authors"] == {HUMAN: 1, MACHINE: 0}
    assert documents["turn_channels"] == {"written": 1}
    memory = manifest["providers"]["agentmemory"]
    assert (memory["kinds"], memory["authors"]) == ({"memory": 1}, {HUMAN: 0, MACHINE: 1})
    plans = manifest["providers"]["agentplans"]
    assert (plans["kinds"], plans["authors"]) == ({"plan": 1}, {HUMAN: 0, MACHINE: 1})
    family_names = ["documents", "agentmemory", "agentplans"]
    assert sum(len(list(iter_store(archive_env.paths, [name]))) for name in family_names) == 4


def test_the_library_pages_join_chatgpt_but_a_plain_chat_is_not_bridged(
    archive_env, library_root: Path
) -> None:
    base = ingest(
        export_root=archive_env.export,
        paths=archive_env.paths,
        authorization=archive_env.auth,
        providers=["chatgpt"],
    )["providers"]["chatgpt"]
    manifest = _ingest(archive_env, library_root, ["chatgpt"])
    info = manifest["providers"]["chatgpt"]
    assert info["conversations"] == base["conversations"] + 1
    assert info["kinds"].get("page") == 1
    assert info["reader_counters"]["library_records"] == 1
    assert reconcile_source("chatgpt", info) == []
    assert "chatgpt-chat-1" not in {c.uid for c in iter_store(archive_env.paths, ["chatgpt"])}


def test_the_manifest_binds_the_generation_and_holds_the_ingest_to_its_counts(
    archive_env, library_root: Path
) -> None:
    manifest = _ingest(archive_env, library_root, ["codex"])
    info = manifest["providers"]["codex"]
    read = "\n".join(info["channels"]["read"])
    assert GENERATION in read and "r" * 64 in read and "p" * 64 in read
    assert set(info["source_files"]) == {"current.json", f"{GENERATION}/library.sqlite"}
    assert info["reader_counters"]["library_records"] == info["reader_counters"]["bridge_records"]
    broken = {**info, "conversations": info["conversations"] - 1}
    problems = reconcile_source("codex", broken)
    assert problems and "library record" in problems[0]
    short = {
        **info,
        "reader_counters": {**info["reader_counters"], "bridge_messages": 1},
    }
    assert "read 1 messages of the" in reconcile_source("codex", short)[0]


def test_a_family_without_a_library_is_absent_not_an_error(archive_env, tmp_path: Path) -> None:
    manifest = ingest(
        export_root=archive_env.export,
        paths=archive_env.paths,
        authorization=archive_env.auth,
        providers=["codex"],
        library_root=tmp_path / "no-library-here",
    )
    assert manifest["providers"]["codex"]["status"] == "absent"


def test_merge_keeps_the_providers_a_call_does_not_read(archive_env, library_root: Path) -> None:
    _ingest(archive_env, library_root, ["codex"])
    merged = _ingest(archive_env, library_root, ["applenotes"], merge=True)
    ok = {name for name, info in merged["providers"].items() if info["status"] == "ok"}
    assert ok == {"codex", "applenotes"}
    assert merged["totals"]["conversations"] == 1 + 1
    assert load_manifest(archive_env.paths) == merged
    with pytest.raises(ProviderDropRefused, match="--drop-providers"):
        _ingest(archive_env, library_root, ["applenotes"])
    replaced = _ingest(archive_env, library_root, ["applenotes"], drop_providers=True)
    assert set(replaced["providers"]) == {"applenotes"}


def _store_bytes(paths) -> dict[str, bytes]:
    return {
        str(path.relative_to(paths.root)): path.read_bytes()
        for path in paths.root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("provider", ["chatgpt", "codex"])
def test_merge_refuses_omitted_library_before_changing_any_provider(
    archive_env, library_root: Path, provider: str
) -> None:
    _ingest(archive_env, library_root, [provider])
    before = _store_bytes(archive_env.paths)
    with pytest.raises(ValueError, match="library.*allow-input-loss"):
        ingest(
            export_root=archive_env.export,
            paths=archive_env.paths,
            authorization=archive_env.auth,
            providers=["claude", provider],
            merge=True,
        )
    assert _store_bytes(archive_env.paths) == before


def test_merge_input_loss_requires_an_explicit_override(archive_env, library_root: Path) -> None:
    _ingest(archive_env, library_root, ["chatgpt"])
    manifest = ingest(
        export_root=archive_env.export,
        paths=archive_env.paths,
        authorization=archive_env.auth,
        providers=["chatgpt"],
        merge=True,
        allow_input_loss=True,
    )
    assert manifest["build_options"]["allow_input_loss"] is True
    assert manifest["providers"]["chatgpt"]["kinds"].get("page", 0) == 0


def test_library_input_binds_database_and_generation(archive_env, library_root: Path) -> None:
    info = _ingest(archive_env, library_root, ["chatgpt"])["providers"]["chatgpt"]
    database = library_root / GENERATION / "library.sqlite"
    library_inputs = [item for item in info["inputs"] if item["origin"] == "library_generation"]
    assert {item["source_file"] for item in library_inputs} == {"current.json", "library.sqlite"}
    bound_database = next(
        item for item in library_inputs if item["source_file"] == "library.sqlite"
    )
    assert bound_database["sha256"] == sha256_file(database)
    assert bound_database["size_bytes"] == database.stat().st_size
    assert info["library_generation"]["generation"] == GENERATION
    assert info["library_generation"]["record_fingerprint"] == "r" * 64
    assert info["library_uids"] == ["chatgpt-page-1"]
    assert info["build_options"]["library_root"] == str(library_root.resolve())
    record = next(c for c in iter_store(archive_env.paths, ["chatgpt"]) if c.kind == "page")
    assert record.provenance["source_origin"] == "library_generation"
    assert record.provenance["library_database_sha256"] == sha256_file(database)


def test_merge_refuses_a_generation_that_drops_previous_bridged_ids(
    archive_env, library_root: Path, tmp_path: Path
) -> None:
    _ingest(archive_env, library_root, ["chatgpt"])
    other = tmp_path / "other-generation"
    with Library.create(other / "library.sqlite") as library:
        library.put(_conversation("chatgpt", "replacement-page", [], kind="page"))
    before = _store_bytes(archive_env.paths)
    with pytest.raises(ValueError, match="library.*allow-input-loss"):
        _ingest(archive_env, other, ["chatgpt"], merge=True)
    assert _store_bytes(archive_env.paths) == before


def test_merge_guard_also_recognizes_pre_receipt_manifests(archive_env, library_root: Path) -> None:
    manifest = _ingest(archive_env, library_root, ["chatgpt"])
    manifest["providers"]["chatgpt"].pop("library_uids")
    archive_env.paths.manifest.write_text(json.dumps(manifest), encoding="utf-8")
    before = _store_bytes(archive_env.paths)
    with pytest.raises(ValueError, match="library.*allow-input-loss"):
        ingest(
            export_root=archive_env.export,
            paths=archive_env.paths,
            authorization=archive_env.auth,
            providers=["chatgpt"],
            merge=True,
        )
    assert _store_bytes(archive_env.paths) == before


def test_merge_keeps_the_reader_version_a_provider_was_read_with(
    archive_env, library_root: Path
) -> None:
    _ingest(archive_env, library_root, ["codex"])
    stored = json.loads(archive_env.paths.manifest.read_text(encoding="utf-8"))
    stored["providers"]["codex"]["reader"] = "archive_read_library@0"
    archive_env.paths.manifest.write_text(json.dumps(stored), encoding="utf-8")
    merged = _ingest(archive_env, library_root, ["applenotes"], merge=True)
    assert merged["reader_versions"]["codex"] == "archive_read_library@0"
    assert merged["reader_versions"]["applenotes"] == bridge.READER


def test_chatgpt_reads_its_export_alone_when_the_library_root_is_not_a_library(
    archive_env, tmp_path: Path
) -> None:
    info = ingest(
        export_root=archive_env.export,
        paths=archive_env.paths,
        authorization=archive_env.auth,
        providers=["chatgpt"],
        library_root=tmp_path / "nowhere",
    )["providers"]["chatgpt"]
    assert info["status"] == "ok" and "page" not in info["kinds"]


def test_the_reader_counters_group_the_basis_by_author() -> None:
    grouped = bridge.counter_report(
        {"basis:human:typed": 3, "basis:machine:subagent-prompt": 2, "bridge_records": 9}
    )
    assert grouped == {"human": {"typed": 3}, "machine": {"subagent-prompt": 2}}


def test_family_reader_follows_the_provider_reader_contract(library_root: Path) -> None:
    reader = bridge.reader_for("agentmemory")
    assert reader.READER == bridge.READER and reader.detect(library_root)
    described = reader.channels(library_root)
    assert described["read"][0].startswith("1 library record(s), 1 message(s)")
    tracker = SourceTracker(library_root, reader.READER)
    (conversation,) = reader.iter_conversations(library_root, tracker)
    assert conversation.provider == "agentmemory" and conversation.kind == "memory"
    assert tracker.counters["bridge_records"] == 1


def test_a_library_record_no_family_reads_is_counted_and_fails_verify(
    archive_env, library_root: Path
) -> None:
    database = library_root / GENERATION / "library.sqlite"
    with Library(database, writable=True) as library:
        # A document source with a wing of its own and the default kind: no family selects it.
        library.put(
            _conversation(
                "documents",
                "file-orphan",
                [_turn("user", "text nobody reads", "project", 1)],
                kind="document",
                wing="ai",
                lane="support",
            )
        )
    assert bridge.unclaimed(library_root) == 1
    assert any(
        "belong to no family" in item
        for item in bridge.describe(library_root, bridge.FAMILY_BY_NAME["codex"])["not_read"]
    )
    info = _ingest(archive_env, library_root, ["codex"])["providers"]["codex"]
    assert info["reader_counters"]["library_unclaimed"] == 1
    (problem,) = reconcile_source("codex", info)
    assert problem == "1 library record(s) belong to no family and were not read"


def test_a_damaged_library_fails_that_provider_and_not_the_whole_ingest(
    archive_env, library_root: Path
) -> None:
    ingest(
        export_root=archive_env.export,
        paths=archive_env.paths,
        authorization=archive_env.auth,
        providers=["chatgpt"],
    )
    (library_root / GENERATION / "library.sqlite").write_bytes(b"this is not a database" * 100)
    manifest = _ingest(archive_env, library_root, ["codex", "applenotes"], merge=True)
    for name in ("codex", "applenotes"):
        info = manifest["providers"][name]
        assert info["status"] == "failed" and "DatabaseError" in info["error"]
        assert info["channels"]["not_read"][0].startswith("source unreadable")
    # The provider read earlier keeps its entry; the manifest was written.
    assert manifest["providers"]["chatgpt"]["status"] == "ok"
    assert load_manifest(archive_env.paths) == manifest


def test_chatgpt_pages_are_read_even_when_the_export_has_no_chatgpt_folder(
    archive_env, library_root: Path, tmp_path: Path
) -> None:
    empty_export = tmp_path / "empty-export"
    empty_export.mkdir()
    manifest = ingest(
        export_root=empty_export,
        paths=archive_env.paths,
        authorization=archive_env.auth,
        providers=["chatgpt"],
        library_root=library_root,
    )
    info = manifest["providers"]["chatgpt"]
    assert info["status"] == "ok" and info["conversations"] == 1 and info["kinds"] == {"page": 1}
    assert reconcile_source("chatgpt", info) == []


def test_a_library_built_in_the_archives_own_store_is_not_an_ancestor_of_it(
    tmp_path: Path,
) -> None:
    store = tmp_path / "shared-store"
    database = store / "library-all" / GENERATION / "library.sqlite"
    database.parent.mkdir(parents=True)
    with Library.create(database) as library:
        library.put(_records()[0])
    (store / "library-all" / "current.json").write_text(
        json.dumps({"generation": GENERATION}), encoding="utf-8"
    )
    project = tmp_path / "project"
    project.mkdir()
    register_corpus_store(project, store)
    exports = tmp_path / "exports"
    exports.mkdir()
    # The store holds both the library and the archive: naming the store as the library root
    # must not make custody see the whole store as a source that contains the destination.
    context = open_context(
        project_root=project,
        corpus_store_root=store,
        archive_root=None,
        export_root=exports,
        library_root=store,
    )
    assert context.paths.root == (store / "archive-all").resolve()
    assert context.library_root == store


def test_a_snippet_is_the_first_thing_the_person_wrote_not_a_harness_turn(
    archive_env, library_root: Path
) -> None:
    _ingest(archive_env, library_root, ["codex", "claudecode"])
    by_uid = {c.uid: c for c in iter_store(archive_env.paths, ["codex", "claudecode"])}
    assert by_uid["codex-cx-1"].index_row()["snippet"] == "run the tests"
    assert by_uid["claudecode-root-1"].index_row()["snippet"] == "please refactor the parser"
    # A subagent session has no human turn at all, so it has no snippet to borrow.
    assert by_uid["claudecode-sub-1"].index_row()["snippet"] == ""


def _single_record_library(tmp_path: Path, record: Conversation) -> Path:
    root = tmp_path / "single-library" / "library-all"
    database = root / GENERATION / "library.sqlite"
    database.parent.mkdir(parents=True)
    with Library.create(database) as library:
        library.put(record)
    (root / "current.json").write_text(json.dumps({"generation": GENERATION}), encoding="utf-8")
    return root


BODY_TERM = "zymurgyquartz"


@pytest.mark.parametrize(
    ("family_provider", "kind"),
    [("googledrive", "document"), ("applenotes", "note")],
)
@pytest.mark.parametrize(
    ("channel", "typed_chars"),
    [("typed", None), ("typed", 0), ("project", 0), ("written", 0)],
)
def test_library_family_bodies_are_found_by_body_search(
    archive_env,
    tmp_path: Path,
    family_provider: str,
    kind: str,
    channel: str,
    typed_chars: int | None,
) -> None:
    """A library-family user turn is the person's own text, so its body must be searchable.

    The human container indexes only the first `typed_chars` characters of a turn; a library
    record that arrives with `typed_chars` of 0 on a human channel must not make the whole
    body invisible to `cce archive search`.
    """
    body = f"intro paragraph then the distinctive word {BODY_TERM} appears in the middle"
    record = _conversation(
        family_provider,
        "doc-fts",
        [
            Message(
                role="user",
                text=body,
                id="m1",
                channel=channel,
                ts="2026-03-04T10:01:00Z",
                typed_chars=typed_chars,
            )
        ],
        kind=kind,
        wing="authored",
        lane="writing",
        body_status="partial",
    )
    root = _single_record_library(tmp_path, record)
    manifest = _ingest(archive_env, root, [family_provider])
    # Authorship is unchanged: the turn stays the person's.
    assert manifest["providers"][family_provider]["authors"] == {HUMAN: 1, MACHINE: 0}
    build_search_store(archive_env.paths, archive_env.auth)
    hits = search_archive(archive_env.paths, BODY_TERM)
    assert [(hit["uid"], hit["provider"], hit["author"]) for hit in hits] == [
        (f"{family_provider}-doc-fts", family_provider, HUMAN)
    ]
    stored = next(iter_store(archive_env.paths, [family_provider]))
    assert [m.author for m in stored.messages] == [HUMAN]


def test_a_root_session_with_a_parent_reads_as_the_parents_prompts(
    archive_env, tmp_path: Path
) -> None:
    record = _conversation(
        "codex",
        "cx-parent",
        [_turn("user", "the parent agent wrote this", "typed", 1)],
        kind="session",
        session_kind="root",
        parent_session_id="parent-9",
    )
    root = _single_record_library(tmp_path, record)
    manifest = _ingest(archive_env, root, ["codex"])
    codex = manifest["providers"]["codex"]
    assert codex["authors"] == {HUMAN: 0, MACHINE: 1}
    assert codex["author_basis"]["machine"] == {"subagent-prompt": 1}
    assert codex["reader_counters"]["diagnostic:kind-parent-disagreement"] == 1


def test_a_subagent_without_a_parent_counts_a_disagreement(archive_env, tmp_path: Path) -> None:
    record = _conversation(
        "geminicli",
        "gc-disagree",
        [_turn("user", "no parent recorded but kind says subagent", "typed", 1)],
        kind="session",
        session_kind="subagent",
    )
    root = _single_record_library(tmp_path, record)
    manifest = _ingest(archive_env, root, ["geminicli"])
    gemini = manifest["providers"]["geminicli"]
    assert gemini["authors"] == {HUMAN: 0, MACHINE: 1}
    assert gemini["reader_counters"]["diagnostic:kind-parent-disagreement"] == 1


def test_copilotcli_manifest_records_the_upper_bound_caveat(archive_env, tmp_path: Path) -> None:
    record = _conversation(
        "copilotcli",
        "cp-1",
        [_turn("user", "explain this repository please", "typed", 1)],
        kind="session",
        session_kind="unknown",
    )
    root = _single_record_library(tmp_path, record)
    manifest = _ingest(archive_env, root, ["copilotcli"])
    caveats = manifest["providers"]["copilotcli"].get("authorship_caveats") or []
    assert any("copilotcli" in caveat for caveat in caveats)


def test_googledrive_body_fts(archive_env, tmp_path: Path) -> None:
    """Pins the cause: a typed Drive turn whose capture left `typed_chars` at 0 was never indexed."""
    record = _conversation(
        "googledrive",
        "doc-body",
        [
            Message(
                role="user",
                text=f"title line\n\nthe body mentions {BODY_TERM} once",
                id="m1",
                channel="typed",
                ts="2026-03-04T10:01:00Z",
                typed_chars=0,
            )
        ],
        kind="document",
        wing="authored",
        lane="writing",
        body_status="partial",
    )
    _ingest(archive_env, _single_record_library(tmp_path, record), ["googledrive"])
    stored = next(iter_store(archive_env.paths, ["googledrive"]))
    assert [(m.channel, m.author, m.typed_chars) for m in stored.messages] == [
        ("written", HUMAN, len(stored.messages[0].text))
    ]
    build_search_store(archive_env.paths, archive_env.auth)
    assert [h["uid"] for h in search_archive(archive_env.paths, BODY_TERM)] == [
        "googledrive-doc-body"
    ]
    assert search_archive(archive_env.paths, BODY_TERM, providers=["googledrive"], authors=[HUMAN])


def test_channels_come_from_the_lease_that_read_the_records(
    archive_env, library_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(archive_env, library_root, ["codex"])
    with Library(library_root / GENERATION / "library.sqlite", writable=True) as library:
        library.put(
            _conversation(
                "codex", "cx-2", [_turn("user", "another task", "typed", 1)], session_kind="root"
            )
        )

    def refresh_started(self: bridge.FamilyReader, root: Path) -> dict[str, list[str]]:
        raise RefreshInProgress("library refresh in progress; retry shortly")

    # A refresh that starts after the records were read cannot strand the new shards beside
    # the old manifest: the channel account was taken under the reading lease.
    monkeypatch.setattr(bridge.FamilyReader, "channels", refresh_started)
    info = _ingest(archive_env, library_root, ["codex"])["providers"]["codex"]
    assert info["conversations"] == 2
    assert info["channels"]["read"][0].startswith("2 library record(s)")
    assert load_manifest(archive_env.paths)["providers"]["codex"]["conversations"] == 2


def test_each_library_family_binds_the_database_bytes_it_read(
    archive_env, library_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = library_root / GENERATION / "library.sqlite"
    real_iter_family = bridge.iter_family
    first: list[str] = []

    def read_then_refresh(root: Path, tracker: SourceTracker, family: Any) -> Any:
        yield from real_iter_family(root, tracker, family)
        if not first:
            first.append(family.name)
            # An in-place refresh lands between two library families of one ingest.
            with Library(database, writable=True) as library:
                library.put(
                    _conversation(
                        "claudecode",
                        "root-2",
                        [_turn("user", "a later session", "typed", 1)],
                        session_kind="root",
                    )
                )
            pointer = json.loads((library_root / "current.json").read_text(encoding="utf-8"))
            pointer["report_sha256"] = "q" * 64
            (library_root / "current.json").write_text(json.dumps(pointer), encoding="utf-8")

    monkeypatch.setattr(bridge, "iter_family", read_then_refresh)
    providers = _ingest(archive_env, library_root, ["claudecode", "codex"])["providers"]
    (second,) = {"claudecode", "codex"} - set(first)
    bound = {
        name: next(
            item["sha256"]
            for item in providers[name]["inputs"]
            if item["source_file"].endswith("library.sqlite")
        )
        for name in ("claudecode", "codex")
    }
    assert bound[second] == sha256_file(database)
    assert bound[first[0]] != bound[second]


def test_chatgpt_keeps_its_own_channel_account_beside_the_library_pages(
    archive_env, library_root: Path
) -> None:
    info = _ingest(archive_env, library_root, ["chatgpt"])["providers"]["chatgpt"]
    spec = PROVIDER_SPECS["chatgpt"]
    own = spec.module.channels(Path(info["source_root"]))
    assert info["channels"] == {
        "read": [*own["read"], "1 library page record(s)"],
        "not_read": own["not_read"],
    }

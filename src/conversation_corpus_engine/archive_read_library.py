"""Bridge from a knowledge-library generation to the archive: one atom, every family.

`cce library build` is the capture pipeline. It reads the coding CLIs' native session stores,
the notes and Drive captures, the document roots and the recovery folders, merges what several
captures say about one identity (a fuller body never loses to a thinner one), and publishes a
verified generation. `cce archive` is the presentation pipeline: bounded shards, two author
containers, a vault, a site and a turn store. This module joins them without re-reading a single
original: it streams the records of a published generation and hands each one to the archive
ingest as the same `Conversation` the web-export readers produce, so a coding session, a note, a
Drive document and a chat thread all land as turns with an author, a provider (family), a source
id, an ordinal and a timestamp.

What a family is: a provider word of the archive plus a selector over the library's records.
Most families are a library provider as it stands (`claudecode`, `codex`, `opencode`,
`antigravity`, `geminicli`, `copilotcli`, `applenotes`, `googledrive`). The library keeps every
document under one provider, so its records are split by provenance: authored files stay
`documents` (the person wrote them), agent memory trees become `agentmemory` and agent plans,
Codex outputs and library plans become `agentplans` (an agent wrote them). The ChatGPT pages the
library holds beyond the account export are the one supplement to a web provider.

Authorship is decided here, per turn, from provenance:

* a coding CLI's user turns go through `archive_provenance`: a subagent prompt or text the
  harness injected is machine, what the person typed is human;
* an authored document is the person's own text (channel `written`);
* notes arrive as typed user turns (Drive documents are put on channel `written`, the channel the contract names for text the person authored outside a chat);
* agent memory and agent plans keep the channels the library gave them and are machine.

The counts the library publishes for each family are read alongside the records and stored in
the reader counters, so `verify` can hold the ingest to the library's own manifest.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .archive_author import HUMAN_CHANNELS
from .archive_model import Conversation, SourceTracker
from .archive_provenance import BASIS_KEY, reclassify_typed_turns
from .library_lease import DIRECTORY, POINTER, RefreshInProgress, generation_store, read_lease

if TYPE_CHECKING:
    from .library_store import Library

READER = "archive_read_library@3"
DATABASE = "library.sqlite"
WRITTEN = "written"


@dataclass(frozen=True)
class Family:
    """One archive provider word and the library records it is made of."""

    name: str
    library_provider: str
    display: str
    wing: str | None = None
    kinds: frozenset[str] | None = None
    # The conversation kind written to the archive; empty keeps the library's kind.
    kind: str = ""
    # A coding CLI: its typed user turns are reclassified by provenance.
    cli: bool = False
    # The text is the person's own writing (channel `written`).
    authored: bool = False
    # Force human-channel user turns onto channel `written` (the channel the contract names
    # for text the person authored outside a chat). Author is unaffected; counts do not move.
    written_channel: bool = False
    # The text is another party's, kept as a source (a captured web page): the authorship engine
    # labels all of it `third_party` from the provider alone, never `owner`.
    third_party: bool = False

    def selects(self, row: dict[str, Any]) -> bool:
        if row["provider"] != self.library_provider:
            return False
        if self.wing is not None and row["wing"] != self.wing:
            return False
        return self.kinds is None or row["kind"] in self.kinds


FAMILIES: tuple[Family, ...] = (
    Family("claudecode", "claudecode", "Claude Code", kind="session", cli=True),
    Family("codex", "codex", "Codex", kind="session", cli=True),
    Family("opencode", "opencode", "OpenCode", kind="session", cli=True),
    Family("antigravity", "antigravity", "Antigravity", kind="session", cli=True),
    Family("geminicli", "geminicli", "Gemini CLI", kind="session", cli=True),
    Family("copilotcli", "copilotcli", "Copilot CLI", kind="session", cli=True),
    # A note's body arrives as typed turns and its table cells as `project` turns; both are the
    # person's own writing, so every user turn of the family is human.
    Family("applenotes", "applenotes", "Apple Notes", kind="note", authored=True),
    Family(
        "googledrive",
        "googledrive",
        "Google Drive",
        kind="document",
        authored=True,
        # A Drive document is `written` by contract (#95); the library hands it to us as `typed`.
        written_channel=True,
    ),
    Family(
        "documents",
        "documents",
        "Documents",
        wing="authored",
        kind="document",
        authored=True,
    ),
    Family(
        "agentmemory",
        "documents",
        "Agent memory",
        wing="ai",
        kinds=frozenset({"memory"}),
        kind="memory",
    ),
    Family(
        "agentplans",
        "documents",
        "Agent plans",
        wing="ai",
        kinds=frozenset({"plan", "artifact"}),
    ),
    # Pages a capture tool fetched (see `web_capture`): third-party text, never the person's own.
    Family(
        "webcapture",
        "webcapture",
        "Web captures",
        wing="ai",
        kinds=frozenset({"page"}),
        kind="page",
        third_party=True,
    ),
)
# The ChatGPT pages the library holds beyond the account export: not a provider of their own.
CHATGPT_PAGES = Family("chatgpt", "chatgpt", "ChatGPT", kinds=frozenset({"page"}), kind="page")
FAMILY_BY_NAME: dict[str, Family] = {family.name: family for family in FAMILIES}


class LibraryNotFound(FileNotFoundError):
    """No published generation at the given root."""


def _lease_root(root: Path) -> Path | None:
    for folder in (root, root / DIRECTORY):
        if folder.is_dir() and (folder.name == DIRECTORY or (folder / POINTER).is_file()):
            return folder
    return generation_store(root)


def _locate(root: Path) -> tuple[Path, Path | None, bytes]:
    for pointer in (root / POINTER, root / DIRECTORY / POINTER):
        try:
            pointer_bytes = pointer.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            continue
        current = json.loads(pointer_bytes)
        database = pointer.parent / str(current["generation"]) / DATABASE
        if database.is_file():
            return database, pointer, pointer_bytes
        raise LibraryNotFound(f"published generation is missing: {database}")
    if (root / DATABASE).is_file():
        return root / DATABASE, None, b""
    raise LibraryNotFound(f"no knowledge library generation under {root}")


def locate(root: Path) -> tuple[Path, Path | None]:
    """Resolve library paths for discovery. Use open_target to hold the lease while reading."""
    root = root.expanduser().resolve()
    lease_root = _lease_root(root)
    with read_lease(lease_root) if lease_root is not None else nullcontext():
        database, pointer, _ = _locate(root)
        return database, pointer


def detect(root: Path) -> bool:
    try:
        locate(root)
    except RefreshInProgress:
        raise
    except (LibraryNotFound, OSError, ValueError, KeyError):
        return False
    return True


def open_target(root: Path) -> tuple[Library, Path, Path | None, bytes]:
    # The library store reaches the archive ingest, which reaches this module.
    from .library_store import Library  # noqa: PLC0415

    root = root.expanduser().resolve()
    lease_root = _lease_root(root)
    with ExitStack() as lease:
        if lease_root is not None:
            lease.enter_context(read_lease(lease_root))
        database, pointer, pointer_bytes = (root, None, b"") if root.is_file() else _locate(root)
        library = (
            Library.open_leased(database, lease) if lease_root is not None else Library(database)
        )
        return library, database, pointer, pointer_bytes


def _rows(library: Any, family: Family) -> list[dict[str, Any]]:
    return [row for row in library.rows() if family.selects(row)]


# Library providers whose records the web exports already cover (and the archive reads from the
# exports, not the library): a record of these is never an orphan.
WEB_EXPORT_PROVIDERS: frozenset[str] = frozenset(
    {"chatgpt", "claude", "gemini", "grok", "notebooklm", "perplexity"}
)


def _claimed(row: dict[str, Any]) -> bool:
    return (
        row["provider"] in WEB_EXPORT_PROVIDERS
        or CHATGPT_PAGES.selects(row)
        or any(family.selects(row) for family in FAMILIES)
    )


def _selected_and_unclaimed(library: Library, family: Family) -> tuple[list[dict[str, Any]], int]:
    selected = []
    orphans = 0
    for row in library.rows():
        if family.selects(row):
            selected.append(row)
        orphans += not _claimed(row)
    return selected, orphans


def unclaimed(root: Path) -> int:
    """Library records that no family reads and no web export covers.

    A library can hold a record the family table has no selector for (a document source with a
    wing or kind of its own, a provider this table never learned). Counting them is what keeps
    such a record from being dropped without a trace: `verify` fails while the count is not 0.
    """
    library, _, _, _ = open_target(root)
    with library:
        return sum(1 for row in library.rows() if not _claimed(row))


def expected(root: Path, family: Family) -> dict[str, int]:
    """What the library itself says the family holds: records, messages and empty records."""
    library, _, _, _ = open_target(root)
    with library:
        return _family_counts(_rows(library, family))


def _family_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "records": len(rows),
        "messages": sum(int(row["message_count"]) for row in rows),
        "empty_records": sum(1 for row in rows if not row["message_count"]),
    }


def family_uids(root: Path, family: Family) -> set[str]:
    """Source identities available to a bridge, without loading the conversation bodies."""
    library, _, _, _ = open_target(root)
    with library:
        return {row["uid"] for row in _rows(library, family)}


def describe(root: Path, family: Family) -> dict[str, list[str]]:
    """The manifest's account of what a family read and what it left alone."""
    library, database, pointer, pointer_bytes = open_target(root)
    with library:
        rows, orphans = _selected_and_unclaimed(library, family)
    return _account(family, rows, orphans, database, pointer, pointer_bytes)


def _account(
    family: Family,
    rows: list[dict[str, Any]],
    orphans: int,
    database: Path,
    pointer: Path | None,
    pointer_bytes: bytes,
) -> dict[str, list[str]]:
    counts = _family_counts(rows)
    read = [
        f"{counts['records']} library record(s), {counts['messages']} message(s)"
        f" of provider {family.library_provider}"
        + (f", wing {family.wing}" if family.wing else "")
        + (f", kind {'/'.join(sorted(family.kinds))}" if family.kinds else "")
    ]
    if pointer is not None:
        current = json.loads(pointer_bytes)
        for key in ("generation", "record_fingerprint", "evidence_fingerprint", "report_sha256"):
            read.append(f"library {key}: {current.get(key)}")
    else:
        read.append(f"library database: {database.parent.name}")
    not_read = (
        [f"{orphans} library record(s) belong to no family and are not read by any provider"]
        if orphans
        else []
    )
    return {"read": read, "not_read": not_read}


def _convert(row: dict[str, Any], payload: dict[str, Any], family: Family) -> Conversation:
    conversation = Conversation.from_dict(payload)
    conversation.provider = family.name
    if family.kind:
        conversation.kind = family.kind
    captured = dict(conversation.provenance)
    conversation.provenance = {
        **captured,
        "bridge_reader": READER,
        "library_uid": row["uid"],
        "library_version": row["current_version"],
        "library_digest": row["current_digest"],
    }
    conversation.extra["library"] = {
        "wing": row["wing"],
        "lane": row["lane"],
        "kind": row["kind"],
        "body_status": row["body_status"],
    }
    if family.authored:
        for message in conversation.messages:
            if message.role != "user":
                continue
            if (
                family.written_channel
                and message.channel in HUMAN_CHANNELS
                and message.channel != WRITTEN
            ):
                # A Drive document is `written`, not `typed` (#95); author unchanged.
                message.channel = WRITTEN
            # A turn already on a human channel keeps its channel as the library wrote it.
            if message.channel not in HUMAN_CHANNELS:
                message.channel = WRITTEN
                message.meta[BASIS_KEY] = f"authored:{family.kind}"
            # The whole text of an authored record is the person's, so all of it is indexed: the
            # human container's full-text index stops at `typed_chars`, and a capture that left
            # it at 0 on a typed turn would make the body invisible to search.
            message.typed_chars = len(message.text)
    return conversation


def iter_family(root: Path, tracker: SourceTracker, family: Family) -> Iterator[Conversation]:
    """Stream a family's records, one conversation at a time, in uid order.

    Reader counters carry the library's own counts for the family (`library_*`) beside what was
    read (`bridge_*`), the basis of every coding-CLI user turn (`basis:<author>:<basis>`), and a
    `diagnostic:kind-parent-disagreement` count when `session_kind` and `parent_session_id`
    disagree about whether the session is a spawned child.
    """
    library, database, pointer, pointer_bytes = open_target(root)
    with library:
        # The database is rewritten in place by a refresh, so a cached digest is valid only for
        # the pointer snapshot it was taken under; a bare generation is hashed every time.
        database_input = tracker.provenance(
            database,
            origin="library_generation",
            snapshot=hashlib.sha256(pointer_bytes).hexdigest() if pointer is not None else "",
        )
        generation: dict[str, Any] = {
            "generation": database.parent.name,
            "database_sha256": database_input["source_sha256"],
            "database_bytes": database_input["source_size_bytes"],
        }
        if pointer is not None:
            tracker.provenance(pointer, origin="library_generation", pinned_bytes=pointer_bytes)
            current = json.loads(pointer_bytes)
            for key in (
                "generation",
                "record_fingerprint",
                "evidence_fingerprint",
                "report_sha256",
            ):
                if key in current:
                    generation[key] = current[key]
        tracker.metadata["library_generation"] = generation
        family_rows, orphans = _selected_and_unclaimed(library, family)
        counts = _family_counts(family_rows)
        # Taken under the same lease as the records: a refresh that starts after this read
        # cannot fail the account the ingest writes once it has replaced the shards.
        tracker.channels = _account(family, family_rows, orphans, database, pointer, pointer_bytes)
        tracker.note("library_records", counts["records"])
        tracker.note("library_messages", counts["messages"])
        tracker.note("library_empty_records", counts["empty_records"])
        tracker.note("library_unclaimed", orphans)
        for row in family_rows:
            payload = library.record(row["uid"])
            conversation = _convert(row, payload, family)
            conversation.provenance.update(
                source_origin="library_generation",
                library_database_sha256=database_input["source_sha256"],
                library_generation=generation["generation"],
            )
            del payload
            if family.cli:
                for key, amount in reclassify_typed_turns(conversation).items():
                    if key.startswith("diagnostic:"):
                        # Not a basis count: surfaced in reader_counters only, so
                        # author_basis sums stay exact (human:* sums == authors.human).
                        tracker.note(key, amount)
                    else:
                        tracker.note(f"basis:{key}", amount)
            tracker.note("bridge_records")
            tracker.note("bridge_messages", len(conversation.messages))
            yield conversation


@dataclass(frozen=True)
class FamilyReader:
    """The reader contract the archive ingest expects of a provider module."""

    family: Family

    @property
    def READER(self) -> str:  # noqa: N802 - the contract spells the constant in capitals
        return READER

    def detect(self, root: Path) -> bool:
        return detect(root)

    def channels(self, root: Path) -> dict[str, list[str]]:
        return describe(root, self.family)

    def iter_conversations(self, root: Path, tracker: SourceTracker) -> Iterator[Conversation]:
        return iter_family(root, tracker, self.family)


def reader_for(name: str) -> FamilyReader:
    return FamilyReader(FAMILY_BY_NAME[name])


def counter_report(counters: dict[str, int]) -> dict[str, dict[str, int]]:
    """The basis counters of a provider manifest grouped by author: {human: {...}, machine: {...}}."""
    grouped: dict[str, Counter[str]] = {"human": Counter(), "machine": Counter()}
    for key, value in counters.items():
        if key.startswith("basis:"):
            author, _, basis = key[len("basis:") :].partition(":")
            grouped.setdefault(author, Counter())[basis] += value
    return {author: dict(sorted(items.items())) for author, items in grouped.items()}

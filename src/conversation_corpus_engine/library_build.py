"""Bounded candidate builds and atomic publication in the registered CCE store."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any

from . import library_export
from .archive_model import Conversation, sha256_file
from .corpus_store import authorize_corpus_write
from .library_documents import iter_documents
from .library_jules import iter_jules_export
from .library_lease import (
    DIRECTORY,
    POINTER,
    REFRESH_SCHEMA,
    REFRESH_STATE,
    read_lease,
    refresh_is_pending,
    refresh_lease,
)
from .library_lease import (
    read_refresh_state as _read_refresh_state,
)
from .library_lease import (
    refresh_state_is_active as _refresh_state_is_active,
)
from .library_native import DEFAULT_NATIVE_MAX_SOURCE_BYTES, iter_estate
from .library_resume import (
    DISK_FLOOR,
    JOURNAL_SOURCES_SCHEMA,
    SOURCE_SCHEMAS,
    SOURCES_SCHEMA,
    copy_qualified_database,
    prepare_resume,
)
from .library_store import (
    EVIDENCE_FINGERPRINT_SCHEMA,
    LIBRARY_SCHEMA,
    SCHEMA_SQL,
    Library,
    candidate_evidence_fingerprint,
    digest_json,
)
from .library_vault import PROFILE_NONE, VAULT_PROFILES
from .orca_journal_import import iter_orca_journal_dialogues
from .web_capture import DEFAULT_MAX_ROW_BYTES, iter_web_captures

DEFAULT_VAULT_PROFILE = PROFILE_NONE
REPORT_SCHEMA = "cce.library-build.v1"
SNAPSHOT_HISTORY_SCHEMA = "cce.library-snapshot-history.v1"
HISTORY = "history"
MAX_SNAPSHOT_HISTORY = 32
RETIRED = "retired-generations.json"
RETIRED_SCHEMA = "cce.library-retired-generations.v1"
# Beside the refresh journal: one generation-relative path per line, for every export file the
# pending refresh owns (the verified base inventory, then each file before it is written).
REFRESH_EXPORT_OWNED = "refresh-export-owned.txt"
_GENERATION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
# What a stopped private_json leaves beside a refreshed generation's receipts and history.
_RECEIPT_TEMPORARY = re.compile(r"\.(?:report|sources|build-state)\.json\.[0-9a-f]{32}\.tmp")
_HISTORY_TEMPORARY = re.compile(r"\.snapshot-[1-9][0-9]*-[0-9a-f]{12}\.json\.[0-9a-f]{32}\.tmp")
_RESUME_KEYS = {"resume_generation", "resume_mode"}
_PATH_SOURCES = (
    "archives",
    "snapshot_archives",
    "estate_databases",
    "web_captures",
    "jules_exports",
)
_VOLATILE_DATABASE_FILES = {
    "library.sqlite",
    "library.sqlite-wal",
    "library.sqlite-shm",
    "report.json",
    "build-state.json",
}
DEFAULT_LIMITS = {"max_records": 100000, "max_seconds": 1800, "max_output_bytes": 8 * 1024**3}
FAILURE_RESERVE = 4096


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def private_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            temp.chmod(0o600)
            stream.write(_json_bytes(value).decode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _pointer(store_root: Path) -> dict[str, Any] | None:
    path = store_root / DIRECTORY / POINTER
    if path.is_symlink():
        raise ValueError("library pointer cannot be a symlink")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    value = json.loads(raw)
    if value.get("schema") != "cce.library-current.v1":
        raise ValueError("unknown library pointer schema")
    return value


def current_generation(store_root: Path) -> Path | None:
    pointer = _pointer(store_root)
    return _generation_for_pointer(store_root, pointer) if pointer is not None else None


def _generation_for_pointer(store_root: Path, pointer: dict[str, Any]) -> Path:
    relative = Path(pointer["generation"])
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or len(relative.parts) != 2
        or relative.parts[0] != "generations"
    ):
        raise ValueError("library pointer escapes generation store")
    path = store_root / DIRECTORY / relative
    if path.is_symlink() or not path.is_dir():
        raise ValueError("library generation is missing or symlinked")
    if path.resolve().parent != (store_root / DIRECTORY / "generations").resolve():
        raise ValueError("library generation escapes its store")
    report_path = path / "report.json"
    if not report_path.is_file() or report_path.is_symlink():
        raise ValueError("current library report hash mismatch")
    actual_hash = sha256_file(report_path)
    if actual_hash != pointer.get("report_sha256") and not _is_publishing_report(
        store_root, path, pointer, report_path, actual_hash
    ):
        raise ValueError("current library report hash mismatch")
    return path.resolve()


def _is_publishing_report(
    store_root: Path,
    generation: Path,
    pointer: dict[str, Any],
    report_path: Path,
    actual_hash: str,
) -> bool:
    """True only while an in-place refresh is committing report.json -> current.json."""
    try:
        state = _read_refresh_state(store_root / DIRECTORY / REFRESH_STATE)
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    if state is None or state.get("phase") != "publishing":
        return False
    if state.get("report_sha256") != actual_hash or state.get("base_pointer") != pointer:
        return False
    recorded = Path(str(state.get("generation", "")))
    if not recorded.is_absolute():
        recorded = store_root / DIRECTORY / recorded
    if recorded.resolve() != generation.resolve():
        return False
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return (
        isinstance(report, dict)
        and report.get("schema") == REPORT_SCHEMA
        and report.get("complete") is True
        and report.get("base_pointer") == pointer
        and isinstance(report.get("refresh"), dict)
        and report["refresh"].get("in_place") is True
    )


def _validate_manifest(manifest: dict[str, Any]) -> dict[str, int]:
    if not isinstance(manifest, dict) or manifest.get("schema") not in SOURCE_SCHEMAS:
        raise ValueError(f"source manifest must use {SOURCES_SCHEMA} or {JOURNAL_SOURCES_SCHEMA}")
    for key in _PATH_SOURCES:
        values = manifest.get(key, [])
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not Path(value).is_absolute() for value in values
        ):
            raise ValueError(f"{key} must list explicit absolute source paths")
    journals = manifest.get("orca_journals", [])
    if journals and manifest["schema"] != JOURNAL_SOURCES_SCHEMA:
        raise ValueError(f"Orca journal intake requires {JOURNAL_SOURCES_SCHEMA}")
    if not isinstance(journals, list) or any(
        not isinstance(row, dict)
        or set(row) != {"path", "journal_ids"}
        or not isinstance(row.get("path"), str)
        or not Path(row["path"]).is_absolute()
        or not isinstance(row.get("journal_ids"), list)
        or not row["journal_ids"]
        or any(not isinstance(uid, str) or not uid.strip() for uid in row["journal_ids"])
        or len(set(row["journal_ids"])) != len(row["journal_ids"])
        for row in journals
    ):
        raise ValueError(
            "orca_journals must declare absolute paths and unique nonempty journal IDs"
        )
    row_limit = manifest.get("web_capture_max_row_bytes", DEFAULT_MAX_ROW_BYTES)
    if isinstance(row_limit, bool) or not isinstance(row_limit, int) or row_limit <= 0:
        raise ValueError("web_capture_max_row_bytes must be positive")
    if not isinstance(manifest.get("documents", []), list):
        raise ValueError("documents must be a list of explicit source declarations")
    resume_generation = manifest.get("resume_generation")
    if resume_generation is not None and (
        not isinstance(resume_generation, str) or not Path(resume_generation).is_absolute()
    ):
        raise ValueError("resume_generation must name an explicit absolute failed generation")
    resume_mode = manifest.get("resume_mode", "ingested")
    if resume_mode not in {"ingested", "export", "indexed"}:
        raise ValueError("unknown library resume mode")
    if resume_mode != "ingested" and resume_generation is None:
        raise ValueError("indexed/export resume mode requires resume_generation")
    if resume_mode == "export" and any(
        manifest.get(key) for key in (*_PATH_SOURCES, "documents", "orca_journals")
    ):
        raise ValueError("export resume cannot include new source declarations")
    native_limit = manifest.get("native_max_source_bytes", DEFAULT_NATIVE_MAX_SOURCE_BYTES)
    if isinstance(native_limit, bool) or not isinstance(native_limit, int) or native_limit <= 0:
        raise ValueError("native_max_source_bytes must be positive")
    limits = {**DEFAULT_LIMITS, **manifest.get("limits", {})}
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value <= 0
        for value in limits.values()
    ):
        raise ValueError("library limits must be positive integers")
    return limits


def _bounded_build(function: Any) -> Any:
    @wraps(function)
    def run(manifest: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        limits = _validate_manifest(manifest)
        if (
            not hasattr(signal, "setitimer")
            or threading.current_thread() is not threading.main_thread()
        ):
            raise ValueError("bounded builds require a main-thread POSIX process")
        previous_handler = signal.getsignal(signal.SIGALRM)
        previous_timer = signal.getitimer(signal.ITIMER_REAL)
        started = time.monotonic()

        def expired(_signal: int, _frame: Any) -> None:
            raise TimeoutError("library execution deadline exceeded")

        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, limits["max_seconds"])
        try:
            return function(manifest, **kwargs)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
            if previous_timer[0]:
                signal.setitimer(
                    signal.ITIMER_REAL,
                    max(0.001, previous_timer[0] - (time.monotonic() - started)),
                    previous_timer[1],
                )

    return run


def _ingest_manifest(
    manifest: dict[str, Any],
    *,
    accept: Any,
    emit: Any,
    check_bound: Any,
    report: dict[str, Any],
    limits: dict[str, int],
    archive_scope: Any = contextlib.nullcontext,
) -> None:
    """Read every declared source through the adapters and hand each record to ``accept``.

    Shared by the candidate builder and the in-place refresh so both apply the same bounds,
    findings, receipts and observation rules. The caller owns ``report["phase"]``. Each
    normalized archive file is read inside ``archive_scope()``; the in-place refresh passes a
    transaction there, so the rows of a file rejected after its read are never kept.
    """
    archive_sources = [(path, False) for path in manifest.get("archives", [])]
    archive_sources.extend((path, True) for path in manifest.get("snapshot_archives", []))
    for archive_name, observation_only in archive_sources:
        archive = Path(archive_name)
        if not archive.is_dir():
            report["findings"].append({"code": "archive_missing", "path": str(archive)})
            continue
        files = sorted(archive.glob("provider-*/collection-*-conversations.jsonl"))
        if not files:
            report["findings"].append({"code": "archive_empty", "path": str(archive)})
        for source in files:
            if source.is_symlink() or source.parent.is_symlink():
                raise ValueError("normalized archive source must not be symlinked")
            with archive_scope():
                before = source.stat()
                count = 0
                source_digest = hashlib.sha256()
                with source.open("rb") as stream:
                    while raw_line := stream.readline(128 * 1024**2 + 1):
                        check_bound()
                        if len(raw_line) > 128 * 1024**2:
                            raise ValueError("normalized archive row exceeds 128 MiB")
                        source_digest.update(raw_line)
                        if not raw_line.strip():
                            continue
                        item = Conversation.from_dict(json.loads(raw_line))
                        item.extra.setdefault("wing", "ai")
                        item.extra.setdefault("lane", "conversations")
                        item.extra.setdefault(
                            "body_status", "full" if item.messages else "metadata_only"
                        )
                        accept(item, observation_only=observation_only)
                        count += 1
                after = source.stat()
                if (before.st_size, before.st_mtime_ns, before.st_ino) != (
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ino,
                ):
                    raise ValueError("normalized archive source changed during read")
            report["sources"].append(
                {
                    "kind": "snapshot_archive" if observation_only else "normalized_archive",
                    "path": str(source),
                    "records": count,
                    "sha256": source_digest.hexdigest(),
                }
            )
    for database_name in manifest.get("estate_databases", []):
        native_report: dict[str, Any] = {}
        for item in iter_estate(
            Path(database_name),
            report=native_report,
            max_source_bytes=manifest.get(
                "native_max_source_bytes", DEFAULT_NATIVE_MAX_SOURCE_BYTES
            ),
        ):
            accept(item)
        report["sources"].append(
            {"kind": "native_estate", "path": database_name, "report": native_report}
        )
        report["findings"].extend(
            {
                "code": code,
                "count": count,
                "scope": "native_estate",
                "path": database_name,
            }
            for code, count in native_report.get("findings", {}).items()
        )
    if manifest.get("web_captures"):
        capture_report: dict[str, Any] = {}
        for item in iter_web_captures(
            manifest["web_captures"],
            report=capture_report,
            max_row_bytes=manifest.get("web_capture_max_row_bytes", DEFAULT_MAX_ROW_BYTES),
            max_records=max(0, limits["max_records"] - report["accepted_observations"]),
            check_callback=check_bound,
        ):
            accept(item)
        report["sources"].append({"kind": "web_captures", "report": capture_report})
        report["findings"].extend(capture_report["findings"])
        if capture_report.get("findings_omitted"):
            report["findings"].append(
                {
                    "scope": "web_captures",
                    "path": "",
                    "line": 0,
                    "code": "findings_truncated",
                    "detail": "further finding details were counted but not retained",
                    "count": capture_report["findings_omitted"],
                }
            )
    for path in manifest.get("jules_exports", []):
        count = 0
        for item in iter_jules_export(
            Path(path), findings=report["findings"], check_bound=check_bound
        ):
            accept(item)
            count += 1
        report["sources"].append({"kind": "jules_export", "path": path, "records": count})
    for declaration in manifest.get("orca_journals", []):
        check_bound()
        count = 0
        with contextlib.closing(
            iter_orca_journal_dialogues(
                Path(declaration["path"]), journal_ids=declaration["journal_ids"]
            )
        ) as records:
            for record in records:
                check_bound()
                if record.conversation is None:
                    report["findings"].append(
                        {
                            "code": "orca_journal_" + record.classification,
                            "path": declaration["path"],
                            "journal_id": record.journal_session_id,
                        }
                    )
                    continue
                # A journal captures visible dialogue, not the full native transcript.
                record.conversation.extra["body_status"] = "partial"
                record.conversation.extra["body_reason"] = "journal_visible_dialogue_only"
                accept(record.conversation, observation_only=True, allow_journal_update=True)
                count += 1
        report["sources"].append(
            {
                "kind": "orca_journal",
                **declaration,
                "records": count,
            }
        )
    document_report: dict[str, Any] = {}
    for item in iter_documents(manifest.get("documents", []), report=document_report):
        accept(item)
    report["sources"].append({"kind": "documents", "report": document_report})
    report["findings"].extend(document_report.get("findings", []))


@_bounded_build
def build_library(
    manifest: dict[str, Any],
    *,
    project_root: Path,
    store_root: Path,
    progress: Any = None,
    vault_profile: str = DEFAULT_VAULT_PROFILE,
) -> dict[str, Any]:
    """Build a private immutable candidate; publication is a separate explicit operation.

    ``vault_profile`` chooses the reading vault written beside the database: ``none`` (the
    default) writes no vault at all, ``cards`` a small capped card vault and ``full`` whole
    records split into capped linked parts. The index, graph, CSV and entry note are written
    under every profile, and the profile is recorded in the report and the export manifest.
    """
    if vault_profile not in VAULT_PROFILES:
        raise ValueError(
            f"unknown vault profile {vault_profile!r}; choose one of {', '.join(VAULT_PROFILES)}"
        )
    limits = _validate_manifest(manifest)
    resume_mode = manifest.get("resume_mode", "ingested")
    reuse_index = resume_mode in {"export", "indexed"}
    started = time.monotonic()

    def emit(event: dict[str, Any]) -> None:
        """Report a progress event; consumers get the original keys plus elapsed seconds."""
        if progress:
            progress({**event, "elapsed_seconds": round(time.monotonic() - started, 3)})

    working_budget = limits["max_output_bytes"] - FAILURE_RESERVE
    if working_budget <= 0:
        raise ValueError(
            "library output byte limit cannot reserve failure evidence: "
            f"max_output_bytes={limits['max_output_bytes']} failure_reserve={FAILURE_RESERVE}"
        )
    store_root = store_root.expanduser().absolute()
    root = store_root / DIRECTORY
    previous_pointer = previous = inherited_report = None
    if root.is_dir():
        with read_lease(root):
            previous_pointer = _pointer(store_root)
            if previous_pointer is not None:
                previous = _generation_for_pointer(store_root, previous_pointer)
                previous_database_bytes = (previous / "library.sqlite").stat().st_size
                if previous_database_bytes > limits["max_output_bytes"]:
                    raise ValueError(
                        "previous library database exceeds declared output byte limit: "
                        f"database={previous_database_bytes} max_output_bytes="
                        f"{limits['max_output_bytes']}"
                    )
                inherited = json.loads((previous / "report.json").read_text(encoding="utf-8"))
                inherited_report = {
                    "path": str(previous / "report.json"),
                    "sha256": previous_pointer["report_sha256"],
                    "coverage_complete": inherited.get("coverage_complete", False),
                    "notice": "Prior source observations and unresolved coverage remain in this "
                    "immutable report; absent source declarations do not delete retained records.",
                }
    name = (
        "generation-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12]
    )
    destination = store_root / DIRECTORY / "generations" / name
    sources = [Path(path) for key in _PATH_SOURCES for path in manifest.get(key, [])]
    sources.extend(Path(row["root"]).expanduser() for row in manifest.get("documents", []))
    sources.extend(Path(row["path"]) for row in manifest.get("orca_journals", []))
    resume_generation = (
        Path(manifest["resume_generation"]) if manifest.get("resume_generation") else None
    )
    if resume_generation is not None:
        sources.append(resume_generation)
    authorization = authorize_corpus_write(
        project_root=project_root,
        corpus_store_root=store_root,
        destination=destination,
        source_roots=sources,
        live_roots=[previous] if previous else [],
    )
    if not reuse_index:
        free = shutil.disk_usage(authorization.store_root).free
        if free < limits["max_output_bytes"] + DISK_FLOOR:
            raise ValueError(
                "available storage does not cover declared library output budget plus 1 GiB: "
                f"free={free} max_output_bytes={limits['max_output_bytes']} floor={DISK_FLOOR}"
            )
    resume = None
    if resume_generation is not None:
        emit({"stage": "qualify_resume", "generation": str(resume_generation)})

        def check_resume_deadline() -> None:
            if time.monotonic() - started > limits["max_seconds"]:
                raise ValueError("library execution deadline exceeded")

        with read_lease(root):
            resume = prepare_resume(
                resume_generation,
                store_root,
                previous_pointer,
                limits["max_output_bytes"],
                check_callback=check_resume_deadline,
                resume_mode=resume_mode,
            )
        if resume["report"]["accepted_observations"] > limits["max_records"]:
            raise ValueError("resume baseline exceeds declared record limit")
    destination = authorization.destination
    destination.mkdir(parents=True, mode=0o700)
    # Intermediate ancestors are private even with an ambient group-readable umask.
    for parent in (destination.parent, destination.parent.parent):
        parent.chmod(0o700)
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "generation": str(destination),
        "source_manifest_hash": digest_json(manifest),
        "base_pointer": previous_pointer,
        "vault_profile": vault_profile,
        "findings": [],
        "sources": [],
        "accepted_observations": 0,
        "changed_records": 0,
        "limits": limits,
        "complete": False,
        "phase": "ingesting",
    }
    if inherited_report is not None:
        report["inherited_report"] = inherited_report
    if resume is not None:
        seed_report = resume["report"]
        report["accepted_observations"] = seed_report["accepted_observations"]
        report["changed_records"] = seed_report.get("changed_records", 0)
        report["baseline_accepted_observations"] = seed_report["accepted_observations"]
        report["new_observations"] = 0
        report["findings"] = json.loads(json.dumps(seed_report.get("findings", [])))
        report["resume_source"] = {
            "generation": str(resume_generation),
            "receipt": resume["receipt"],
            "receipt_sha256": resume["receipt_sha256"],
            "report": seed_report,
            "report_sha256": digest_json(seed_report),
        }
        if "inherited_report" in seed_report:
            report["inherited_report"] = seed_report["inherited_report"]
    planned_output_bytes = 0
    measured_database_bytes = 0
    receipt_bytes = 0
    next_size_check = 0.0
    free_bytes = shutil.disk_usage(authorization.store_root).free
    changed_uids: set[str] = set()

    def write_receipt(filename: str, value: Any, *, failure: bool = False) -> None:
        nonlocal receipt_bytes, measured_database_bytes
        # Checkpoints are infrequent. Measure all actual bytes here, including
        # old receipts retained during the atomic temporary-file replacement.
        current = sum(path.stat().st_size for path in destination.rglob("*") if path.is_file())
        ceiling = limits["max_output_bytes"] if failure else working_budget
        writing = len(_json_bytes(value))
        if current + writing > ceiling:
            raise ValueError(
                "library output byte limit exceeded by receipt: "
                f"current={current} writing={writing} ceiling={ceiling} "
                f"max_output_bytes={limits['max_output_bytes']}"
            )
        private_json(destination / filename, value)
        receipt_bytes = sum(
            path.stat().st_size
            for name in ("sources.json", "build-state.json", "report.json")
            if (path := destination / name).is_file()
        )
        database = destination / "library.sqlite"
        measured_database_bytes = database.stat().st_size if database.is_file() else 0

    def check_bound(*, record: bool = False, bytes_written: int = 0) -> None:
        nonlocal planned_output_bytes, measured_database_bytes, next_size_check, free_bytes
        now = time.monotonic()
        if now - started > limits["max_seconds"]:
            raise ValueError("library execution deadline exceeded")
        if record and report["accepted_observations"] >= limits["max_records"]:
            raise ValueError("library record limit exceeded")
        database = destination / "library.sqlite"
        if record or now >= next_size_check:
            if reuse_index:
                free_bytes = shutil.disk_usage(authorization.store_root).free
            measured_database_bytes = database.stat().st_size if database.exists() else 0
            next_size_check = now + 0.25
        if reuse_index and free_bytes - bytes_written < DISK_FLOOR:
            raise ValueError(
                "library build reached free-space floor: "
                f"free={free_bytes} writing={bytes_written} floor={DISK_FLOOR}"
            )
        if (
            measured_database_bytes + planned_output_bytes + bytes_written + receipt_bytes
            > working_budget
        ):
            raise ValueError(
                "library output byte limit exceeded: "
                f"database={measured_database_bytes} planned={planned_output_bytes} "
                f"writing={bytes_written} receipts={receipt_bytes} "
                f"budget={working_budget} max_output_bytes={limits['max_output_bytes']}"
            )
        planned_output_bytes += bytes_written

    def hash_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024**2), b""):
                check_bound()
                digest.update(chunk)
        return digest.hexdigest()

    def assert_resume_unchanged() -> dict[str, str]:
        if resume is None:
            return {}
        seed = resume["database"].parent
        observed_hashes = {}
        for filename, key in (
            ("library.sqlite", "database_sha256"),
            ("build-state.json", "build_state_sha256"),
            ("sources.json", "sources_sha256"),
        ):
            path = seed / filename
            if any(part.is_symlink() for part in (path, *path.parents)):
                raise ValueError("resume seed became symlinked before or during copy")
            observed_hashes[filename] = hash_file(path)
            if observed_hashes[filename] != resume["receipt"][key]:
                raise ValueError("resume seed hash changed before or during copy")
        if _pointer(store_root) != previous_pointer:
            raise ValueError("current library pointer changed during resume copy")
        return observed_hashes

    try:
        write_receipt("sources.json", manifest)
        write_receipt("build-state.json", {"state": "building", "report": report})
        with read_lease(store_root / DIRECTORY):
            if _pointer(store_root) != previous_pointer:
                raise ValueError("current library pointer changed before database copy")
            source_hashes_before_copy = assert_resume_unchanged()
            if resume is not None:
                emit({"stage": "copy_resume", "generation": str(resume_generation)})
            database_source = (
                resume["database"]
                if resume is not None
                else previous / "library.sqlite"
                if previous
                else None
            )
            if database_source is not None:
                initial_database_bytes = database_source.stat().st_size
            else:
                # Establish the actual empty-schema size without creating an
                # over-budget file before SQLite's page cap can be installed.
                with sqlite3.connect(":memory:") as probe:
                    probe.executescript(SCHEMA_SQL)
                    probe.execute("INSERT INTO meta VALUES ('schema', ?)", (LIBRARY_SCHEMA,))
                    initial_database_bytes = (
                        probe.execute("PRAGMA page_count").fetchone()[0]
                        * probe.execute("PRAGMA page_size").fetchone()[0]
                    )
            if initial_database_bytes + receipt_bytes > working_budget:
                raise ValueError(
                    "library output byte limit exceeded by database copy or schema: "
                    f"database={initial_database_bytes} receipts={receipt_bytes} "
                    f"budget={working_budget} max_output_bytes={limits['max_output_bytes']}"
                )
            if reuse_index:
                report["resume_copy"] = copy_qualified_database(
                    resume["database"],
                    destination / "library.sqlite",
                    max_output_bytes=limits["max_output_bytes"],
                    mutation_reserve=DISK_FLOOR if resume_mode == "indexed" else 0,
                    check_callback=check_bound,
                )
                copied_database_sha256 = hash_file(destination / "library.sqlite")
                if copied_database_sha256 != resume["receipt"]["database_sha256"]:
                    raise ValueError("copied database hash differs from qualified seed")
                candidate = Library(
                    destination / "library.sqlite", writable=resume_mode == "indexed"
                )
            else:
                candidate = Library.create(
                    destination / "library.sqlite",
                    previous=database_source,
                    compact_previous=resume is not None,
                    max_bytes=working_budget - receipt_bytes,
                    check_callback=check_bound,
                )
        with candidate as library, candidate.sql_progress(check_bound):
            source_hashes_after_copy = assert_resume_unchanged()
            if reuse_index:
                report["resume_copy"].update(
                    source_hashes_before=source_hashes_before_copy,
                    source_hashes_after=source_hashes_after_copy,
                    copied_database_sha256=copied_database_sha256,
                )
            page_size = library.connection.execute("PRAGMA page_size").fetchone()[0]
            if resume_mode != "export":
                library.connection.execute(
                    f"PRAGMA max_page_count={max(1, (working_budget - receipt_bytes) // page_size)}"
                )
                if library.schema != LIBRARY_SCHEMA:
                    # Indexed resume also copies its seed before any derived-schema migration.
                    library.migrate_passages(check_callback=check_bound)

            if resume_mode == "export":
                report["sources"] = [{"kind": "documents", "report": {"counts": {}}}]
                report["status"] = resume["report"]["status"]
            else:

                def accept(
                    item: Conversation,
                    *,
                    observation_only: bool = False,
                    allow_journal_update: bool = False,
                ) -> None:
                    check_bound(record=True)
                    change = library.put(
                        item,
                        reconcile=True,
                        observation_only=observation_only,
                        allow_journal_update=allow_journal_update,
                    )
                    report["accepted_observations"] += 1
                    if resume is not None:
                        report["new_observations"] += 1
                    report["changed_records"] += int(change["changed"])
                    if change["changed"]:
                        changed_uids.add(change["uid"])
                    if report["accepted_observations"] % 100 == 0:
                        emit(
                            {
                                "accepted": report["accepted_observations"],
                                "changed": report["changed_records"],
                            }
                        )

                _ingest_manifest(
                    manifest,
                    accept=accept,
                    emit=emit,
                    check_bound=check_bound,
                    report=report,
                    limits=limits,
                )
                check_bound()
                report["phase"] = "ingested"
                write_receipt(
                    "build-state.json",
                    {"state": "building", "phase": "ingested", "report": report},
                )
                library.connection.execute(
                    f"PRAGMA max_page_count={max(1, (working_budget - receipt_bytes) // page_size)}"
                )
                emit({"stage": "index_blocks", "accepted": report["accepted_observations"]})
                report["phase"] = "indexing"
                # index_blocks ends with Library.status(), so the next event also marks
                # the index and the status summary as committed.
                report["status"] = library.index_blocks(
                    check_callback=check_bound,
                    **({"uids": sorted(changed_uids)} if resume_mode == "indexed" else {}),
                )
                check_bound()
            emit({"stage": "fingerprint", "records": report["status"]["records"]})
            report["record_fingerprint"] = digest_json(
                [
                    (row["uid"], row["current_digest"], row["current_version"])
                    for row in library.rows()
                ]
            )
            report["evidence_fingerprint_schema"] = EVIDENCE_FINGERPRINT_SCHEMA
            report["evidence_fingerprint"] = candidate_evidence_fingerprint(library, report)
            problems = []
            if resume_mode != "export":
                emit({"stage": "verify", "records": report["status"]["records"]})
                problems = library.verify(check_callback=check_bound)
            if problems:
                raise ValueError("library verification failed: " + "; ".join(problems[:10]))
            emit({"stage": "export", "records": report["status"]["records"]})
            report["phase"] = "exporting"
            report["exports"] = library_export.export_library(
                library, destination, check_callback=check_bound, vault_profile=vault_profile
            )
        check_bound()
        emit(
            {
                "stage": "verify_export",
                "database_bytes": measured_database_bytes,
                "planned_output_bytes": planned_output_bytes,
                "working_budget": working_budget,
            }
        )
        report["phase"] = "verifying"
        problems = library_export.verify_export(destination, check_callback=check_bound)
        if problems:
            raise ValueError("library export verification failed: " + "; ".join(problems[:10]))
        # Hashing every artifact re-reads the whole output; announce it so the run is not
        # mistaken for a stall after the export verification event.
        emit({"stage": "artifacts"})
        artifacts = {}
        for file in sorted(destination.rglob("*")):
            if file.is_symlink():
                raise ValueError("candidate output contains a symlink")
            if file.is_dir():
                file.chmod(0o700)
            elif file.is_file() and file.name != "build-state.json":
                file.chmod(0o600)
                artifacts[file.relative_to(destination).as_posix()] = {
                    "sha256": hash_file(file),
                    "bytes": file.stat().st_size,
                }
        report["artifact_bytes"] = sum(item["bytes"] for item in artifacts.values())
        if report["artifact_bytes"] > limits["max_output_bytes"]:
            raise ValueError(
                "library output byte limit exceeded: "
                f"artifacts={report['artifact_bytes']} "
                f"max_output_bytes={limits['max_output_bytes']}"
            )
        report["artifacts"] = artifacts
        report["coverage_complete"] = (
            not report["findings"]
            and report.get("inherited_report", {}).get("coverage_complete", True)
            and (resume is None or resume["report"].get("coverage_complete", True))
            and not report["status"]["by_body_status"].get("metadata_only", 0)
            and not report["status"]["by_body_status"].get("partial", 0)
        )
        report["complete"] = True
        report["phase"] = "verified"
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        write_receipt(
            "build-state.json",
            {"state": "verified", "record_fingerprint": report["record_fingerprint"]},
        )
        existing_bytes = sum(
            path.stat().st_size for path in destination.rglob("*") if path.is_file()
        )
        report["output_bytes"] = existing_bytes
        while (total := existing_bytes + len(_json_bytes(report))) != report["output_bytes"]:
            report["output_bytes"] = total
        # Write the completed report last. A failed receipt can never leave a
        # publishable report behind without the verified state and byte check.
        write_receipt("report.json", report)
        return report
    except Exception as error:
        report["complete"] = False
        if report["phase"] == "verified":
            report["phase"] = "verifying"
        try:
            write_receipt(
                "build-state.json",
                {"state": "failed", "error": str(error), "report": report},
                failure=True,
            )
        except ValueError:
            # Keep a bounded, explicitly non-resumable receipt when retaining
            # the complete source proof would itself breach the output cap.
            write_receipt(
                "build-state.json",
                {
                    "state": "failed",
                    "resumable": False,
                    "report_omitted": True,
                    "reason": "full failure report exceeds output byte limit",
                    "error_type": type(error).__name__,
                    "error": str(error)[:512],
                    "phase": report["phase"],
                    "source_manifest_hash": report["source_manifest_hash"],
                    "accepted_observations": report["accepted_observations"],
                },
                failure=True,
            )
        raise


def _without_resume(manifest: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in manifest.items() if key not in _RESUME_KEYS}


def load_published_manifest(store_root: Path) -> dict[str, Any]:
    """The source manifest an implicit refresh uses.

    That is the interrupted attempt's manifest while a refresh is pending, otherwise the complete
    manifest recorded in the current published generation. ``refresh_library`` repeats this
    selection under its lock and refuses a manifest that no longer matches it.
    """
    store_root = store_root.expanduser().absolute()
    pointer = _pointer(store_root)
    if pointer is None:
        raise ValueError("no library generation has been published")
    state = _read_refresh_state(store_root / DIRECTORY / REFRESH_STATE)
    generation = _refresh_generation(store_root, pointer, state)
    if generation is None:
        raise ValueError("the published library generation is missing or inconsistent")
    return _implicit_manifest(generation, state, pointer)


def _implicit_manifest(
    generation: Path, state: dict[str, Any] | None, pointer: dict[str, Any]
) -> dict[str, Any]:
    pending = state is not None and refresh_is_pending(state, pointer)
    if pending and state is not None:
        recorded = state.get("pending_manifest")
        if isinstance(recorded, dict) and digest_json(recorded) == state.get("manifest_hash"):
            return recorded
    published = _published_manifest(generation)
    if (
        pending
        and state is not None
        and digest_json(_without_resume(published)) != state.get("manifest_hash")
    ):
        raise ValueError(
            "the interrupted refresh used a source manifest it did not record; pass --manifest "
            "with that complete source manifest to finish it"
        )
    return published


def _published_manifest(generation: Path) -> dict[str, Any]:
    sources_path = generation / "sources.json"
    if sources_path.is_symlink() or not sources_path.is_file():
        raise ValueError("published library generation is missing sources.json")
    manifest = json.loads(sources_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema") not in SOURCE_SCHEMAS:
        raise ValueError("published sources.json is invalid")
    if (
        manifest.get("resume_generation") is not None
        or manifest.get("resume_mode", "ingested") != "ingested"
    ):
        raise ValueError(
            "the published generation was created from a resume manifest; pass --manifest with the "
            "complete source manifest for in-place refresh"
        )
    return manifest


@_bounded_build
def refresh_library(
    manifest: dict[str, Any],
    *,
    project_root: Path,
    store_root: Path,
    progress: Any = None,
    vault_profile: str | None = None,
    prune_retired: bool = False,
    implicit_manifest: bool = False,
) -> dict[str, Any]:
    """Refresh the published generation in place, without staging a second corpus copy.

    The live database is opened writable (WAL) and every declared source is read again through
    the same adapters as ``build_library``. Accepted revisions are appended, so history is
    retained. Only records whose current revision changed (or that an interrupted earlier
    attempt left unindexed) are reindexed. Reading derivatives are regenerated in the same
    generation, the database is verified, and a new verified snapshot report is published
    atomically. Re-running after an interruption is safe and idempotent.

    ``implicit_manifest`` says the caller loaded ``manifest`` with ``load_published_manifest``
    before the lock; the refresh repeats that selection under the lock and refuses a mismatch.
    """
    if vault_profile is not None and vault_profile not in VAULT_PROFILES:
        raise ValueError(
            f"unknown vault profile {vault_profile!r}; choose one of {', '.join(VAULT_PROFILES)}"
        )
    limits = _validate_manifest(manifest)
    if manifest.get("resume_generation") is not None or manifest.get("resume_mode", "ingested") != (
        "ingested"
    ):
        raise ValueError(
            "in-place refresh reads declared sources again; it does not resume a failed generation"
        )
    started = time.monotonic()

    def emit(event: dict[str, Any]) -> None:
        if progress:
            progress({**event, "elapsed_seconds": round(time.monotonic() - started, 3)})

    store_root = store_root.expanduser().absolute()
    sources = [Path(path) for key in _PATH_SOURCES for path in manifest.get(key, [])]
    sources.extend(Path(row["root"]).expanduser() for row in manifest.get("documents", []))
    sources.extend(Path(row["path"]) for row in manifest.get("orca_journals", []))
    root = store_root / DIRECTORY
    authorize_corpus_write(
        project_root=project_root,
        corpus_store_root=store_root,
        destination=root,
        source_roots=sources,
    )
    if _pointer(store_root) is None:
        raise ValueError("no library generation has been published")
    lock_path = root / "publication.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as lock, contextlib.ExitStack() as leases:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError(
                "another library publication or refresh is running; wait for it to finish"
            ) from error
        leases.enter_context(refresh_lease(root))
        pointer = _pointer(store_root)
        if pointer is None:
            raise ValueError("no library generation has been published")
        state_path = root / REFRESH_STATE
        state = _read_refresh_state(state_path)
        generation = _refresh_generation(store_root, pointer, state)
        if generation is None:
            raise ValueError("the published library generation is missing or inconsistent")
        authorization = authorize_corpus_write(
            project_root=project_root,
            corpus_store_root=store_root,
            destination=generation,
            source_roots=sources,
        )
        generation = authorization.destination
        # Every writer is excluded and readers are drained, so a temporary left by a stopped
        # receipt write is known to be abandoned.
        _remove_abandoned_temporaries(generation)
        retrying = state is not None and refresh_is_pending(state, pointer)
        if retrying and state is not None and state.get("base_pointer") != pointer:
            raise ValueError(
                "the published snapshot changed after an interrupted refresh began; start a new "
                "refresh"
            )
        if implicit_manifest and digest_json(
            _without_resume(_implicit_manifest(generation, state, pointer))
        ) != digest_json(_without_resume(manifest)):
            raise ValueError(
                "the published source manifest changed before the refresh lock was taken; "
                "retry the refresh"
            )
        base_report = _refresh_base_report(generation, state, pointer)
        base_hash = (
            state.get("base_report_sha256")
            if retrying and state
            else sha256_file(generation / "report.json")
        )
        if not isinstance(base_hash, str) or not base_hash:
            raise ValueError("base snapshot report hash is missing")
        base_snapshot = int(base_report.get("snapshot", 1))
        snapshot = int(state["snapshot"]) if retrying and state else base_snapshot + 1
        # A legacy report names no profile; its export manifest does, until a refresh clears
        # it. The journal keeps the profile resolved before anything was cleared.
        recorded_profile = state.get("base_profile") if retrying and state else None
        existing_profile = (
            recorded_profile
            if recorded_profile in {*VAULT_PROFILES, library_export.LEGACY_PROFILE}
            else _published_profile(generation, base_report)
        )
        profile = existing_profile if vault_profile is None else vault_profile
        profile_changed = profile != existing_profile
        working_budget = limits["max_output_bytes"] - FAILURE_RESERVE
        if working_budget <= 0:
            raise ValueError(
                "library output byte limit cannot reserve failure evidence: "
                f"max_output_bytes={limits['max_output_bytes']} failure_reserve={FAILURE_RESERVE}"
            )
        database = generation / "library.sqlite"
        if database.is_symlink() or not database.is_file():
            raise ValueError("live library database is missing or symlinked")
        if database.stat().st_size > limits["max_output_bytes"]:
            raise ValueError(
                "live library database exceeds the declared output byte limit: "
                f"database={database.stat().st_size} "
                f"max_output_bytes={limits['max_output_bytes']}"
            )
        free_bytes = shutil.disk_usage(authorization.store_root).free
        if free_bytes < DISK_FLOOR:
            raise ValueError(
                f"available storage is below the 1 GiB floor: free={free_bytes} floor={DISK_FLOOR}"
            )
        with Library(database) as ro_library:
            if ro_library.schema != LIBRARY_SCHEMA:
                raise ValueError(
                    "in-place refresh needs a v2 library; build one new v2 generation once, "
                    "then refresh in place"
                )
        if not retrying:
            # A fresh refresh starts from a fully verified snapshot. That check also proves every
            # non-receipt file is an owned derivative, so the export regeneration may clear it.
            history_dir = generation / HISTORY
            if (
                history_dir.exists() or history_dir.is_symlink()
            ) and not library_export.is_valid_history_dir(history_dir):
                raise ValueError(
                    "the published generation's history holds an unexpected entry; remove it "
                    "before refreshing"
                )
            # Full: a refreshed base's database is bound by no artifact hash, so its passages and
            # sources are checked here, before the journal exists, not after writing begins.
            verify_candidate(generation, full=True)
        else:
            problems = _verify_refresh_base(generation, base_report)
            if problems:
                raise ValueError(
                    "the interrupted refresh left a state that cannot be resumed: "
                    + "; ".join(problems[:10])
                )
        manifest = _without_resume(manifest)
        history_path = generation / HISTORY / f"snapshot-{base_snapshot}-{base_hash[:12]}.json"
        report: dict[str, Any] = {
            "schema": REPORT_SCHEMA,
            "generation": str(generation),
            "source_manifest_hash": digest_json(manifest),
            "base_pointer": pointer,
            "snapshot": snapshot,
            "vault_profile": profile,
            "refresh": {
                "schema": REFRESH_SCHEMA,
                "in_place": True,
                "base_report_sha256": base_hash,
                "base_record_fingerprint": pointer.get("record_fingerprint"),
                "base_evidence_fingerprint": pointer.get("evidence_fingerprint"),
                "started_at": state.get("started_at")
                if retrying and state
                else datetime.now(UTC).isoformat(),
                "attempt": int(state.get("attempt", 0)) + 1 if retrying and state else 1,
            },
            "inherited_report": {
                # The base report.json is replaced on publication; history keeps it verbatim
                # (with the pointer that published it), and sha256 is that report's own hash.
                "path": str(history_path),
                "sha256": base_hash,
                "coverage_complete": base_report.get("coverage_complete", False),
                "notice": "Prior source observations and unresolved coverage remain in this "
                "in-place snapshot's history; absent source declarations do not delete "
                "retained records.",
            },
            "findings": [],
            "sources": [],
            "accepted_observations": 0,
            "changed_records": 0,
            "limits": limits,
            "complete": False,
            "phase": "ingesting",
        }
        retained_bytes = 0
        planned_output_bytes = 0
        measured_database_bytes = 0
        next_size_check = 0.0
        measured_wal_bytes = 0
        changed_uids: set[str] = set()
        reindexed: list[str] = []
        # Once exports are cleared or rewritten they stay dirty until the new pointer commits, so
        # a retry never reuses an export whose profile or evidence differs from its report.
        exports_cleared = bool(retrying and state and state.get("exports_cleared"))
        current_phase = "preparing"
        pending_report_sha256: str | None = None

        def check_bound(*, record: bool = False, bytes_written: int = 0) -> None:
            nonlocal planned_output_bytes, measured_database_bytes, next_size_check, free_bytes
            nonlocal measured_wal_bytes
            now = time.monotonic()
            if now - started > limits["max_seconds"]:
                raise ValueError("library execution deadline exceeded")
            if record and report["accepted_observations"] >= limits["max_records"]:
                raise ValueError("library record limit exceeded")
            if record or now >= next_size_check:
                free_bytes = shutil.disk_usage(authorization.store_root).free
                measured_database_bytes = database.stat().st_size if database.exists() else 0
                wal = _database_sidecar(database, "-wal")
                measured_wal_bytes = wal.stat().st_size if wal.is_file() else 0
                next_size_check = now + 0.25
            if free_bytes - bytes_written < DISK_FLOOR:
                raise ValueError(
                    "library refresh reached free-space floor: "
                    f"free={free_bytes} writing={bytes_written} floor={DISK_FLOOR}"
                )
            live = measured_database_bytes + measured_wal_bytes
            if live + retained_bytes + planned_output_bytes + bytes_written > working_budget:
                raise ValueError(
                    "library output byte limit exceeded during in-place refresh: "
                    f"database={live} planned={planned_output_bytes} writing={bytes_written} "
                    f"receipts={retained_bytes} budget={working_budget} "
                    f"max_output_bytes={limits['max_output_bytes']}"
                )
            planned_output_bytes += bytes_written

        def write_state(phase: str, *, state_name: str | None = None, **extra: Any) -> None:
            nonlocal current_phase
            current_phase = phase
            resolved_state = state_name or (
                "published"
                if phase == "published"
                else ("publishing" if phase == "publishing" else "refreshing")
            )
            value = {
                "schema": REFRESH_SCHEMA,
                "state": resolved_state,
                "phase": phase,
                "generation": str(generation),
                "snapshot": snapshot,
                "base_pointer": pointer,
                "base_report_sha256": base_hash,
                "manifest_hash": report["source_manifest_hash"],
                "pending_manifest": manifest,
                "base_profile": existing_profile,
                "started_at": report["refresh"]["started_at"],
                "updated_at": datetime.now(UTC).isoformat(),
                "attempt": report["refresh"]["attempt"],
                "accepted_observations": report["accepted_observations"],
                "changed_records": report["changed_records"],
                "exports_cleared": exports_cleared,
                **({"report_sha256": pending_report_sha256} if pending_report_sha256 else {}),
                **extra,
            }
            private_json(state_path, value)

        try:
            # Journal first: the history write below is the first change to the generation, and
            # a stop after it must be recognized as an interrupted refresh, not a tampered one.
            write_state("preparing")
            _write_snapshot_history(
                generation,
                base_snapshot,
                base_report,
                pointer,
                report_sha256=base_hash,
            )
            retained_bytes = sum(
                path.stat().st_size
                for path in generation.rglob("*")
                if path.is_file()
                and path.relative_to(generation).parts[0]
                in {"sources.json", "build-state.json", "report.json", HISTORY}
            )
            write_state("ingesting")
            emit({"stage": "ingest"})
            with Library(database, writable=True) as library, library.sql_progress(check_bound):
                try:
                    journal_mode = library.connection.execute("PRAGMA journal_mode=WAL").fetchone()[
                        0
                    ]
                except sqlite3.OperationalError as error:
                    raise ValueError(
                        "the live library cannot switch to WAL while other connections hold it; "
                        "stop connected readers once (for example cce library serve) and retry"
                    ) from error
                if str(journal_mode).lower() != "wal":
                    raise ValueError(f"could not put the live library in WAL mode: {journal_mode}")
                if library.schema != LIBRARY_SCHEMA:
                    raise ValueError(
                        "in-place refresh needs a v2 library; build one new v2 generation once, "
                        "then refresh in place"
                    )
                page_size = library.connection.execute("PRAGMA page_size").fetchone()[0]
                max_pages = max(1, (working_budget - retained_bytes) // page_size)
                library.connection.execute(f"PRAGMA max_page_count={max_pages}")
                pending_before = library.pending_index_uids(check_callback=check_bound)
                report["reindexed_from_interruption"] = len(pending_before)

                def accept(
                    item: Conversation,
                    *,
                    observation_only: bool = False,
                    allow_journal_update: bool = False,
                ) -> None:
                    check_bound(record=True)
                    change = library.put(
                        item,
                        reconcile=True,
                        observation_only=observation_only,
                        allow_journal_update=allow_journal_update,
                    )
                    report["accepted_observations"] += 1
                    report["changed_records"] += int(change["changed"])
                    if change["changed"]:
                        changed_uids.add(change["uid"])
                    if report["accepted_observations"] % 100 == 0:
                        emit(
                            {
                                "accepted": report["accepted_observations"],
                                "changed": report["changed_records"],
                            }
                        )

                _ingest_manifest(
                    manifest,
                    accept=accept,
                    emit=emit,
                    check_bound=check_bound,
                    report=report,
                    limits=limits,
                    archive_scope=library.atomic,
                )
                check_bound()
                reindexed = sorted(set(pending_before) | changed_uids)
                emit(
                    {
                        "stage": "index_blocks",
                        "accepted": report["accepted_observations"],
                        "pending": len(reindexed),
                    }
                )
                report["phase"] = "indexing"
                write_state("indexing")
                library.connection.execute(f"PRAGMA max_page_count={max_pages}")
                if reindexed or library.needs_index_cleanup(check_callback=check_bound):
                    report["status"] = library.index_blocks(
                        uids=reindexed, check_callback=check_bound
                    )
                else:
                    report["status"] = library.status(check_callback=check_bound)
                report["reindexed_records"] = len(reindexed)
                check_bound()
                emit({"stage": "fingerprint", "records": report["status"]["records"]})
                report["record_fingerprint"] = digest_json(
                    [
                        (row["uid"], row["current_digest"], row["current_version"])
                        for row in library.rows()
                    ]
                )
                report["evidence_fingerprint_schema"] = EVIDENCE_FINGERPRINT_SCHEMA
                report["evidence_fingerprint"] = candidate_evidence_fingerprint(library, report)
                emit({"stage": "verify", "records": report["status"]["records"]})
                problems = library.verify(full=True, check_callback=check_bound)
                if problems:
                    raise ValueError("library verification failed: " + "; ".join(problems[:10]))
                evidence_changed = (
                    pointer.get("evidence_fingerprint") != report["evidence_fingerprint"]
                )
                report["refresh"]["evidence_changed"] = evidence_changed
                report["refresh"]["profile_changed"] = profile_changed
                needs_export = (
                    evidence_changed
                    or profile_changed
                    or exports_cleared
                    or not (generation / "export-manifest.json").is_file()
                )
                if needs_export:
                    report["phase"] = "exporting"
                    owned_path = root / REFRESH_EXPORT_OWNED
                    if exports_cleared:
                        # A retry deletes only what the base inventory or the interrupted export
                        # recorded; anything added since is refused and named, never removed.
                        owned = _read_export_owned(owned_path)
                        # Drops a torn tail so the next append starts on its own line.
                        _write_export_owned(owned_path, owned)
                    else:
                        owned = set(base_report.get("artifacts", {}))
                        _write_export_owned(owned_path, owned)
                    exports_cleared = True
                    write_state("exporting")
                    emit({"stage": "export", "records": report["status"]["records"]})
                    removed = library_export.clear_export_files(generation, owned=owned)
                    report["refresh"]["cleared_export"] = removed
                    with _export_owned_ledger(owned_path) as record_owned:
                        report["exports"] = library_export.export_library(
                            library,
                            generation,
                            check_callback=check_bound,
                            vault_profile=profile,
                            owned_ledger=record_owned,
                        )
                else:
                    report["exports"] = {**base_report.get("exports", {}), "reused": True}
                check_bound()
                report["phase"] = "verifying"
                write_state("verifying")
                emit(
                    {
                        "stage": "verify_export",
                        "database_bytes": measured_database_bytes + measured_wal_bytes,
                        "planned_output_bytes": planned_output_bytes,
                        "working_budget": working_budget,
                    }
                )
                problems = library_export.verify_export(generation, check_callback=check_bound)
                if problems:
                    raise ValueError(
                        "library export verification failed: " + "; ".join(problems[:10])
                    )
                library.connection.execute("PRAGMA busy_timeout=0")
                try:
                    checkpoint = library.connection.execute(
                        "PRAGMA wal_checkpoint(TRUNCATE)"
                    ).fetchone()
                except sqlite3.OperationalError:
                    checkpoint = None
                report["journal"] = {
                    "mode": "wal",
                    "checkpoint": "complete" if checkpoint and not checkpoint[0] else "deferred",
                    "wal_frames": None
                    if checkpoint is None
                    else {"log": checkpoint[1], "checkpointed": checkpoint[2]},
                }
            private_json(generation / "sources.json", manifest)
            _prune_old_snapshot_history(
                generation, keep_snapshot=base_snapshot, keep_hash=base_hash
            )
            emit({"stage": "artifacts"})
            artifacts: dict[str, Any] = {}
            artifact_bytes = 0
            for file in sorted(generation.rglob("*")):
                relative = file.relative_to(generation).as_posix()
                if file.is_symlink():
                    raise ValueError("candidate output contains a symlink")
                if file.is_dir():
                    file.chmod(0o700)
                elif file.is_file():
                    if relative in _VOLATILE_DATABASE_FILES or relative == "build-state.json":
                        continue
                    file.chmod(0o600)
                    artifacts[relative] = {
                        "sha256": _hash_file(file, check_bound),
                        "bytes": file.stat().st_size,
                    }
                    artifact_bytes += artifacts[relative]["bytes"]
            report["artifacts"] = artifacts
            report["artifact_bytes"] = artifact_bytes
            report["database_bytes"] = database.stat().st_size
            report["database_sidecar_bytes"] = {
                suffix: _database_sidecar(database, suffix).stat().st_size
                for suffix in ("-wal", "-shm")
                if _database_sidecar(database, suffix).is_file()
            }
            report["database_verification"] = "logical"
            report["coverage_complete"] = (
                not report["findings"]
                and base_report.get("coverage_complete", True)
                and not report["status"]["by_body_status"].get("metadata_only", 0)
                and not report["status"]["by_body_status"].get("partial", 0)
            )
            report["complete"] = True
            report["phase"] = "verified"
            report["elapsed_seconds"] = round(time.monotonic() - started, 3)
            verified_state = {
                "state": "verified",
                "record_fingerprint": report["record_fingerprint"],
            }
            existing_bytes = sum(
                path.stat().st_size
                for path in generation.rglob("*")
                if path.is_file()
                and path.relative_to(generation).as_posix()
                not in {
                    "library.sqlite-wal",
                    "library.sqlite-shm",
                    "report.json",
                    "build-state.json",
                }
            ) + len(_json_bytes(verified_state))
            report["output_bytes"] = existing_bytes
            while (total := existing_bytes + len(_json_bytes(report))) != report["output_bytes"]:
                report["output_bytes"] = total
            if report["output_bytes"] > limits["max_output_bytes"]:
                raise ValueError(
                    "library output byte limit exceeded during in-place refresh: "
                    f"output_bytes={report['output_bytes']} "
                    f"max_output_bytes={limits['max_output_bytes']}"
                )
            pending_report_sha256 = hashlib.sha256(_json_bytes(report)).hexdigest()
            write_state("publishing")
            private_json(generation / "build-state.json", verified_state)
            private_json(generation / "report.json", report)
            new_pointer = {
                "schema": "cce.library-current.v1",
                "generation": generation.relative_to(root).as_posix(),
                "record_fingerprint": report["record_fingerprint"],
                "evidence_fingerprint": report["evidence_fingerprint"],
                "source_manifest_hash": report["source_manifest_hash"],
                "report_sha256": pending_report_sha256,
                "published_at": datetime.now(UTC).isoformat(),
                "coverage_complete": report["coverage_complete"],
                "snapshot": report["snapshot"],
            }
            private_json(root / POINTER, new_pointer)
            write_state("published")
            with contextlib.suppress(OSError):
                (root / REFRESH_EXPORT_OWNED).unlink(missing_ok=True)
        except BaseException as error:
            report["complete"] = False
            with contextlib.suppress(OSError, ValueError):
                write_state(
                    current_phase,
                    state_name="interrupted",
                    error={"type": type(error).__name__, "message": str(error)[:512]},
                )
            raise
        pruned: list[dict[str, Any]] = []
        prune_errors: list[str] = []
        if prune_retired:
            pruned, prune_errors = _prune_retired_generations(store_root, generation)
        return {
            "changed": pointer.get("evidence_fingerprint") != report["evidence_fingerprint"]
            or profile_changed,
            "generation": str(generation),
            "snapshot": report["snapshot"],
            "record_fingerprint": report["record_fingerprint"],
            "evidence_fingerprint": report["evidence_fingerprint"],
            "accepted_observations": report["accepted_observations"],
            "changed_records": report["changed_records"],
            "reindexed_records": report["reindexed_records"],
            "coverage_complete": report["coverage_complete"],
            "elapsed_seconds": report["elapsed_seconds"],
            "vault_profile": profile,
            "report": str(generation / "report.json"),
            "publication": new_pointer,
            "retired": pruned,
            "prune_errors": prune_errors,
        }


def _write_export_owned(path: Path, owned: set[str]) -> None:
    """Durably replace the owned-export ledger before anything is cleared."""
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.writelines(f"{relative}\n" for relative in sorted(owned))
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _read_export_owned(path: Path) -> set[str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(
            "the interrupted refresh has no record of the export files it owns; check the "
            "generation by hand before refreshing again"
        )
    # A record is complete only with its newline. A torn tail names no file: the path is
    # recorded in full before that file is created.
    complete = path.read_text(encoding="utf-8").split("\n")[:-1]
    return {line for line in complete if line}


@contextlib.contextmanager
def _export_owned_ledger(path: Path) -> Iterator[Callable[[str], None]]:
    """Append each export path to the ledger before its file is created."""
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "a", encoding="utf-8") as stream:

        def record(relative: str) -> None:
            stream.write(f"{relative}\n")
            stream.flush()

        yield record
        os.fsync(stream.fileno())


def _database_sidecar(database: Path, suffix: str) -> Path:
    return database.with_name(database.name + suffix)


def _hash_file(path: Path, check_bound: Any) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024**2), b""):
            check_bound()
            digest.update(chunk)
    return digest.hexdigest()


def _refresh_generation(
    store_root: Path, pointer: dict[str, Any], state: dict[str, Any] | None
) -> Path | None:
    try:
        return current_generation(store_root)
    except ValueError:
        # A crash between writing the new report and publishing its pointer leaves the report
        # hash ahead of the pointer. The in-progress journal identifies that exact generation;
        # the retry verifies the database and republishes it.
        if not (state and _refresh_state_is_active(state)):
            raise
        recorded = Path(str(state.get("generation", "")))
        if recorded.is_absolute():
            recorded = (
                recorded.relative_to(store_root / DIRECTORY)
                if recorded.is_relative_to(store_root / DIRECTORY)
                else Path("/nonexistent")
            )
        else:
            recorded = Path(recorded)
        if len(recorded.parts) != 2 or recorded.parts[0] != "generations":
            raise
        candidate = store_root / DIRECTORY / recorded
        report_path = candidate / "report.json"
        if candidate.is_symlink() or not candidate.is_dir() or not report_path.is_file():
            raise
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if (
            report.get("schema") != REPORT_SCHEMA
            or report.get("base_pointer") != pointer
            or not isinstance(report.get("refresh"), dict)
            or report["refresh"].get("in_place") is not True
        ):
            raise
        return candidate.resolve()


def _refresh_base_report(
    generation: Path, state: dict[str, Any] | None, pointer: dict[str, Any]
) -> dict[str, Any]:
    """The verified report the refresh started from, from its history or the live receipt."""
    if state and refresh_is_pending(state, pointer):
        base_hash = state.get("base_report_sha256")
        snapshot = state.get("snapshot")
        if isinstance(base_hash, str) and isinstance(snapshot, int):
            history = generation / HISTORY / f"snapshot-{snapshot - 1}-{base_hash[:12]}.json"
            if history.is_file() and not history.is_symlink():
                value = json.loads(history.read_text(encoding="utf-8"))
                if (
                    value.get("schema") == SNAPSHOT_HISTORY_SCHEMA
                    and value.get("pointer") == pointer
                    and isinstance(value.get("report"), dict)
                ):
                    return value["report"]
        report_path = generation / "report.json"
        if (
            report_path.is_file()
            and not report_path.is_symlink()
            and sha256_file(report_path) == base_hash
        ):
            return json.loads(report_path.read_text(encoding="utf-8"))
        raise ValueError("the interrupted refresh's base snapshot evidence is missing")
    report = json.loads((generation / "report.json").read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("schema") != REPORT_SCHEMA:
        raise ValueError("published library report is unusable")
    return report


def _write_snapshot_history(
    generation: Path,
    snapshot: int,
    report: dict[str, Any],
    pointer: dict[str, Any],
    *,
    report_sha256: str,
) -> None:
    name = f"snapshot-{snapshot}-{report_sha256[:12]}.json"
    path = generation / HISTORY / name
    if path.exists():
        return
    private_json(
        path,
        {"schema": SNAPSHOT_HISTORY_SCHEMA, "pointer": pointer, "report": report},
    )


def _prune_old_snapshot_history(generation: Path, *, keep_snapshot: int, keep_hash: str) -> None:
    history_dir = generation / HISTORY
    if history_dir.is_symlink() or not history_dir.is_dir():
        return
    keep_name = f"snapshot-{keep_snapshot}-{keep_hash[:12]}.json"
    entries: list[tuple[int, Path]] = []
    for item in history_dir.iterdir():
        if item.is_symlink() or not item.is_file():
            continue
        match = re.fullmatch(r"snapshot-([1-9][0-9]*)-[0-9a-f]{12}\.json", item.name)
        if match:
            entries.append((int(match.group(1)), item))
    entries.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
    kept = 0
    for _, item in entries:
        if item.name == keep_name or kept < MAX_SNAPSHOT_HISTORY:
            kept += 1
        else:
            item.unlink()


def _published_profile(generation: Path, report: dict[str, Any]) -> str:
    profile = report.get("vault_profile")
    if profile in VAULT_PROFILES:
        return profile
    manifest_path = generation / "export-manifest.json"
    if profile in {None, library_export.LEGACY_PROFILE}:
        if manifest_path.is_file() and not manifest_path.is_symlink():
            value = json.loads(manifest_path.read_text(encoding="utf-8"))
            if value.get("zettels") is not None:
                raise ValueError(
                    "in-place refresh cannot rebuild a legacy export that carries reviewed Zettels; "
                    "keep its envelope or build one new generation"
                )
            if value.get("schema") == library_export.EXPORT_SCHEMA:
                return library_export.LEGACY_PROFILE
        if profile == library_export.LEGACY_PROFILE:
            return library_export.LEGACY_PROFILE
    raise ValueError(f"unknown published vault profile: {profile!r}")


def _verify_refresh_base(generation: Path, base_report: dict[str, Any]) -> list[str]:
    """Cheap checks that an interrupted generation is still the snapshot the journal names."""
    problems = []
    database = generation / "library.sqlite"
    if database.is_symlink() or not database.is_file():
        return ["live library database is missing"]
    try:
        with Library(database) as library:
            problems.extend(library.verify(full=False, include_passages=False))
            if library.schema != LIBRARY_SCHEMA:
                problems.append("in-place refresh needs a v2 library")
    except (OSError, ValueError, sqlite3.Error) as error:
        problems.append(str(error))
    if base_report.get("schema") != REPORT_SCHEMA:
        problems.append("base report is unusable")
    return problems


def _prune_retired_generations(
    store_root: Path, keep: Path
) -> tuple[list[dict[str, Any]], list[str]]:
    """Remove only generations the ledger records as replaced by a later publication.

    Staged candidates, failed builds kept for resume and builds still running were never
    published, so they are never in the ledger and are left alone, as is anything retired before
    the ledger existed. The current generation is never removed.
    """
    root = store_root / DIRECTORY
    generations = root / "generations"
    try:
        retired = _read_retired(root)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return [], [f"{RETIRED}: {error}"]
    protected = {keep.name}
    pointer = _pointer(store_root)
    if pointer is not None:
        protected.add(Path(str(pointer.get("generation", ""))).name)
    removed: list[dict[str, Any]] = []
    errors: list[str] = []
    remaining: set[str] = set()
    for name in sorted(retired - protected):
        entry = generations / name
        try:
            if not _GENERATION_NAME.fullmatch(name) or name in {".", ".."}:
                raise ValueError("retired generation name is not a plain directory name")
            if not entry.exists() and not entry.is_symlink():
                continue
            if entry.is_symlink() or not entry.is_dir():
                raise ValueError(f"retired generation is not a plain directory: {name}")
            size = sum(path.stat().st_size for path in entry.rglob("*") if path.is_file())
            shutil.rmtree(entry)
            removed.append({"generation": name, "bytes": size})
        except (OSError, ValueError) as error:
            errors.append(f"{name}: {error}")
            remaining.add(name)
    try:
        private_json(root / RETIRED, {"schema": RETIRED_SCHEMA, "generations": sorted(remaining)})
    except OSError as error:
        errors.append(f"{RETIRED}: {error}")
    return removed, errors


def _remove_abandoned_temporaries(generation: Path) -> None:
    """Delete only the temporaries ``private_json`` names, in the generation and its history."""
    for folder, pattern in (
        (generation, _RECEIPT_TEMPORARY),
        (generation / HISTORY, _HISTORY_TEMPORARY),
    ):
        if folder.is_symlink() or not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if pattern.fullmatch(entry.name) and entry.is_file() and not entry.is_symlink():
                entry.unlink()


def _is_refreshed_report(report: dict[str, Any]) -> bool:
    refresh = report.get("refresh")
    return (
        isinstance(refresh, dict)
        and refresh.get("schema") == REFRESH_SCHEMA
        and refresh.get("in_place") is True
        and report.get("database_verification") == "logical"
    )


def verify_candidate(
    generation: Path, *, reader: Library | None = None, full: bool = False
) -> dict[str, Any]:
    """Check a candidate against its report before it is published or refreshed.

    ``full`` also checks every derived passage and source of a refreshed snapshot: no artifact
    hash binds its database, so only that check catches search passages that disagree with their
    blocks. A built candidate's database is bound by its artifact hash and needs no more.
    """
    report = json.loads((generation / "report.json").read_text(encoding="utf-8"))
    if report.get("schema") != REPORT_SCHEMA or not report.get("complete"):
        raise ValueError("candidate does not have completed verification")
    state = json.loads((generation / "build-state.json").read_text(encoding="utf-8"))
    if state.get("state") != "verified" or state.get("record_fingerprint") != report.get(
        "record_fingerprint"
    ):
        raise ValueError("candidate build state is not verified")
    refreshed = _is_refreshed_report(report)
    if refreshed:
        database = generation / "library.sqlite"
        if database.is_symlink() or not database.is_file():
            raise ValueError("refreshed library database is missing or symlinked")
        if "library.sqlite" in report["artifacts"]:
            raise ValueError("refreshed report cannot list volatile database in file artifacts")
        allowed = set(report["artifacts"]) | {
            "report.json",
            "build-state.json",
            "library.sqlite",
            "library.sqlite-wal",
            "library.sqlite-shm",
        }
    else:
        allowed = set(report["artifacts"]) | {"report.json", "build-state.json"}
    total = 0
    for path in generation.rglob("*"):
        relative = path.relative_to(generation).as_posix()
        if path.is_symlink():
            raise ValueError(f"candidate contains unexpected symlink: {relative}")
        if path.is_file():
            if relative not in allowed:
                raise ValueError(f"candidate contains unexpected file: {relative}")
            if not (refreshed and relative in {"library.sqlite-wal", "library.sqlite-shm"}):
                total += path.stat().st_size
    if total > report["limits"]["max_output_bytes"]:
        raise ValueError(
            "candidate output byte limit exceeded including receipts: "
            f"total={total} max_output_bytes={report['limits']['max_output_bytes']}"
        )
    for relative, expected in report["artifacts"].items():
        path = generation / relative
        if (
            path.is_symlink()
            or not path.resolve().is_relative_to(generation.resolve())
            or not path.is_file()
        ):
            raise ValueError(f"candidate artifact missing or outside generation: {relative}")
        if path.stat().st_size != expected["bytes"] or sha256_file(path) != expected["sha256"]:
            raise ValueError(f"candidate artifact hash mismatch: {relative}")
    with (
        contextlib.nullcontext(reader)
        if reader
        else Library(generation / "library.sqlite") as library
    ):
        problems = library.verify(full=full and refreshed)
        if refreshed:
            # No artifact hash binds a refreshed database file, and neither fingerprint covers
            # stored revision payloads, so decode and check each one against its digest.
            problems.extend(library.verify_objects())
        if problems:
            raise ValueError("candidate database verification failed: " + "; ".join(problems[:10]))
        if refreshed:
            actual_record_fp = digest_json(
                [
                    (row["uid"], row["current_digest"], row["current_version"])
                    for row in library.rows()
                ]
            )
            if actual_record_fp != report.get("record_fingerprint"):
                raise ValueError("refreshed database record fingerprint mismatch")
            actual_evidence_fp = candidate_evidence_fingerprint(library, report)
            if actual_evidence_fp != report.get("evidence_fingerprint"):
                raise ValueError("refreshed database evidence fingerprint mismatch")
    if refreshed:
        export_problems = library_export.verify_export(generation)
        if export_problems:
            raise ValueError(
                "refreshed export verification failed: " + "; ".join(export_problems[:10])
            )
    return report


def publish_library(generation: Path, *, project_root: Path, store_root: Path) -> dict[str, Any]:
    generation = generation.expanduser().absolute()
    store_root = store_root.expanduser().absolute()
    project_root = project_root.expanduser().absolute()
    expected_parent = (store_root / DIRECTORY / "generations").resolve()
    if generation.parent.resolve() != expected_parent or generation.is_symlink():
        raise ValueError("candidate must be a direct generation of the configured library")
    authorize_corpus_write(
        project_root=project_root, corpus_store_root=store_root, destination=generation
    )
    root = store_root / DIRECTORY
    lock_path = root / "publication.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = _pointer(store_root)
        state_path = root / REFRESH_STATE
        state = _read_refresh_state(state_path)
        if state is not None and refresh_is_pending(state, current or {}):
            raise ValueError("library refresh in progress or interrupted; retry the refresh")
        report = verify_candidate(generation, full=True)
        report_hash = sha256_file(generation / "report.json")
        relative = generation.relative_to(root).as_posix()
        if current and current.get("generation") == relative:
            return {"changed": False, **current}
        if current != report["base_pointer"]:
            raise ValueError("library current generation changed after candidate started")
        if current and current.get("evidence_fingerprint") == report["evidence_fingerprint"]:
            return {"changed": False, **current}
        pointer = {
            "schema": "cce.library-current.v1",
            "generation": relative,
            "record_fingerprint": report["record_fingerprint"],
            "evidence_fingerprint": report["evidence_fingerprint"],
            "source_manifest_hash": report["source_manifest_hash"],
            "report_sha256": report_hash,
            "published_at": datetime.now(UTC).isoformat(),
            "coverage_complete": report["coverage_complete"],
        }
        if sha256_file(generation / "report.json") != report_hash:
            raise ValueError("candidate report changed during publication")
        if state is not None and _refresh_state_is_active(state):
            # The old pointer already confirmed this refresh. Finish its journal before
            # replacing that evidence with the pointer to another generation.
            private_json(state_path, {**state, "state": "published", "phase": "published"})
        private_json(root / POINTER, pointer)
        if current and current.get("generation") != relative:
            # Recorded after the commit: a stop here leaves a retired directory on disk, never
            # an unpublished one marked for removal.
            with contextlib.suppress(OSError, ValueError):
                _record_retired(root, Path(str(current["generation"])).name, generation.name)
        return {"changed": True, **pointer}


def _read_retired(root: Path) -> set[str]:
    path = root / RETIRED
    if path.is_symlink():
        raise ValueError("retired-generation ledger cannot be a symlink")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    if (
        not isinstance(value, dict)
        or value.get("schema") != RETIRED_SCHEMA
        or not isinstance(value.get("generations"), list)
    ):
        raise ValueError("unknown retired-generation ledger")
    return {name for name in value["generations"] if isinstance(name, str)}


def _record_retired(root: Path, retired: str, published: str) -> None:
    names = (_read_retired(root) | {retired}) - {published}
    private_json(root / RETIRED, {"schema": RETIRED_SCHEMA, "generations": sorted(names)})

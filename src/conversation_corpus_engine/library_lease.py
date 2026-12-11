"""Coordinate readers of published libraries with single-copy refreshes."""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Any

DIRECTORY = "library-all"
POINTER = "current.json"
REFRESH_STATE = "refresh-state.json"
REFRESH_SCHEMA = "cce.library-refresh-state.v1"
WRITER_INTENT = "refresh-intent.lock"
READER_DRAIN_SECONDS = 5.0


class RefreshInProgress(ValueError):
    """The published snapshot is temporarily unavailable."""


def read_refresh_state(path: Path) -> dict[str, Any] | None:
    if path.is_symlink():
        raise ValueError("library refresh state cannot be a symlink")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict) or value.get("schema") != REFRESH_SCHEMA:
        raise ValueError("unknown library refresh state schema")
    return value


def refresh_state_is_active(state: dict[str, Any]) -> bool:
    return state.get("state") in {"refreshing", "publishing", "interrupted"} and state.get(
        "phase"
    ) not in {"published", "unchanged"}


def refresh_is_pending(state: dict[str, Any], pointer: dict[str, Any]) -> bool:
    report_hash = state.get("report_sha256")
    return refresh_state_is_active(state) and not (
        report_hash and pointer.get("report_sha256") == report_hash
    )


def check_refresh_state(root: Path) -> None:
    state = read_refresh_state(root / REFRESH_STATE)
    if state is None or not refresh_state_is_active(state):
        return
    pointer_path = root / POINTER
    if pointer_path.is_symlink():
        raise ValueError("library pointer cannot be a symlink")
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pointer = {}
    if refresh_is_pending(state, pointer):
        raise RefreshInProgress("library refresh in progress or interrupted; retry the refresh")


@contextmanager
def _directory_descriptor(root: Path) -> Iterator[int]:
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def lock_reader(root: Path, descriptor: int) -> None:
    """Take a shared lease on an open directory descriptor until its caller closes it."""
    try:
        intent = os.open(root / WRITER_INTENT, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        # A writer creating the gate now still needs the directory lease to mutate.
        intent = None
    try:
        if intent is not None:
            fcntl.flock(intent, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise RefreshInProgress("library refresh in progress; retry shortly") from error
    finally:
        if intent is not None:
            os.close(intent)
    check_refresh_state(root)


@contextmanager
def read_lease(root: Path) -> Iterator[None]:
    # Lock the directory itself so readers on a read-only store need no setup or write access.
    with _directory_descriptor(root) as descriptor:
        lock_reader(root, descriptor)
        yield


def generation_store(path: Path) -> Path | None:
    """Find the lease root for an explicit generation, database or derivative path.

    Directories are matched by identity, not spelling: ``resolve`` keeps the caller's case, so on
    a case-insensitive volume ``LIBRARY-ALL/Generations`` names the published generations too.
    """
    for parent in path.expanduser().resolve().parents:
        root = parent.parent.parent / DIRECTORY
        try:
            if parent.samefile(root / "generations"):
                return root
        except (FileNotFoundError, NotADirectoryError):
            continue  # Any other error propagates: an unclassified path must not skip the lease.
    return None


def read_generation_lease(path: Path) -> AbstractContextManager[None]:
    root = generation_store(path)
    return read_lease(root) if root is not None else nullcontext()


def _wait_exclusive(descriptor: int, deadline: float) -> None:
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(
                    "published library readers did not close before the refresh timeout"
                ) from error
            time.sleep(min(0.05, remaining))


@contextmanager
def refresh_lease(root: Path) -> Iterator[None]:
    # The writer keeps the intent gate locked while waiting for existing leases to drain.
    # Keep the file in place so every process always locks the same inode.
    intent = os.open(root / WRITER_INTENT, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o644)
    try:
        deadline = time.monotonic() + READER_DRAIN_SECONDS
        _wait_exclusive(intent, deadline)
        with _directory_descriptor(root) as descriptor:
            _wait_exclusive(descriptor, deadline)
            yield
    finally:
        os.close(intent)

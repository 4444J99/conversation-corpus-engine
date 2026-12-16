# Library in-place incremental refresh (one corpus copy per device)

**Date:** 2026-12-07
**Scope:** `conversation-corpus-engine` unified knowledge library build, verification, and publication surfaces
**Constraint:** Keep one corpus copy per device. The existing incremental path (`build` + `publish`) stages a second SQLite candidate in a new generation directory and retains the prior generation, doubling corpus footprint on disk.

## Problem

`library_build.build_library` creates `library-all/generations/generation-*` and copies or clones the prior `library.sqlite` into it before publishing via `current.json`. Even with copy-on-write cloning, a new generation retains a second SQLite tree and full export artifacts until manual cleanup. An explicit in-place incremental refresh path is needed that preserves readers, handles interruption and retry cleanly, retains canonical revisions, and produces a verifiable new snapshot without staging a second full corpus.

## Design

Add `cce library refresh [--manifest FILE] [--vault-profile none|cards|full] [--prune-retired]` and `library_build.refresh_library(...)`:

1. **Explicit and guarded.** Authorizes the store and source roots before creating `publication.lock`, requires an existing published generation, acquires `publication.lock` exclusively, refuses `resume_generation` / resume manifests, refuses legacy exports carrying reviewed Zettels, and refuses v1 library schemas.
2. **Single copy in place.** Opens the live `library.sqlite` writable in place (no new generation directory, no database copy). Uses the shared manifest adapter ingestion path with `Library.put(reconcile=True)` so canonical revisions, objects, observations, and snapshots append and are never deleted.
3. **Readers preserved via WAL.** Switches the live database to persistent `WAL` mode (one-time quiet step if currently rollback-journal with an active lock; non-blocking `busy_timeout=0` checkpoint afterwards). Read-only `Library` connections keep reading the last committed snapshot safely while writes append. Transitioning `report.json` -> `current.json` is authenticated via `library-all/refresh-state.json` (`phase="publishing"`, `report_sha256`), and `library_serve` refreshes its home summary cache automatically when `report.json` changes.
4. **Interruption and retry.** Each accepted record commits atomically. `library-all/refresh-state.json` tracks snapshot number, base pointer/hash, phase, and `exports_cleared`. `put()` clears stale `occurrences` in the same transaction; on retry, `_verify_refresh_base` validates core integrity (`include_passages=False`), `pending_index_uids()` detects unindexed records with eligible blocks, and `needs_index_cleanup()` detects orphaned `blocks` / `passage_fts` rows from records whose updated text no longer has eligible blocks. Re-running is safe and idempotent.
5. **Verifiable new snapshot.** Incrementally reindexes only changed/pending UIDs via `index_blocks(uids=...)`, runs `Library.verify(full=True)`, regenerates owned export files in place when evidence or profile changed (preserving receipts, SQLite sidecars, and `history/`), runs `verify_export`, updates `report.json` (`refresh.in_place: true`, `snapshot: N`, `database_verification: "logical"`, fresh fingerprints), updates `current.json` atomically, and retains bounded snapshot history in `history/snapshot-*.json`. `verify_candidate` supports logical verification of refreshed generations (verifying artifact digests, export tree, database integrity, `record_fingerprint`, and `evidence_fingerprint` against live `library.sqlite`).
6. **One-copy cleanup and post-refresh `build_library` safety.** Opt-in `--prune-retired` removes retired older generation directories under `library-all/generations/` after successful publication. `Library.create()` resets `PRAGMA journal_mode=DELETE` after `backup()` so subsequent candidate builds from a WAL-mode published store stay immutable rollback-journal databases.

## Files

- `src/conversation_corpus_engine/library_store.py`
- `src/conversation_corpus_engine/library_export.py`
- `src/conversation_corpus_engine/library_build.py`
- `src/conversation_corpus_engine/library_commands.py`
- `src/conversation_corpus_engine/library_serve.py`
- `tests/test_library_refresh.py`
- `docs/knowledge-library.md`
- `docs/verification/library-in-place-refresh-20261207.md`
- `README.md`

## Verification

- Synthetic regression tests in `tests/test_library_refresh.py` (no private paths, counts, or titles).
- Full `pytest`, `ruff check`, `ruff format --check`, `mypy src/`, and schema validation checks.
- End-to-end runtime CLI smoke test in an ephemeral temporary directory.
- No production rebuild; live corpus untouched.

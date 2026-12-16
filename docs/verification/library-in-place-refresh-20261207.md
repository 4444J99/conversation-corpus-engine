# In-place incremental refresh verification (sanitized)

This note records the implementation, command interface, installation instructions, and synthetic verification scope for single-copy in-place library refreshes. It omits private store paths, real record counts, and conversation titles.

## Command and installation

Install or upgrade the package inside the target environment (editable from a clean checkout or via `pipx`):

```sh
pip install -e ".[dev]"
```

Run an in-place refresh against an existing published library store:

```sh
cce library refresh --store-root /private/store --project-root /private/project [--manifest /private/library-sources.json] [--vault-profile none|cards|full] [--prune-retired]
cce library verify --store-root /private/store --project-root /private/project
```

- `--manifest` defaults to the published generation's recorded `sources.json` (except when that generation was created from a partial `resume_generation` manifest, which requires an explicit complete manifest).
- `--vault-profile` defaults to the published generation's active profile (`none`, `cards`, `full`, or a Zettel-free `legacy` layout).
- `--prune-retired` is opt-in and deletes older retired generation directories under `library-all/generations/` only after the refreshed snapshot publishes successfully.

## Verified behavior

All checks below ran in isolated temporary directories using synthetic fixtures only; no live production corpus was read or rebuilt:

1. **Single-copy update and canonical history:** Verified that `refresh_library` mutates the active generation's `library.sqlite` in place (same generation path and file inode, no second staged database), appends new semantic revisions (`1.0.0` -> `1.1.0`) and `snapshots` observations without downgrading fuller bodies or deleting omitted sources, and removes retired generations when `--prune-retired` is passed.
2. **WAL concurrency and reader preservation:** Verified that switching an active rollback-journal generation to WAL refuses fast when an existing connection holds a read lock; once in WAL mode, active `Library` snapshot transactions preserve their pre-refresh view while concurrent readers see the new snapshot immediately, `PRAGMA wal_checkpoint(TRUNCATE)` defers without blocking under `busy_timeout=0`, `current_generation` bridges the `report.json` -> `current.json` write via `refresh-state.json`, and `library_serve` refreshes its home summary cache automatically. Subsequent `build_library` candidate copies reset `PRAGMA journal_mode=DELETE` after SQLite `backup()`.
3. **Interruption and retry recovery:** Verified recovery from simulated crashes mid-ingest/before reindexing (including records whose updated text removes all eligible prose blocks, triggering `pending_index_uids()` and `needs_index_cleanup()`), mid-export after `clear_export_files()` (preserving `exports_cleared` in `refresh-state.json`), and mid-publication between `report.json` and `current.json`.
4. **Logical verification and refusals:** Verified `verify_candidate` and `cce library verify` over `database_verification: "logical"` generations (artifact SHA-256 digests, export parity, core + passage integrity, and recomputed `record_fingerprint` / `evidence_fingerprint`), tamper detection, bounded `history/snapshot-*.json` retention, and refusals for unpublished stores, Git-visible stores, held `publication.lock`, resume manifests, `v1` schemas, and legacy exports carrying reviewed Zettels.

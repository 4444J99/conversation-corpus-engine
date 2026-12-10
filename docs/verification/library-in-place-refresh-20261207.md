# In-place incremental refresh verification (sanitized)

This note records the implementation, command interface, installation instructions, and synthetic verification scope for single-copy in-place library refreshes. It omits private store paths, real record counts, and conversation titles.

## Command and installation

Install or upgrade the package inside the target environment (editable from a clean checkout or via `pipx`):

```sh
pip install -e ".[dev]"
```

Run an in-place refresh against an existing published library store:

```sh
cce library refresh --store-root /private/store --project-root /private/project
cce library verify --store-root /private/store --project-root /private/project
```

The same refresh with every optional flag, switching the vault to cards:

```sh
cce library refresh --store-root /private/store --project-root /private/project \
  --manifest /private/library-sources.json --vault-profile cards --prune-retired
```

- `--manifest` defaults to the published generation's recorded `sources.json` (except when that generation was created from a partial `resume_generation` manifest, which requires an explicit complete manifest). While an interrupted refresh is pending, the default is that attempt's own manifest, recorded in the refresh journal. The default is selected again under the refresh lock, and a manifest that changed in between is refused.
- `--vault-profile` takes `none`, `cards` or `full` and defaults to the published generation's active profile (`none`, `cards`, `full`, or a Zettel-free `legacy` layout).
- `--prune-retired` is opt-in. After the refreshed snapshot publishes it deletes only generations recorded in `library-all/retired-generations.json`, which publication writes when it replaces the current generation. Staged or failed candidates and builds in progress are never recorded there and are kept.

## Verified behavior

All checks below ran in isolated temporary directories using synthetic fixtures only; no live production corpus was read or rebuilt:

1. **Single-copy update and canonical history:** Verified that `refresh_library` mutates the active generation's `library.sqlite` in place (same generation path and file inode, no second staged database), appends new semantic revisions (`1.0.0` -> `1.1.0`) and `snapshots` observations without downgrading fuller bodies or deleting omitted sources, and removes retired generations when `--prune-retired` is passed.
2. **Published-reader leases:** An open published reader can finish on its original snapshot while refresh waits. New readers fail promptly during the wait, and refresh times out if the reader stays open. Publishing a separate generation leaves readers available. Both rollback-journal and refreshed stores can be opened from a read-only directory.
3. **Interruption and retry recovery:** Simulated interruption before reindexing, after clearing exports and between writing `report.json` and replacing `current.json`. CLI read and search, MCP read and search, and HTTP read and search refuse at each stage, and each retry publishes successfully. An interruption after replacing `current.json` leaves the committed snapshot available.
4. **Logical verification and refusals:** Verified `verify_candidate` and `cce library verify` over `database_verification: "logical"` generations (artifact SHA-256 digests, export parity, core + passage integrity, and recomputed `record_fingerprint` / `evidence_fingerprint`), tamper detection, bounded `history/snapshot-*.json` retention, and refusals for unpublished stores, Git-visible stores, held `publication.lock`, resume manifests, `v1` schemas, and legacy exports carrying reviewed Zettels.

Install the updated package and restart long-running servers before the first in-place refresh. Older readers hold no lease.

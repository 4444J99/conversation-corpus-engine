import { spawnSync } from 'node:child_process';
import { closeSync, constants, openSync } from 'node:fs';

// The helper locks the inherited open file description. The parent retains the
// shared lock after Python exits, until it closes its directory descriptor.
const acquire = `
import sys
from pathlib import Path
from conversation_corpus_engine.library_lease import lock_reader

try:
    lock_reader(Path(sys.argv[1]), 3)
except (OSError, ValueError) as error:
    sys.exit(str(error))
`;

export function acquireLibraryReadLease(root: string): () => void {
  const fd = openSync(root, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
  try {
    const result = spawnSync(process.env.CCE_LIBRARY_PYTHON || 'python3', ['-c', acquire, root], {
      encoding: 'utf8',
      stdio: ['ignore', 'ignore', 'pipe', fd],
      timeout: 5000,
    });
    if (result.status !== 0) {
      throw new Error(result.error?.message || result.stderr.trim() || 'CCE library lease unavailable');
    }
    return () => closeSync(fd);
  } catch (error) {
    closeSync(fd);
    throw error;
  }
}

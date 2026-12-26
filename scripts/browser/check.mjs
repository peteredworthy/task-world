import { readdir } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';
import { session, smoke } from './browser.mjs';

// Quick Change can have two documentation-only submissions before a first page exists.
// During this narrowly scoped bootstrap phase, prove the host can run real interactions.
const root = resolve(process.argv.slice(2).find(arg => arg !== '--bootstrap') ?? '.');
const entries = await readdir(root);
// Baselines include Task World's local settings and worktree manifest. Candidate
// snapshots omit both. Apply the same page requirement in either environment.
const bootstrap = process.argv.includes('--bootstrap') && entries.includes('SPEC.md') && entries.every(name =>
  ['.git', '.gitignore', '.task-world', 'SPEC.md', 'AGENTS.md', 'docs', 'routines',
   '.claude', '.worktree-manifest.json', '.DS_Store'].includes(name));
const run = await session(bootstrap ? fileURLToPath(new URL('./fixture/', import.meta.url)) : root);
try {
  const page = await smoke(run);
  const tests = await run.check();
  console.log(JSON.stringify({ scope: bootstrap ? 'host readiness only' : 'application', ...page, ...tests }));
} finally {
  await run.close();
}

import { execFile } from 'node:child_process';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { expect, it } from 'vitest';
import { readGraphProof } from './graphReadbackProof';

const run = promisify(execFile);

it('completes real graph API readback without changing an inherited foreign Git repository or index', async () => {
  const foreign = await mkdtemp(join(tmpdir(), 'graph-proof-foreign-git-'));
  const setupEnvironment = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.startsWith('GIT_')));
  try {
    await run('git', ['init', foreign], { env: setupEnvironment });
    await writeFile(join(foreign, 'sentinel.txt'), 'Keep this foreign staged content.\n');
    await run('git', ['add', 'sentinel.txt'], { cwd: foreign, env: setupEnvironment });
    const gitDirectory = join(foreign, '.git');
    const indexPath = join(gitDirectory, 'index');
    const configPath = join(gitDirectory, 'config');
    const indexBefore = await readFile(indexPath);
    const configBefore = await readFile(configPath);
    const parentEnvironment = { ...process.env };
    const inheritedEnvironment = Object.freeze({
      ...process.env,
      GIT_DIR: gitDirectory,
      GIT_WORK_TREE: foreign,
      GIT_INDEX_FILE: indexPath,
      GIT_COMMON_DIR: gitDirectory,
      GIT_OBJECT_DIRECTORY: join(gitDirectory, 'objects'),
    });

    const proof = await readGraphProof(inheritedEnvironment);

    expect(proof.completed).toBe(true);
    expect(proof.model_transport_used).toBe(false);
    expect(proof.responses['/detail'].status).toBe('completed');
    expect(proof.responses['/trace'].executions.length).toBeGreaterThan(0);
    expect(proof.responses['/node'].output_records.length).toBeGreaterThan(0);
    expect(await readFile(indexPath)).toEqual(indexBefore);
    expect(await readFile(configPath)).toEqual(configBefore);
    expect(process.env).toEqual(parentEnvironment);
    expect(inheritedEnvironment.GIT_DIR).toBe(gitDirectory);
    expect(inheritedEnvironment.GIT_INDEX_FILE).toBe(indexPath);
  } finally {
    await rm(foreign, { recursive: true, force: true });
  }
}, 30000);

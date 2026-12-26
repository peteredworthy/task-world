import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdir, mkdtemp, realpath, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { asset, session, smoke } from '../browser.mjs';

const fixture = fileURLToPath(new URL('../fixture', import.meta.url));
async function directory(t) {
  const path = await realpath(await mkdtemp(join(tmpdir(), 'browser-test-')));
  t.after(() => rm(path, { recursive: true, force: true }));
  return path;
}

test('access stays in the checkout and excludes hidden, non-static and linked files', async t => {
  const root = await directory(t);
  await writeFile(join(root, '.secret.json'), '{}');
  await writeFile(join(root, 'file.txt'), 'private');
  await symlink(join(fixture, 'index.html'), join(root, 'link.html'));
  for (const path of ['/.secret.json', '/%2esecret.json', '/file.txt', '/link.html', '/../index.html']) {
    await assert.rejects(asset(root, path));
  }
});

test('baseline metadata allows only a readiness check and never excuses a broken app', async t => {
  const root = await directory(t);
  const tool = fileURLToPath(new URL('../check.mjs', import.meta.url));
  const check = (...args) => promisify(execFile)(process.execPath, [tool, root, ...args]);
  await mkdir(join(root, '.claude'));
  await writeFile(join(root, '.claude/settings.local.json'), '{}');
  await writeFile(join(root, '.worktree-manifest.json'), '{}');
  await writeFile(join(root, 'SPEC.md'), 'Build the page.');
  const result = await check('--bootstrap');
  assert.equal(JSON.parse(result.stdout).scope, 'host readiness only');
  await assert.rejects(check(), /Cannot load index.html/);
  await writeFile(join(root, 'app.mjs'), 'export const status = 1;');
  await assert.rejects(check('--bootstrap'), /Cannot load index.html/);
  await writeFile(join(root, 'index.html'), '<main>Page</main>');
  await assert.rejects(check('--bootstrap'), /browser.tests.json/);
});

test('two concurrent sessions have independent DOM, input, cookies and viewports', async t => {
  const root = await directory(t);
  await writeFile(join(root, 'index.html'), '<body>Second app <script>document.body.append(document.cookie || "fresh"); document.cookie = "test=visited"</script>');
  const a = await session(fixture);
  t.after(() => a.close());
  const b = await session(root);
  t.after(() => b.close());
  const [left, right] = await Promise.all([
    a.inspect({ width: 390, steps: [{ fill: '#input', value: 'trial' }], screenshot: true }),
    b.inspect({ width: 1200 }),
  ]);
  assert.equal(left.width, 390);
  assert.match(left.text, /Read trial/);
  assert(left.image.length > 100);
  assert.equal(right.width, 1200);
  assert.equal(right.text, 'Second app fresh');
  assert.equal((await b.inspect({ reload: true })).text, 'Second app fresh');
  assert.match((await a.inspect({})).text, /Read trial/);
  assert.match((await a.inspect({ reload: true })).text, /Ready/);
  assert.deepEqual((await a.check()).passed, ['Playwright can interact with the page']);
  await assert.rejects(a.inspect({ url: 'https://outside.test/' }), /Unrecognized key/);
});

test('a failed assertion or broken page prevents a passing check', async t => {
  const root = await directory(t);
  const run = await session(root);
  t.after(() => run.close());
  await assert.rejects(smoke(run), /Cannot load index.html/);
  await writeFile(join(root, 'index.html'), '<main>Actual</main>');
  const suite = join(root, 'browser.tests.json');
  await writeFile(suite, JSON.stringify([{ name: 'counterexample', steps: [{ expect: 'main', contains: 'wrong' }] }]));
  await assert.rejects(run.check(), /counterexample/);
  await writeFile(suite, JSON.stringify([{ name: 'empty', steps: [{ click: 'main' }] }]));
  await assert.rejects(run.check(), /must assert/);
  await writeFile(join(root, 'index.html'), '<main>Test</main><script>throw Error("broken page")</script>');
  await assert.rejects(smoke(run), /broken page/);
});

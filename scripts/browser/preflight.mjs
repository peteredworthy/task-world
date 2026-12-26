// Prove the two transports against real Chromium without a paid model turn.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';

const clientInfo = { name: 'browser-preflight', version: '1.0.0' };
const cwd = fileURLToPath(new URL('./fixture', import.meta.url));
const entry = { command: process.execPath, args: [fileURLToPath(new URL('./server.mjs', import.meta.url))], cwd };

function checkScope(tools) {
  assert.deepEqual(tools.map(tool => tool.name).sort(), ['preview', 'run_tests']);
  for (const tool of tools) {
    assert.equal(tool.annotations?.readOnlyHint, true, tool.name + ' requires approval in unattended mode');
    assert.equal(tool.annotations?.openWorldHint, false);
    assert.equal(tool.annotations?.destructiveHint, false);
  }
}

async function exercise(label, call) {
  const result = await call('preview', {
    width: 390, height: 844, screenshot: true,
    steps: [{ fill: '#input', value: label }, { expect: '#result', contains: 'Read ' + label }],
  });
  assert(!result.isError, result.content[0].text);
  const page = JSON.parse(result.content[0].text);
  assert.deepEqual(page.errors, []);
  assert.equal(page.width, 390);
  assert(page.text.includes('Read ' + label));
  const jpeg = Buffer.from(result.content[1].data, 'base64');
  assert.equal(jpeg.readUInt16BE(), 0xffd8);
  const checks = await call('run_tests', {});
  assert(!checks.isError, checks.content[0].text);
  assert.equal(JSON.parse(checks.content[0].text).passed.length, 1);
  console.log(JSON.stringify({ label, status: 'passed', screenshotBytes: jpeg.length }));
}

async function appServer() {
  const home = await mkdtemp(join(tmpdir(), 'browser-preflight-'));
  const proc = spawn('codex', ['app-server', '--disable', 'apps'], {
    cwd, env: { PATH: process.env.PATH, HOME: process.env.HOME, CODEX_HOME: home,
      PLAYWRIGHT_BROWSERS_PATH: process.env.PLAYWRIGHT_BROWSERS_PATH },
    stdio: ['pipe', 'pipe', 'ignore'],
  });
  const exit = once(proc, 'close');
  const lines = createInterface({ input: proc.stdout });
  let id = 0;
  function rpc(method, params) {
    const request = ++id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Timed out in ' + method)), 20000);
      function receive(line) {
        const message = JSON.parse(line);
        if (message.id !== request) return;
        clearTimeout(timer);
        lines.off('line', receive);
        if (message.error) reject(new Error(message.error.message));
        else resolve(message.result);
      }
      lines.on('line', receive);
      proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: request, method, params }) + '\n');
    });
  }
  try {
    await rpc('initialize', { clientInfo, capabilities: { experimentalApi: true } });
    const { thread } = await rpc('thread/start', {
      cwd, ephemeral: true, approvalPolicy: 'never', sandbox: 'workspace-write',
      config: { mcp_servers: { browser: entry } },
    });
    const scope = { threadId: thread.id };
    const { data } = await rpc('mcpServerStatus/list', { ...scope, serverName: 'browser' });
    checkScope(Object.values(data[0]?.tools ?? {}));
    await exercise('codex-server', (tool, args) =>
      rpc('mcpServer/tool/call', { ...scope, server: 'browser', tool, arguments: args }));
  } finally {
    proc.stdin.end();
    const timer = setTimeout(() => proc.kill(), 3000);
    await exit;
    clearTimeout(timer);
    lines.close();
    await rm(home, { recursive: true, force: true });
  }
}

const direct = new Client(clientInfo);
try {
  await direct.connect(new StdioClientTransport(entry));
  checkScope((await direct.listTools()).tools);
  await exercise('direct-stdio', (name, args) => direct.callTool({ name, arguments: args }));
} finally {
  await direct.close();
}
await appServer();

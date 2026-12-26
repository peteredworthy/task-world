import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { preview, session } from './browser.mjs';

const server = new McpServer({ name: 'browser', version: '1.0.0' });
const root = process.cwd();
const run = await session(root);
let tail = Promise.resolve();
function serial(operation) {
  const pending = tail.then(operation);
  tail = pending.catch(() => {});
  return pending;
}
server.registerTool('preview', {
  description: 'Inspect local index.html in isolated headless Chromium. Set reload:true after editing. State persists for this session. Pass width, height, scrollY, screenshot:true and/or ordered steps. Use CSS selectors, e.g. [{"fill":"#amount","value":"10"},{"expect":"#result","contains":"10 years"}]. Also supports {"click":"button"}, {"press":"input","key":"Tab"}, {"visible":"canvas"}.',
  inputSchema: preview.shape,
  annotations: { readOnlyHint: true, destructiveHint: false, openWorldHint: false },
}, options => serial(async () => {
  const { image, ...summary } = await run.inspect(options);
  const content = [{ type: 'text', text: JSON.stringify(summary) }];
  if (image) content.push({ type: 'image', mimeType: 'image/jpeg', data: image.toString('base64') });
  return { content };
}));
server.registerTool('run_tests', {
  description: 'Run the checkout’s browser.tests.json with Playwright. JSON array of {name,width?,height?,steps} cases using preview steps. Include at least one expect or visible assertion per case. Each starts on a clean page. Reports layout overflow and load errors too.',
  inputSchema: {},
  annotations: { readOnlyHint: true, destructiveHint: false, openWorldHint: false },
}, () => serial(async () => ({
  content: [{ type: 'text', text: JSON.stringify(await run.check()) }],
})));
server.onclose = () => void run.close();
process.stdin.once('end', () => void server.close());
process.once('SIGTERM', () => void server.close());
await server.connect(new StdioServerTransport());

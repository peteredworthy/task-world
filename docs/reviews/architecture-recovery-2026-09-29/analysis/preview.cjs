// Local preview: expose only the finished presentation and explicitly cited files.
const http = require('node:http');
const fs = require('node:fs/promises');
const path = require('node:path');

async function createPreviewServer({root}) {
  const folder = 'docs/reviews/architecture-recovery-2026-09-29';
  const report = JSON.parse(await fs.readFile(path.join(root, folder, 'analysis/report.json'), 'utf8'));
  const presentations = new Set([folder + '/architecture-recovery.html', folder + '/presentation.template.html']);
  const allowed = new Set([...presentations, folder + '/analysis/report.json']);
  for (const finding of report.findings) {
    for (const evidence of finding.evidence) allowed.add(evidence.path);
  }
  const server = http.createServer(async (request, response) => {
    response.setHeader('Cache-Control', 'no-store');
    response.setHeader('X-Content-Type-Options', 'nosniff');
    if (!['GET', 'HEAD'].includes(request.method)) {
      response.writeHead(405, {'Allow': 'GET, HEAD'}).end();
      return;
    }
    let relative;
    try { relative = decodeURIComponent(new URL(request.url, 'http://127.0.0.1').pathname).slice(1); }
    catch { response.writeHead(400).end('Invalid URL'); return; }
    if (!relative) relative = folder + '/architecture-recovery.html';
    const absolute = path.resolve(root, relative);
    if (!allowed.has(relative) || !absolute.startsWith(path.resolve(root) + path.sep)) {
      response.writeHead(404).end('Not available in this preview');
      return;
    }
    try {
      const real = await fs.realpath(absolute);
      if (!real.startsWith(path.resolve(root) + path.sep)) {
        response.writeHead(404).end('Not available in this preview');
        return;
      }
      const content = await fs.readFile(real);
      response.setHeader('Content-Type', presentations.has(relative) ? 'text/html; charset=utf-8' : relative.endsWith('.json') ? 'application/json; charset=utf-8' : 'text/plain; charset=utf-8');
      response.writeHead(200).end(request.method === 'HEAD' ? undefined : content);
    } catch { response.writeHead(404).end('File unavailable'); }
  });
  return server;
}

module.exports = {createPreviewServer};
if (require.main === module) {
  createPreviewServer({root: path.resolve(__dirname, '../../../..')}).then(server => {
    server.listen(0, '127.0.0.1', () => {
      process.stdout.write('Presentation preview: http://127.0.0.1:' + server.address().port + '/docs/reviews/architecture-recovery-2026-09-29/architecture-recovery.html\n');
    });
    server.on('error', error => { process.stderr.write(error.message + '\n'); process.exitCode = 1; });
  }).catch(error => { process.stderr.write(error.message + '\n'); process.exitCode = 1; });
}

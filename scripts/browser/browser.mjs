import { readFile, realpath, stat } from 'node:fs/promises';
import { extname, resolve, sep } from 'node:path';
import { createHash } from 'node:crypto';
import { chromium, expect } from 'playwright/test';
import { z } from 'zod';

const origin = 'https://app.test';
const types = new Map(Object.entries({
  '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript',
  '.mjs': 'text/javascript', '.json': 'application/json', '.png': 'image/png',
  '.svg': 'image/svg+xml', '.jpeg': 'image/jpeg', '.jpg': 'image/jpeg',
  '.ico': 'image/x-icon', '.webp': 'image/webp', '.woff2': 'font/woff2',
}));

// Chromium receives intercepted static assets. There is no TCP listener, shared
// profile, arbitrary URL, browser-side eval tool or candidate-supplied Node code.
export async function asset(root, pathname) {
  const parts = decodeURIComponent(pathname).split('/').slice(1);
  if (parts.some(p => !p || p.startsWith('.') || p === 'node_modules' || p.includes('\\'))) {
    throw new Error('Invalid asset path');
  }
  const path = resolve(root, ...parts);
  const contentType = types.get(extname(path));
  if (!contentType || !path.startsWith(root + sep) || await realpath(path) !== path) {
    throw new Error('Only local static assets are allowed');
  }
  const info = await stat(path);
  if (!info.isFile() || info.size > 8 * 1024 * 1024) throw new Error('Invalid asset');
  return { contentType, body: await readFile(path) };
}

async function serve(route, root) {
  const { origin: target, pathname } = new URL(route.request().url());
  if (target !== origin || route.request().method() !== 'GET') return route.abort();
  try {
    const file = await asset(root, pathname === '/' ? '/index.html' : pathname);
    await route.fulfill({
      ...file,
      headers: {
        'Cache-Control': 'no-store',
        'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; frame-src 'none'; form-action 'none'; base-uri 'none'",
      },
    });
  } catch {
    await route.fulfill({ status: 404, body: 'Local asset unavailable' });
  }
}

const selector = z.string().min(1).max(300);
const step = z.union([
  z.strictObject({ fill: selector, value: z.string().max(1000) }),
  z.strictObject({ click: selector }),
  z.strictObject({ press: selector, key: z.string().max(40) }),
  z.strictObject({ expect: selector, contains: z.string().min(1).max(500) }),
  z.strictObject({ visible: selector }),
]);
const size = {
  width: z.number().int().min(300).max(1920).optional(),
  height: z.number().int().min(300).max(1400).optional(),
};
export const preview = z.strictObject({
  ...size,
  reload: z.boolean().default(false),
  steps: z.array(step).max(40).default([]),
  screenshot: z.boolean().default(false),
  scrollY: z.number().int().min(0).max(20000).optional(),
});
const suite = z.array(z.strictObject({
  ...size,
  name: z.string().trim().min(1).max(120),
  steps: z.array(step).min(1).max(40).refine(
    steps => steps.some(s => 'expect' in s || 'visible' in s),
    'Each test must assert text or visibility',
  ),
})).min(1).max(25);

export async function session(directory) {
  const root = await realpath(directory);
  const browser = await chromium.launch({ headless: true, timeout: 10000 });
  let page;
  let errors;
  async function open({width = 1280, height = 800}) {
    await page?.context().close();
    const context = await browser.newContext({
      viewport: { width, height }, serviceWorkers: 'block', acceptDownloads: false,
      offline: true, reducedMotion: 'reduce',
    });
    await context.route('**/*', route => serve(route, root));
    await context.routeWebSocket('**/*', socket => socket.close());
    page = await context.newPage();
    page.setDefaultTimeout(3000);
    errors = [];
    page.on('pageerror', err => errors.push(err.message));
    page.on('popup', popup => void popup.close());
    page.on('response', r => {
      if (r.status() >= 400) errors.push(r.status() + ' ' + r.url().slice(0, 160));
    });
    const response = await page.goto(origin + '/', { timeout: 6000 });
    if (!response?.ok()) throw new Error('Cannot load index.html from this checkout');
  }
  async function inspect(input) {
    const opts = preview.parse(input);
    if (!page || page.isClosed() || opts.reload) await open(opts);
    else if (opts.width || opts.height) {
      const viewport = page.viewportSize();
      await page.setViewportSize({
        width: opts.width ?? viewport.width, height: opts.height ?? viewport.height,
      });
    }
    for (const action of opts.steps) {
      if ('fill' in action) await page.locator(action.fill).fill(action.value);
      else if ('click' in action) await page.locator(action.click).click();
      else if ('press' in action) await page.locator(action.press).press(action.key);
      else if ('expect' in action) {
        await expect(page.locator(action.expect)).toContainText(action.contains, { timeout: 3000 });
      } else await page.locator(action.visible).waitFor({ state: 'visible' });
    }
    await page.evaluate(y => {
      if (y !== undefined) window.scrollTo(0, y);
      return new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done())));
    }, opts.scrollY);
    const image = opts.screenshot
      ? await page.screenshot({ type: 'jpeg', quality: 80, animations: 'disabled' }) : undefined;
    const summary = await page.evaluate(() => ({
      width: innerWidth, height: innerHeight, scrollHeight: document.documentElement.scrollHeight,
      overflow: Math.max(0, document.documentElement.scrollWidth - innerWidth),
      text: document.body.innerText.slice(0, 3800),
      fields: Array.from(document.querySelectorAll('input,button,select,textarea')).slice(0, 30)
        .map(el => ({ id: el.id, type: el.type, value: el.value.slice(0, 120) })),
    }));
    return { ...summary, errors: errors.slice(0, 8), image };
  }
  async function check() {
    const { body } = await asset(root, '/browser.tests.json');
    const tests = suite.parse(JSON.parse(body.toString()));
    const passed = [];
    for (const test of tests) {
      const { name, ...actions } = test;
      try {
        const result = await inspect({ ...actions, reload: true });
        if (result.errors.length) throw new Error(result.errors.join('\n'));
        if (result.overflow > 1) throw new Error('Horizontal overflow: ' + result.overflow + 'px');
        passed.push(name);
      } catch (error) {
        throw new Error(name + ': ' + error.message, { cause: error });
      }
    }
    return { passed };
  }
  return { inspect, check, close: () => browser.close() };
}

export async function smoke(run) {
  const { image, errors, text, overflow } = await run.inspect({ screenshot: true, reload: true });
  if (!image?.length || errors.length || !text.trim() || overflow > 1) {
    throw new Error('Page smoke check failed ' + JSON.stringify({ errors, overflow, text: text.slice(0, 180) }));
  }
  return { screenshotBytes: image.length, sha256: createHash('sha256').update(image).digest('hex') };
}

// Doubledouble ripper service.
//
// Drives us.doubledouble.top in a real browser to turn a music-service link into
// the actual audio file. A persistent, headed Chromium is kept warm for the life
// of the process, so the one-time bot check passes once and later rips reuse the
// session. The importer talks to this over localhost.
//
// API:
//   GET    /health      -> { ok, channel }
//   POST   /rip         { url, outDir } -> { id }
//   GET    /rip/<id>    -> { status: running|done|error|canceled, file?, name?, artist?, service?, error? }
//   DELETE /rip/<id>    -> { status: canceled }
import { chromium } from 'patchright';
import http from 'http';
import fs from 'fs';
import path from 'path';
import { Readable } from 'stream';

const PORT = Number(process.env.RIPPER_PORT || 4535);
const SITE = 'https://us.doubledouble.top/';
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36';
const PROFILE = process.env.RIPPER_PROFILE || path.join(process.env.TMPDIR || '/tmp', 'riper-profile');
const CHANNEL = process.env.RIPPER_CHANNEL || (fs.existsSync(systemChrome()) ? 'chrome' : '');

function systemChrome() {
  if (process.platform === 'darwin') return '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
  for (const p of ['/usr/bin/google-chrome', '/usr/bin/google-chrome-stable', '/usr/bin/chromium'])
    if (fs.existsSync(p)) return p;
  return '';
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let context = null;
async function ensureBrowser() {
  if (context) return context;
  fs.mkdirSync(PROFILE, { recursive: true });
  const opts = {
    headless: false, locale: 'en-US', timezoneId: 'America/Los_Angeles',
    viewport: { width: 1366, height: 900 },
    args: ['--no-sandbox', '--disable-blink-features=AutomationControlled'],
  };
  if (CHANNEL) opts.channel = CHANNEL;
  context = await chromium.launchPersistentContext(PROFILE, opts);
  console.log(`[riper] browser ready (channel=${CHANNEL || 'bundled'}, profile=${PROFILE})`);
  return context;
}

const jobs = new Map();

async function runRip(id, job, url, outDir) {
  const ctx = await ensureBrowser();
  const page = await ctx.newPage();
  job.page = page;
  const bail = () => job.aborted;
  let jobId = null;
  page.on('response', async (r) => {
    const u = r.url();
    if (u.includes('/dl') && !/\/dl\/[A-Za-z0-9]+$/.test(u) && r.request().method() === 'GET') {
      try { const j = await r.json(); if (j && j.success) jobId = j.id; } catch {}
    }
  });
  try {
    await page.goto(SITE, { waitUntil: 'networkidle', timeout: 60000 }).catch(() => {});
    if (bail()) return finish(job, 'canceled');
    await page.waitForFunction(() => window.turnstile, null, { timeout: 25000 }).catch(() => {});
    await page.fill('#dl-input', url);
    await page.uncheck('#external').catch(() => {});   // serve the file directly, no third-party host
    await page.click('#dl-button');
    for (let i = 0; i < 90 && !jobId; i++) {
      await sleep(1000); if (bail()) return finish(job, 'canceled');
      if (i === 12 || i === 24) await nudgeBotCheck(page);
    }
    if (!jobId) throw new Error('could not start the download (the site\'s bot check did not clear)');
    let done = null;
    for (let i = 0; i < 2400; i++) {
      await sleep(1500); if (bail()) return finish(job, 'canceled');
      done = await page.evaluate(async (jid) => (await (await fetch(`/dl/${jid}`)).json()), jobId).catch(() => null);
      if (done && (done.status === 'done' || done.status === 'error')) break;
    }
    if (!done || done.status !== 'done') {
      throw new Error(done && done.status === 'error' ? `the download failed: ${done.friendlyStatus || 'unknown error'}` : 'the download timed out');
    }
    job.name = done.current?.name; job.artist = done.current?.artist; job.service = done.service;
    const fileUrl = done.url.startsWith('http') ? done.url : SITE + done.url.replace(/^\.\//, '');
    const file = path.join(outDir, 'ripped.zip');
    if (bail()) return finish(job, 'canceled');
    await streamToFile(fileUrl, file);
    if (bail()) { fs.rmSync(file, { force: true }); return finish(job, 'canceled'); }
    finish(job, 'done', { file });
  } catch (e) {
    console.error(`[riper] job ${id} failed:`, e && e.stack || e);
    finish(job, 'error', { error: String(e && e.message || e) });
  } finally {
    await page.close().catch(() => {});
    job.page = null;
  }
}

function finish(job, status, extra = {}) {
  if (job.status === 'done') return;
  job.status = status;
  Object.assign(job, extra);
  console.log(`[riper] job ${job.id} -> ${status}${job.error ? ' (' + job.error + ')' : ''}`);
}

async function nudgeBotCheck(page) {
  const fr = await page.$('iframe[src*="challenges.cloudflare.com"]').catch(() => null);
  if (fr) { const b = await fr.boundingBox().catch(() => null); if (b) await page.mouse.click(b.x + 30, b.y + b.height / 2).catch(() => {}); }
}

async function streamToFile(fileUrl, dest) {
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const res = await fetch(fileUrl, { headers: { 'user-agent': UA, referer: SITE } });
      if (!res.ok) throw new Error(`file download failed (HTTP ${res.status})`);
      const node = Readable.fromWeb(res.body);
      await new Promise((resolve, reject) => {
        const out = fs.createWriteStream(dest);
        node.on('error', (e) => { fs.rmSync(dest, { force: true }); reject(e); });
        out.on('error', (e) => { fs.rmSync(dest, { force: true }); reject(e); });
        out.on('finish', resolve);
        node.pipe(out);
      });
      if (fs.existsSync(dest) && fs.statSync(dest).size > 0) return;
      throw new Error('the file download produced an empty file');
    } catch (e) {
      lastErr = e; console.error(`[riper] download attempt ${attempt + 1} failed:`, e && (e.cause || e.message || e));
      await sleep(1500);
    }
  }
  throw lastErr;
}

function readBody(req) {
  return new Promise((r) => { let b = ''; req.on('data', (c) => (b += c)); req.on('end', () => r(b)); });
}

const server = http.createServer(async (req, res) => {
  const send = (code, obj) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)); };
  try {
    if (req.method === 'GET' && req.url === '/health') return send(200, { ok: true, channel: CHANNEL });

    if (req.method === 'POST' && req.url === '/rip') {
      const { url, outDir } = JSON.parse((await readBody(req)) || '{}');
      if (!url || !outDir) return send(400, { error: 'url and outDir are required' });
      fs.mkdirSync(outDir, { recursive: true });
      const id = Math.random().toString(36).slice(2, 12);
      const job = { id, url, outDir, status: 'running', aborted: false, page: null };
      jobs.set(id, job);
      runRip(id, job, url, outDir).catch((e) => finish(job, 'error', { error: String(e && e.message || e) }));
      return send(200, { id });
    }

    const m = req.url && req.url.match(/^\/rip\/([a-z0-9]+)$/i);
    if (m) {
      const job = jobs.get(m[1]);
      if (!job) return send(404, { error: 'unknown id' });
      if (req.method === 'DELETE') {
        job.aborted = true;
        if (job.page) await job.page.close().catch(() => {});
        finish(job, job.status === 'done' ? 'done' : 'canceled');
        return send(200, { status: job.status });
      }
      return send(200, {
        status: job.status, file: job.file, name: job.name, artist: job.artist,
        service: job.service, error: job.error,
      });
    }
    send(404, { error: 'not found' });
  } catch (e) {
    console.error('[riper] request failed:', e && e.stack || e);
    send(500, { error: String(e && e.message || e) });
  }
});
server.listen(PORT, '127.0.0.1', () => console.log(`[riper] listening on 127.0.0.1:${PORT}`));

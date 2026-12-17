// Doubledouble ripper service.
//
// Drives us.doubledouble.top in a real browser to turn a music-service link into
// the actual audio file or zip archive. A persistent, headed Chromium is kept
// warm for the life of the process, so the one-time bot check passes once and
// later rips reuse the session. The importer talks to this over localhost.
//
// API:
//   GET    /health      -> { ok, channel }
//   POST   /rip         { url, outDir } -> { id }
//   GET    /rip/<id>    -> { status: running|done|error|canceled, file?, name?, artist?, service?, detail?, bytesDone?, bytesTotal?, error? }
//   DELETE /rip/<id>    -> { status: canceled }
import http from 'http';
import crypto from 'crypto';
import dns from 'dns';
import fs from 'fs';
import net from 'net';
import path from 'path';
import { Readable, Transform } from 'stream';
import { pipeline } from 'stream/promises';
import { pathToFileURL } from 'url';

const PORT = Number(process.env.RIPPER_PORT || 4535);
const SITE = 'https://us.doubledouble.top/';
const SITE_ORIGIN = new URL(SITE).origin;
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36';
const PROFILE = process.env.RIPPER_PROFILE || path.join(process.env.TMPDIR || '/tmp', 'riper-profile');
const WORK_ROOT = path.resolve(process.env.RIPPER_WORK_ROOT || '/buffer/url');
const TOKEN = (process.env.RIPPER_TOKEN || '').trim();
const MAX_BODY_BYTES = 64 * 1024;
const MAX_FILE_BYTES = Number(process.env.IMPORTER_MAX_FILE_BYTES || 5 * 1024 ** 3);
const DOWNLOAD_TIMEOUT_MS = Number(process.env.RIPPER_DOWNLOAD_TIMEOUT_MS || 20 * 60 * 1000);
const JOB_TTL_MS = 60 * 60 * 1000;
const CHANNEL = process.env.RIPPER_CHANNEL || (fs.existsSync(systemChrome()) ? 'chrome' : '');

const TERMINAL = new Set(['done', 'error', 'canceled']);
const JOB_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;

const ALLOWED_STREAM_SUFFIXES = [
  'spotify.com', 'spotify.link', 'spoti.fi',
  'music.apple.com', 'itunes.apple.com', 'apple.co',
  'music.amazon.com', 'music.amazon.co.uk', 'music.amazon.de', 'music.amazon.ca',
  'music.amazon.fr', 'music.amazon.it', 'music.amazon.es', 'music.amazon.nl',
  'music.amazon.se', 'music.amazon.pl', 'music.amazon.co.jp', 'music.amazon.com.au',
  'music.amazon.in', 'music.amazon.com.br', 'music.amazon.com.mx', 'amazonmusic.com',
  'soundcloud.com', 'snd.sc',
  'qobuz.com',
  'deezer.com', 'deezer.page.link', 'dzr.page.link',
  'deezer.fr', 'deezer.de', 'deezer.es', 'deezer.it', 'deezer.ru',
  'deezer.nl', 'deezer.pl', 'deezer.se', 'deezer.br', 'deezer.pt', 'deezer.co.uk',
  'tidal.com', 'tdl.sh',
  'napster.com', 'beatport.com', 'kkbox.com',
  'audius.co', 'audiomack.com',
  'music.yandex.ru', 'music.yandex.com',
  'pandora.com',
];

const MIME_EXT = {
  'application/zip': '.zip',
  'application/x-zip': '.zip',
  'application/x-zip-compressed': '.zip',
  'audio/flac': '.flac',
  'audio/x-flac': '.flac',
  'audio/mpeg': '.mp3',
  'audio/mp3': '.mp3',
  'audio/mp4': '.m4a',
  'audio/x-m4a': '.m4a',
  'audio/ogg': '.ogg',
  'audio/opus': '.opus',
  'audio/wav': '.wav',
  'audio/x-wav': '.wav',
  'audio/aiff': '.aiff',
  'audio/aac': '.aac',
};

function systemChrome() {
  if (process.platform === 'darwin') return '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
  for (const p of ['/usr/bin/google-chrome', '/usr/bin/google-chrome-stable', '/usr/bin/chromium'])
    if (fs.existsSync(p)) return p;
  return '';
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export function isAllowedStreamUrl(raw) {
  let u;
  try { u = new URL(raw); } catch { return false; }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
  if (u.username || u.password) return false;
  let host = u.hostname.toLowerCase().replace(/\.$/, '');
  if (host.startsWith('www.')) host = host.slice(4);
  return ALLOWED_STREAM_SUFFIXES.some((s) => host === s || host.endsWith('.' + s));
}

export function validateOutDir(outDir, workRoot = WORK_ROOT) {
  if (typeof outDir !== 'string' || !outDir.trim()) return null;
  const root = path.resolve(workRoot);
  const resolved = path.resolve(outDir);
  const rel = path.relative(root, resolved);
  if (!rel || rel.startsWith('..') || path.isAbsolute(rel)) return null;
  return resolved;
}

export function isPublicIp(ip) {
  const family = net.isIP(ip);
  if (family === 4) {
    const p = ip.split('.').map(Number);
    if (p[0] === 0 || p[0] === 10 || p[0] === 127) return false;
    if (p[0] === 100 && p[1] >= 64 && p[1] <= 127) return false;       // CGNAT
    if (p[0] === 169 && p[1] === 254) return false;                    // link-local / metadata
    if (p[0] === 172 && p[1] >= 16 && p[1] <= 31) return false;        // RFC1918
    if (p[0] === 192 && p[1] === 168) return false;                    // RFC1918
    if (p[0] === 192 && p[1] === 0 && (p[2] === 0 || p[2] === 2)) return false;
    if (p[0] === 198 && (p[1] === 18 || p[1] === 19)) return false;
    if (p[0] >= 224) return false;                                     // multicast & reserved
    return true;
  }
  if (family === 6) {
    const low = ip.toLowerCase().split('%')[0];
    if (low === '::' || low === '::1') return false;
    const mapped = low.match(/^::ffff:(\d+\.\d+\.\d+\.\d+)$/);
    if (mapped) return isPublicIp(mapped[1]);
    if (low.startsWith('fe8') || low.startsWith('fe9') || low.startsWith('fea') || low.startsWith('feb')) return false;
    if (low.startsWith('fc') || low.startsWith('fd')) return false;    // ULA
    if (low.startsWith('ff')) return false;                            // multicast
    if (low.startsWith('64:ff9b:')) return false;                      // NAT64
    if (low.startsWith('::ffff:0:')) return false;                     // SIIT
    return true;
  }
  return false;
}

function fatalError(msg) {
  return Object.assign(new Error(msg), { fatal: true });
}

async function assertPublicDownloadUrl(rawUrl, { allowHttp = false } = {}) {
  let u;
  try { u = new URL(rawUrl); } catch { throw fatalError('download URL is invalid'); }
  const okProto = allowHttp ? (u.protocol === 'https:' || u.protocol === 'http:') : u.protocol === 'https:';
  if (!okProto) throw fatalError(`disallowed download protocol: ${u.protocol}`);
  if (u.username || u.password) throw fatalError('download URL must not contain credentials');
  const host = u.hostname.replace(/^\[|\]$/g, '');
  if (net.isIP(host)) {
    if (!isPublicIp(host)) throw fatalError('download URL points at a private address');
    return u;
  }
  const addrs = await dns.promises.lookup(host, { all: true });
  if (!addrs.length || addrs.some((a) => !isPublicIp(a.address))) {
    throw fatalError('download URL resolves to a disallowed address');
  }
  return u;
}

export function pickFilename(disposition, fileUrl, contentType) {
  if (disposition) {
    const mExt = disposition.match(/filename\*\s*=\s*[^'\s;]*'[^'\s;]*'([^;\r\n]+)/i);
    if (mExt) {
      try {
        const clean = sanitizeLeaf(decodeURIComponent(mExt[1].trim().replace(/^"|"$/g, '')));
        if (clean) return clean;
      } catch {}
    }
    const mQuoted = disposition.match(/filename\s*=\s*"((?:\\.|[^"\\])+)"/i);
    if (mQuoted) {
      const clean = sanitizeLeaf(mQuoted[1].replace(/\\(.)/g, '$1'));
      if (clean) return clean;
    }
    const mTok = disposition.match(/filename\s*=\s*([^;\s\r\n]+)/i);
    if (mTok) {
      const clean = sanitizeLeaf(mTok[1]);
      if (clean) return clean;
    }
  }
  try {
    const leaf = decodeURIComponent(path.posix.basename(new URL(fileUrl).pathname));
    const clean = sanitizeLeaf(leaf);
    if (clean && path.extname(clean)) return clean;
  } catch {}
  const ctype = (contentType || '').split(';')[0].trim().toLowerCase();
  return 'ripped' + (MIME_EXT[ctype] || '.zip');
}

function sanitizeLeaf(name) {
  if (!name || name.includes('/') || name.includes('\\') || name === '.' || name === '..') return '';
  const cleaned = name.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').trim().replace(/\.+$/, '');
  return cleaned.slice(0, 150);
}

let context = null;
let launching = null;

function clearStaleLocks() {
  for (const name of ['SingletonLock', 'SingletonCookie', 'SingletonSocket']) {
    try { fs.rmSync(path.join(PROFILE, name), { force: true }); } catch {}
  }
}

async function ensureBrowser() {
  if (context) return context;
  if (launching) return launching;
  launching = (async () => {
    const { chromium } = await import('patchright');
    fs.mkdirSync(PROFILE, { recursive: true });
    clearStaleLocks();
    const opts = {
      headless: false,
      locale: 'en-US',
      timezoneId: 'America/Los_Angeles',
      viewport: { width: 1366, height: 900 },
      args: [
        '--no-sandbox',
        '--disable-dev-shm-usage',
        '--disable-blink-features=AutomationControlled',
      ],
    };
    if (CHANNEL) opts.channel = CHANNEL;
    const ctx = await chromium.launchPersistentContext(PROFILE, opts);
    ctx.on('close', () => {
      if (context === ctx) context = null;
      console.warn('[riper] browser context closed; will relaunch on next rip');
    });
    context = ctx;
    console.log(`[riper] browser ready (channel=${CHANNEL || 'bundled'}, profile=${PROFILE})`);
    return ctx;
  })();
  try {
    return await launching;
  } finally {
    launching = null;
  }
}

let ripChain = Promise.resolve();
function enqueueRip(fn) {
  const next = ripChain.then(fn, fn);
  ripChain = next.catch(() => {});
  return next;
}

function finish(job, status, extra = {}) {
  if (TERMINAL.has(job.status)) return;
  job.status = status;
  job.finishedAt = Date.now();
  Object.assign(job, extra);
  console.log(`[riper] job ${job.id} -> ${status}${job.error ? ' (' + job.error + ')' : ''}`);
}

async function nudgeBotCheck(page) {
  const fr = await page.$('iframe[src*="challenges.cloudflare.com"]').catch(() => null);
  if (fr) {
    const b = await fr.boundingBox().catch(() => null);
    if (b) await page.mouse.click(b.x + 30, b.y + b.height / 2).catch(() => {});
  }
}

export async function streamToFile(fileUrl, outDir, job, opts = {}) {
  const maxBytes = opts.maxBytes ?? MAX_FILE_BYTES;
  const timeoutMs = opts.timeoutMs ?? DOWNLOAD_TIMEOUT_MS;
  const skipPublicCheck = Boolean(opts.skipPublicCheck);
  const allowHttp = Boolean(opts.allowHttp);

  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    if (job.aborted) throw new Error('canceled');
    let partPath = '';
    try {
      let current = fileUrl;
      let res = null;
      const combined = AbortSignal.any([job.ac.signal, AbortSignal.timeout(timeoutMs)]);

      for (let hop = 0; hop < 6; hop++) {
        if (!skipPublicCheck) await assertPublicDownloadUrl(current, { allowHttp });
        res = await fetch(current, {
          headers: { 'user-agent': UA, referer: SITE },
          redirect: 'manual',
          signal: combined,
        });
        if (res.status >= 300 && res.status < 400) {
          const loc = res.headers.get('location');
          await res.body?.cancel?.().catch(() => {});
          if (!loc) throw new Error('download redirect had no target');
          current = new URL(loc, current).href;
          continue;
        }
        break;
      }

      if (!res || !res.ok || !res.body) {
        throw new Error(`file download failed (HTTP ${res ? res.status : 'none'})`);
      }

      const clen = Number(res.headers.get('content-length') || 0);
      if (Number.isFinite(clen) && clen > maxBytes) {
        await res.body.cancel().catch(() => {});
        throw fatalError(`file exceeds the ${Math.round(maxBytes / 1e9)} GB limit`);
      }
      job.bytesTotal = Number.isFinite(clen) && clen > 0 ? clen : 0;
      job.bytesDone = 0;

      const filename = pickFilename(res.headers.get('content-disposition'), current, res.headers.get('content-type'));
      const dest = path.join(outDir, filename);
      partPath = dest + '.part';
      let written = 0;

      const limiter = new Transform({
        transform(chunk, _enc, cb) {
          written += chunk.length;
          job.bytesDone = written;
          if (written > maxBytes) {
            cb(fatalError(`file exceeds the ${Math.round(maxBytes / 1e9)} GB limit`));
            return;
          }
          cb(null, chunk);
        },
      });

      await pipeline(Readable.fromWeb(res.body), limiter, fs.createWriteStream(partPath), { signal: combined });

      if (!fs.existsSync(partPath) || fs.statSync(partPath).size === 0) {
        fs.rmSync(partPath, { force: true });
        throw new Error('the file download produced an empty file');
      }
      fs.renameSync(partPath, dest);
      return dest;
    } catch (e) {
      if (partPath) fs.rmSync(partPath, { force: true });
      if (job.aborted) throw new Error('canceled');
      if (e && e.fatal) throw e;
      lastErr = e;
      console.error(`[riper] download attempt ${attempt + 1} failed:`, e && (e.cause || e.message || e));
      if (attempt < 2) await sleep(1500);
    }
  }
  throw lastErr;
}

async function runRip(id, job, url, outDir) {
  const bail = () => job.aborted;
  if (bail()) return finish(job, 'canceled');

  const ctx = await ensureBrowser();
  if (bail()) return finish(job, 'canceled');

  const page = await ctx.newPage();
  job.page = page;
  if (bail()) {
    await page.close().catch(() => {});
    job.page = null;
    return finish(job, 'canceled');
  }

  let jobId = null;
  let apiError = null;
  page.on('response', async (r) => {
    try {
      const u = new URL(r.url());
      if (u.origin !== SITE_ORIGIN) return;
      if (u.pathname.startsWith('/dl') && !/^\/dl\/[A-Za-z0-9_-]+$/.test(u.pathname) && r.request().method() === 'GET') {
        const j = await r.json().catch(() => null);
        if (j && j.success && typeof j.id === 'string' && JOB_ID_RE.test(j.id)) {
          jobId = j.id;
        } else if (j && j.success === false && j.error) {
          apiError = String(j.error);
        }
      }
    } catch {}
  });

  try {
    job.detail = 'Opening ripper page';
    await page.goto(SITE, { waitUntil: 'domcontentloaded', timeout: 45000 });
    if (bail()) return finish(job, 'canceled');

    await page.waitForSelector('#dl-input', { timeout: 30000 });
    if (bail()) return finish(job, 'canceled');

    await page.waitForFunction(() => Boolean(window.turnstile), null, { timeout: 25000 }).catch(() => {});
    if (bail()) return finish(job, 'canceled');

    job.detail = 'Submitting link';
    await page.fill('#dl-input', url);
    await page.uncheck('#external').catch(() => {});   // serve the file directly, no third-party host
    await page.click('#dl-button');

    for (let i = 0; i < 90 && !jobId && !apiError; i++) {
      await sleep(1000);
      if (bail()) return finish(job, 'canceled');
      if (i === 12 || i === 24 || i === 40) await nudgeBotCheck(page);
    }
    if (apiError) throw new Error(apiError);
    if (!jobId) throw new Error("could not start the download (the site's bot check did not clear)");
    if (!JOB_ID_RE.test(jobId)) throw new Error('received invalid download job id from ripper site');

    let done = null;
    let pollErrs = 0;
    let kickbacks = 0;
    for (let i = 0; i < 2400; i++) {
      await sleep(1500);
      if (bail()) return finish(job, 'canceled');
      const currentId = jobId;
      try {
        done = await page.evaluate(async (jid) => {
          const resp = await fetch(`/dl/${encodeURIComponent(jid)}`);
          return resp.json();
        }, currentId);
        pollErrs = 0;
      } catch {
        pollErrs += 1;
        if (pollErrs >= 10) throw new Error('lost contact with the ripper page while polling');
        continue;
      }
      if (done) {
        if (done.current?.name) job.name = done.current.name;
        if (done.current?.artist) job.artist = done.current.artist;
        if (done.service) job.service = done.service;
        if (typeof done.percent === 'number' && Number.isFinite(done.percent)) {
          const pct = Math.round(done.percent);
          const base = done.friendlyStatus || 'Ripping';
          job.detail = `${String(base).slice(0, 100)} (${pct}%)`;
        } else if (done.friendlyStatus) {
          job.detail = String(done.friendlyStatus).slice(0, 120);
        }
        if (done.status === 'done') break;
        if (done.status === 'error') {
          if (done.kickback === true && kickbacks < 3) {
            kickbacks += 1;
            console.log(`[riper] job ${id} got kickback #${kickbacks}, waiting for restarted id`);
            job.detail = 'Server requested retry, restarting…';
            apiError = null;
            for (let w = 0; w < 60 && jobId === currentId && !apiError; w++) {
              await sleep(1000);
              if (bail()) return finish(job, 'canceled');
              if (w === 12 || w === 24) await nudgeBotCheck(page);
            }
            if (apiError) throw new Error(apiError);
            if (jobId !== currentId) {
              done = null;
              continue;
            }
          }
          console.error(`[riper] job ${id} backend error payload:`, JSON.stringify(done));
          break;
        }
      }
    }
    if (!done || done.status !== 'done') {
      const reason = done && done.status === 'error'
        ? (done.message || done.error || done.friendlyStatus || 'unknown error')
        : null;
      throw new Error(reason ? `the download failed: ${reason}` : 'the download timed out');
    }
    if (!done.url || typeof done.url !== 'string') {
      throw new Error('the ripper finished without a download link');
    }

    job.name = done.current?.name || job.name;
    job.artist = done.current?.artist || job.artist;
    job.service = done.service || job.service;
    job.detail = 'Downloading file';

    const fileUrl = new URL(done.url, SITE).href;
    if (bail()) return finish(job, 'canceled');
    const file = await streamToFile(fileUrl, outDir, job);
    if (bail()) {
      fs.rmSync(file, { force: true });
      return finish(job, 'canceled');
    }
    finish(job, 'done', { file, detail: null });
  } catch (e) {
    if (bail()) {
      finish(job, 'canceled');
    } else {
      console.error(`[riper] job ${id} failed:`, e && e.stack || e);
      finish(job, 'error', { error: String(e && e.message || e) });
    }
  } finally {
    await page.close().catch(() => {});
    job.page = null;
  }
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let bytes = 0;
    const chunks = [];
    req.on('data', (c) => {
      bytes += c.length;
      if (bytes > MAX_BODY_BYTES) {
        reject(Object.assign(new Error('request body too large'), { statusCode: 413 }));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    req.on('error', reject);
  });
}

export function createServer(opts = {}) {
  const token = opts.token !== undefined ? opts.token : TOKEN;
  const workRoot = opts.workRoot || WORK_ROOT;
  const ripRunner = opts.runRip || runRip;
  const jobs = new Map();

  function pruneJobs() {
    const now = Date.now();
    for (const [id, job] of jobs.entries()) {
      if (job.finishedAt && now - job.finishedAt > JOB_TTL_MS) jobs.delete(id);
    }
  }

  const server = http.createServer(async (req, res) => {
    const send = (code, obj) => {
      if (res.writableEnded) return;
      res.writeHead(code, { 'content-type': 'application/json' });
      res.end(JSON.stringify(obj));
    };
    try {
      if (req.method === 'GET' && req.url === '/health') {
        return send(200, { ok: true, channel: CHANNEL });
      }

      // Reject cross-origin browser requests and verify per-boot bearer token.
      if (req.headers.origin) {
        return send(403, { error: 'browser origin not allowed' });
      }
      if (token) {
        const auth = req.headers.authorization || '';
        const expected = `Bearer ${token}`;
        if (auth.length !== expected.length || !crypto.timingSafeEqual(Buffer.from(auth), Buffer.from(expected))) {
          return send(401, { error: 'unauthorized' });
        }
      }

      pruneJobs();

      if (req.url === '/rip') {
        if (req.method !== 'POST') return send(405, { error: 'method not allowed' });
        let parsed;
        try {
          parsed = JSON.parse((await readBody(req)) || '{}');
        } catch (e) {
          return send(e && e.statusCode === 413 ? 413 : 400, { error: e && e.statusCode === 413 ? 'request too large' : 'invalid JSON' });
        }
        const { url, outDir } = parsed || {};
        if (!url || !outDir) return send(400, { error: 'url and outDir are required' });
        if (!isAllowedStreamUrl(url)) return send(400, { error: 'unsupported streaming URL' });
        const safeDir = validateOutDir(outDir, workRoot);
        if (!safeDir) return send(400, { error: 'invalid outDir' });

        fs.mkdirSync(safeDir, { recursive: true });
        const id = crypto.randomBytes(12).toString('hex');
        const job = {
          id, url, outDir: safeDir, status: 'running', aborted: false,
          page: null, ac: new AbortController(), detail: 'Queued',
          bytesDone: 0, bytesTotal: 0, finishedAt: null,
        };
        jobs.set(id, job);
        enqueueRip(() => ripRunner(id, job, url, safeDir)).catch((e) => {
          finish(job, 'error', { error: String(e && e.message || e) });
        });
        return send(200, { id });
      }

      const m = req.url && req.url.match(/^\/rip\/([a-z0-9]+)$/i);
      if (m) {
        const job = jobs.get(m[1]);
        if (!job) return send(404, { error: 'unknown id' });
        if (req.method === 'DELETE') {
          job.aborted = true;
          job.ac.abort();
          if (job.page) await job.page.close().catch(() => {});
          finish(job, 'canceled');
          return send(200, { status: job.status });
        }
        if (req.method !== 'GET') return send(405, { error: 'method not allowed' });
        return send(200, {
          status: job.status,
          file: job.file,
          name: job.name,
          artist: job.artist,
          service: job.service,
          detail: job.detail,
          bytesDone: job.bytesDone,
          bytesTotal: job.bytesTotal,
          error: job.error,
        });
      }
      send(404, { error: 'not found' });
    } catch (e) {
      console.error('[riper] request failed:', e && e.stack || e);
      send(500, { error: 'internal ripper error' });
    }
  });

  return server;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  process.on('unhandledRejection', (err) => console.error('[riper] unhandledRejection:', err));
  process.on('uncaughtException', (err) => console.error('[riper] uncaughtException:', err));

  const server = createServer();
  const shutdown = async () => {
    server.close();
    if (context) await context.close().catch(() => {});
    process.exit(0);
  };
  process.on('SIGTERM', shutdown);
  process.on('SIGINT', shutdown);

  server.listen(PORT, '127.0.0.1', () => console.log(`[riper] listening on 127.0.0.1:${PORT}`));
}

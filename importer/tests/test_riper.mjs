import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import {
  cleanErrorMessage,
  createServer,
  isAlbumUrl,
  isAllowedStreamUrl,
  isPublicIp,
  normalizeTrackLinks,
  pickFilename,
  runPool,
  streamToFile,
  validateOutDir,
} from '../riper/server.js';

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address();
      resolve(addr.port);
    });
  });
}

test('isAllowedStreamUrl accepts streaming hosts and rejects non-music / evil hosts', () => {
  assert.equal(isAllowedStreamUrl('https://open.spotify.com/track/123'), true);
  assert.equal(isAllowedStreamUrl('https://music.apple.com/us/album/1'), true);
  assert.equal(isAllowedStreamUrl('https://music.amazon.com/albums/B001'), true);
  assert.equal(isAllowedStreamUrl('https://m.deezer.fr/track/99'), true);
  assert.equal(isAllowedStreamUrl('https://evil-spotify.com/track/123'), false);
  assert.equal(isAllowedStreamUrl('https://www.apple.com/'), false);
  assert.equal(isAllowedStreamUrl('https://disk.yandex.ru/d/abc'), false);
  assert.equal(isAllowedStreamUrl('file:///etc/passwd'), false);
  assert.equal(isAllowedStreamUrl('https://user:pass@open.spotify.com/track/1'), false);
});

test('isPublicIp blocks loopback, RFC1918, metadata, multicast, and NAT64', () => {
  assert.equal(isPublicIp('93.184.216.34'), true);
  assert.equal(isPublicIp('2606:2800:220:1:248:1893:25c8:1946'), true);
  for (const ip of [
    '127.0.0.1', '10.0.0.1', '172.16.0.5', '192.168.1.1',
    '169.254.169.254', '100.64.0.1', '224.0.0.1', '0.0.0.0',
    '::1', '::', '::ffff:127.0.0.1', 'fe80::1', 'fc00::1', 'ff02::1', '64:ff9b::127.0.0.1',
  ]) {
    assert.equal(isPublicIp(ip), false, `expected ${ip} to be rejected`);
  }
});

test('validateOutDir confines writes inside workRoot', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'riper-root-'));
  try {
    assert.ok(validateOutDir(path.join(root, 'job1'), root));
    assert.equal(validateOutDir(root, root), null);
    assert.equal(validateOutDir(path.join(root, '..', 'escape'), root), null);
    assert.equal(validateOutDir('/etc', root), null);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('pickFilename extracts disposition, URL basename, or MIME extension', () => {
  assert.equal(pickFilename("attachment; filename*=UTF-8''01%20Song.flac", 'https://x/dl/1', 'application/octet-stream'), '01 Song.flac');
  assert.equal(pickFilename('attachment; filename="Album; Deluxe.zip"', 'https://x/dl/1', 'application/zip'), 'Album; Deluxe.zip');
  assert.equal(pickFilename(null, 'https://x/dl/track.flac', 'application/octet-stream'), 'track.flac');
  assert.equal(pickFilename(null, 'https://x/dl/abc123', 'audio/flac'), 'ripped.flac');
  assert.equal(pickFilename(null, 'https://x/dl/abc123', 'application/zip'), 'ripped.zip');
});

test('streamToFile enforces size cap, cleans .part, and aborts via AbortController', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'riper-dl-'));
  const fileSrv = http.createServer((req, res) => {
    if (req.url === '/ok.flac') {
      res.writeHead(200, { 'content-type': 'audio/flac', 'content-length': '12' });
      res.end('fLaC12345678');
      return;
    }
    if (req.url === '/big') {
      res.writeHead(200, { 'content-type': 'application/zip' });
      res.end(Buffer.alloc(4096, 65));
      return;
    }
    if (req.url === '/slow') {
      res.writeHead(200, { 'content-type': 'application/zip' });
      res.write(Buffer.alloc(16, 66));
      const t = setTimeout(() => res.end(), 10000);
      req.on('close', () => clearTimeout(t));
      return;
    }
    res.writeHead(404).end();
  });

  const port = await listen(fileSrv);
  try {
    // 1. SSRF guard rejects loopback when skipPublicCheck is false
    const job0 = { aborted: false, ac: new AbortController(), bytesDone: 0, bytesTotal: 0 };
    await assert.rejects(
      streamToFile(`https://127.0.0.1:${port}/ok.flac`, dir, job0),
      /private address/,
    );

    // 2. Valid FLAC download picks .flac filename cleanly
    const job1 = { aborted: false, ac: new AbortController(), bytesDone: 0, bytesTotal: 0 };
    const dest = await streamToFile(`http://127.0.0.1:${port}/ok.flac`, dir, job1, {
      skipPublicCheck: true,
      allowHttp: true,
    });
    assert.equal(path.basename(dest), 'ok.flac');
    assert.equal(fs.readFileSync(dest, 'utf8'), 'fLaC12345678');

    // 3. Size cap rejects oversized stream and leaves no .part file
    const job2 = { aborted: false, ac: new AbortController(), bytesDone: 0, bytesTotal: 0 };
    await assert.rejects(
      streamToFile(`http://127.0.0.1:${port}/big`, dir, job2, {
        skipPublicCheck: true,
        allowHttp: true,
        maxBytes: 1024,
      }),
      /limit/,
    );
    assert.equal(fs.readdirSync(dir).some((f) => f.endsWith('.part')), false);

    // 4. AbortController cancels in-flight download promptly
    const job3 = { aborted: false, ac: new AbortController(), bytesDone: 0, bytesTotal: 0 };
    setTimeout(() => { job3.aborted = true; job3.ac.abort(); }, 100);
    await assert.rejects(
      streamToFile(`http://127.0.0.1:${port}/slow`, dir, job3, {
        skipPublicCheck: true,
        allowHttp: true,
      }),
      /canceled/,
    );
  } finally {
    fileSrv.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('HTTP server enforces bearer auth, Origin check, outDir confinement, 400/405, and DELETE cancel', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'riper-srv-'));
  const token = 'test-bearer-123';
  const srv = createServer({
    token,
    workRoot: root,
    runRip: async (_id, job) => {
      await new Promise((resolve) => {
        job.ac.signal.addEventListener('abort', resolve, { once: true });
      });
      // Simulate throwing after abort to verify finish() does NOT overwrite 'canceled' with 'error'
      throw new Error('page closed');
    },
  });
  const port = await listen(srv);
  const base = `http://127.0.0.1:${port}`;
  const auth = { authorization: `Bearer ${token}` };

  try {
    // Health stays open
    let r = await fetch(`${base}/health`);
    assert.equal(r.status, 200);

    // Missing token -> 401
    r = await fetch(`${base}/rip`, { method: 'POST', body: '{}' });
    assert.equal(r.status, 401);

    // Cross-origin header -> 403
    r = await fetch(`${base}/rip`, { method: 'POST', headers: { ...auth, origin: 'https://evil.test' }, body: '{}' });
    assert.equal(r.status, 403);

    // Invalid JSON -> 400
    r = await fetch(`${base}/rip`, { method: 'POST', headers: auth, body: 'not-json' });
    assert.equal(r.status, 400);

    // Wrong method -> 405
    r = await fetch(`${base}/rip`, { method: 'GET', headers: auth });
    assert.equal(r.status, 405);

    // Escaping outDir -> 400
    r = await fetch(`${base}/rip`, {
      method: 'POST',
      headers: auth,
      body: JSON.stringify({ url: 'https://open.spotify.com/track/1', outDir: path.join(root, '..', 'outside') }),
    });
    assert.equal(r.status, 400);

    // Valid rip -> starts running, DELETE cancels and stays 'canceled'
    r = await fetch(`${base}/rip`, {
      method: 'POST',
      headers: auth,
      body: JSON.stringify({ url: 'https://open.spotify.com/track/1', outDir: path.join(root, 'jobA') }),
    });
    assert.equal(r.status, 200);
    const { id } = await r.json();

    // Unsupported method on /rip/<id> -> 405
    r = await fetch(`${base}/rip/${id}`, { method: 'PUT', headers: auth });
    assert.equal(r.status, 405);

    // Cancel via DELETE
    r = await fetch(`${base}/rip/${id}`, { method: 'DELETE', headers: auth });
    assert.equal(r.status, 200);
    assert.equal((await r.json()).status, 'canceled');

    // Wait a tick and verify status stayed 'canceled' (not overwritten by 'error')
    await new Promise((res) => setTimeout(res, 50));
    r = await fetch(`${base}/rip/${id}`, { method: 'GET', headers: auth });
    assert.equal(r.status, 200);
    assert.equal((await r.json()).status, 'canceled');
  } finally {
    srv.close();
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('cleanErrorMessage strips doubledouble HTML markup cleanly', () => {
  const raw = 'An extractor error occured. Report this request ID <code>jo1QMSU</code> AND <b>the URL in text</b>.<sup><a href="/stats/" target="_blank">click here</a></sup>';
  const clean = cleanErrorMessage(raw);
  assert.equal(clean, 'An extractor error occured. Report this request ID jo1QMSU AND the URL in text .');
  assert.equal(clean.includes('<'), false);
});

test('isAlbumUrl and normalizeTrackLinks identify album URLs and canonicalize track links', () => {
  assert.equal(isAlbumUrl('https://music.amazon.com/albums/B01MYLDW20'), true);
  assert.equal(isAlbumUrl('https://music.amazon.com/tracks/B01N3V7NW4'), false);
  assert.equal(isAlbumUrl('https://music.amazon.com/albums/B01MYLDW20?trackAsin=B01N3V7NW4'), false);
  assert.equal(isAlbumUrl('https://open.spotify.com/album/abc123'), true);
  assert.equal(isAlbumUrl('https://open.spotify.com/track/abc123'), false);
  assert.equal(isAlbumUrl('https://music.apple.com/us/album/la-la-land/1178532820'), true);
  assert.equal(isAlbumUrl('https://music.apple.com/us/album/la-la-land/1178532820?i=1178533001'), false);

  const amazonTracks = normalizeTrackLinks('https://music.amazon.com/albums/B01MYLDW20', [
    { href: 'https://music.amazon.com/tracks/B01N3V7NW4?ref=abc', title: 'Another Day Of Sun' },
    { href: 'https://music.amazon.com/tracks/B01N3V7NW4', title: 'Duplicate' },
    { href: 'https://music.amazon.com/albums/B01MYLDW20?trackAsin=B01N3V7LN3', title: 'Someone In The Crowd' },
    { href: 'https://music.amazon.com/artists/B001', title: 'Artist link' },
  ]);
  assert.deepEqual(amazonTracks, [
    { url: 'https://music.amazon.com/tracks/B01N3V7NW4', title: 'Another Day Of Sun' },
    { url: 'https://music.amazon.com/tracks/B01N3V7LN3', title: 'Someone In The Crowd' },
  ]);
});

test('runPool executes up to concurrency items in parallel and preserves result order', async () => {
  let active = 0;
  let peak = 0;
  const items = [1, 2, 3, 4, 5, 6, 7, 8];
  const results = await runPool(items, 4, async (n) => {
    active += 1;
    if (active > peak) peak = active;
    await new Promise((r) => setTimeout(r, 25));
    active -= 1;
    return n * 10;
  });
  assert.equal(peak, 4);
  assert.deepEqual(results, [10, 20, 30, 40, 50, 60, 70, 80]);
});

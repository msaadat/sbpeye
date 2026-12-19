// Records a ~90-second product demo of SBPEye to MP4.
//
//   node --env-file=<dir>/demo.env scripts/demo/record.mjs [--out demo.mp4] [--theme light|dark]
//
// Point it at a throwaway instance, not the real one: the chat scene writes a conversation
// as the demo user. `scripts/demo/prepare.sh` builds such an instance's data root and
// writes the demo.env this reads (DEMO_EMAIL, DEMO_PASSWORD, DEMO_BASE_URL).
//
// Why not Playwright's own `recordVideo`: it encodes VP8 at a fixed low bitrate and text
// comes out smeared. Instead this takes Chrome's screencast frames (JPEG, every repaint,
// each with its own timestamp) and hands them to ffmpeg with their real durations, so
// idle stretches cost one frame and nothing is resampled until the final encode.
//
// Headless Chrome draws no pointer, so the page gets a fake one, driven by real mouse
// events; captions are drawn into the page too, so they are in the frames rather than
// burned in afterwards. The one stretch whose length is not ours — the model writing its
// answer — is fast-forwarded (`fastForward`) rather than cut, so it still reads as live.

import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { parseArgs } from 'node:util';

const { values: args } = parseArgs({
  options: {
    out: { type: 'string', default: 'demo.mp4' },
    theme: { type: 'string', default: 'light' },
    'keep-frames': { type: 'boolean', default: false },
  },
});

const BASE = process.env.DEMO_BASE_URL || 'http://127.0.0.1:8126';
const EMAIL = process.env.DEMO_EMAIL;
const PASSWORD = process.env.DEMO_PASSWORD;
if (!EMAIL || !PASSWORD) {
  console.error('DEMO_EMAIL and DEMO_PASSWORD must be set (see scripts/demo/prepare.sh).');
  process.exit(2);
}

// Playwright is not a project dependency; use whichever copy this machine has.
async function loadPlaywright() {
  const candidates = [process.env.PLAYWRIGHT_MODULE, 'playwright'].filter(Boolean);
  for (const spec of candidates) {
    try { return await import(spec); } catch { /* next */ }
  }
  console.error('Playwright not found. `npm i -g playwright`, or set PLAYWRIGHT_MODULE to its index.mjs.');
  process.exit(2);
}
const { chromium } = await loadPlaywright();

// 1600×900 CSS pixels at 1.2× is exactly 1920×1080 device pixels: the app lays out as on
// a laptop, and the frames are full-HD without any scaling.
const VIEW = { width: 1600, height: 900 };
const SCALE = 1.2;
const FPS = 30;

// The circulars and law the tour visits. IFRS 9 because its chain consolidates cleanly
// (9 circulars, every change attributed); the AML/CFT/CPF Regulations because they carry
// a summary, extracted values and the circulars acting on them.
const DEMO = {
  search: 'IFRS 9',
  circularRef: 'BPRD Circular No. 03 of 2022',
  lawFilter: 'AML',
  lawTitle: 'Anti-Money Laundering, Combating the Financing',
  question: 'When must banks implement IFRS 9, and how has that timeline changed since 2022?',
};

// --------------------------------------------------------------------------- overlay

// Runs in the page on every document load. Cursor, click ripple, caption and title card.
const OVERLAY = () => {
  const install = () => {
    if (document.getElementById('demo-cursor')) return;
    const style = document.createElement('style');
    style.textContent = `
      #demo-cursor { position: fixed; left: 0; top: 0; width: 22px; height: 22px; z-index: 2147483647;
        pointer-events: none; transform: translate(-100px, -100px); will-change: transform;
        filter: drop-shadow(0 1px 2px rgba(0,0,0,.35)); }
      .demo-ripple { position: fixed; z-index: 2147483646; pointer-events: none; width: 36px; height: 36px;
        margin: -18px 0 0 -18px; border-radius: 50%; background: rgba(16, 89, 65, .35);
        animation: demo-ripple .5s ease-out forwards; }
      @keyframes demo-ripple { from { transform: scale(.3); opacity: 1 } to { transform: scale(1.6); opacity: 0 } }
      #demo-caption { position: fixed; left: 50%; bottom: 28px; z-index: 2147483645; pointer-events: none;
        transform: translate(-50%, 12px); opacity: 0; transition: opacity .45s ease, transform .45s ease;
        max-width: 980px; padding: 14px 26px 14px 22px; border-radius: 14px; border-left: 5px solid #c9a227;
        background: rgba(12, 32, 25, .92); color: #fff; box-shadow: 0 10px 30px rgba(0,0,0,.25);
        font: 500 21px/1.35 Inter, system-ui, sans-serif; letter-spacing: -.005em; }
      #demo-caption.top { top: 22px; bottom: auto; }
      #demo-caption.on { opacity: 1; transform: translate(-50%, 0); }
      #demo-caption small { display: block; margin-top: 3px; font-size: 15px; font-weight: 400; color: #b9d3c8; }
      #demo-ff { position: fixed; right: 26px; top: 22px; z-index: 2147483645; pointer-events: none;
        padding: 6px 14px; border-radius: 999px; background: rgba(12,32,25,.85); color: #fff;
        font: 600 16px Inter, system-ui, sans-serif; opacity: 0; transition: opacity .3s; }
      #demo-ff.on { opacity: 1; }
      #demo-card { position: fixed; inset: 0; z-index: 2147483644; display: grid; place-content: center;
        text-align: center; background: radial-gradient(ellipse at 50% 40%, #145c45 0%, #0b2a20 70%);
        color: #fff; font-family: Inter, system-ui, sans-serif; opacity: 0; pointer-events: none;
        transition: opacity .7s ease; }
      #demo-card.on { opacity: 1; }
      #demo-card .mark { margin: 0 auto 22px; width: 84px; height: 84px; border-radius: 20px; display: grid;
        place-content: center; font-weight: 800; font-size: 26px; color: #0b2a20;
        background: linear-gradient(135deg, #e3c45a, #c9a227); }
      #demo-card h1 { margin: 0; font-size: 64px; font-weight: 700; letter-spacing: -.02em; }
      #demo-card p { margin: 14px 0 0; font-size: 24px; color: #cfe3da; }`;
    document.documentElement.appendChild(style);

    const cursor = document.createElement('div');
    cursor.id = 'demo-cursor';
    cursor.innerHTML = `<svg viewBox="0 0 24 24" width="22" height="22"><path d="M4 2.5l15.5 9.2-6.9 1.4 3.9 7.6-2.7 1.4-3.9-7.7-5.9 4.4z"
      fill="#111" stroke="#fff" stroke-width="1.4" stroke-linejoin="round"/></svg>`;
    document.documentElement.appendChild(cursor);
    const saved = JSON.parse(sessionStorage.getItem('demo-cursor') || 'null');
    if (saved) cursor.style.transform = `translate(${saved.x - 3}px, ${saved.y - 2}px)`;
    addEventListener('mousemove', (e) => {
      cursor.style.transform = `translate(${e.clientX - 3}px, ${e.clientY - 2}px)`;
      sessionStorage.setItem('demo-cursor', JSON.stringify({ x: e.clientX, y: e.clientY }));
    }, true);
    // A red squiggle under "IFRS" is not something to put in a demo.
    addEventListener('focusin', (e) => { if ('spellcheck' in e.target) e.target.spellcheck = false; }, true);
    addEventListener('mousedown', (e) => {
      const r = document.createElement('div');
      r.className = 'demo-ripple';
      r.style.left = `${e.clientX}px`;
      r.style.top = `${e.clientY}px`;
      document.documentElement.appendChild(r);
      setTimeout(() => r.remove(), 600);
    }, true);

    for (const id of ['demo-caption', 'demo-ff', 'demo-card']) {
      const el = document.createElement('div');
      el.id = id;
      document.documentElement.appendChild(el);
    }
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', install);
  else install();
};

// --------------------------------------------------------------------------- recorder

const framesDir = mkdtempSync(join(tmpdir(), 'sbpeye-demo-'));
const frames = []; // { file, t }  t = screencast timestamp, seconds
const fastSegments = []; // { start, end, factor }  same clock as frames
let frameWrites = [];

const nowSec = () => Date.now() / 1000;

async function startScreencast(page) {
  const cdp = await page.context().newCDPSession(page);
  // Frame timestamps are the compositor's; fast-forward segments are marked on ours. Pin
  // the two together at the first frame, in case they are not the same clock.
  let skew = null;
  cdp.on('Page.screencastFrame', ({ data, metadata, sessionId }) => {
    cdp.send('Page.screencastFrameAck', { sessionId }).catch(() => {});
    const file = join(framesDir, `f${String(frames.length).padStart(6, '0')}.jpg`);
    const stamp = metadata.timestamp ?? nowSec();
    skew ??= Math.abs(nowSec() - stamp) > 1 ? nowSec() - stamp : 0;
    frames.push({ file, t: stamp + skew });
    frameWrites.push(writeFile(file, Buffer.from(data, 'base64')));
  });
  await cdp.send('Page.startScreencast', {
    format: 'jpeg',
    quality: 92,
    maxWidth: Math.round(VIEW.width * SCALE),
    maxHeight: Math.round(VIEW.height * SCALE),
    everyNthFrame: 1,
  });
  return async () => {
    await cdp.send('Page.stopScreencast').catch(() => {});
    await Promise.all(frameWrites);
  };
}

// Turns timestamped frames into a constant-rate MP4. Each frame is held until the next
// one arrived; time inside a fast-forward segment is divided by its factor.
function encode(outPath, endT) {
  const scaled = (a, b) => {
    let d = b - a;
    for (const s of fastSegments) {
      const overlap = Math.max(0, Math.min(b, s.end) - Math.max(a, s.start));
      d -= overlap - overlap / s.factor;
    }
    return d;
  };
  const lines = ['ffconcat version 1.0'];
  let total = 0;
  frames.forEach((f, i) => {
    const next = i + 1 < frames.length ? frames[i + 1].t : endT;
    const d = Math.max(scaled(f.t, next), 0.001);
    total += d;
    lines.push(`file '${f.file}'`, `duration ${d.toFixed(4)}`);
  });
  // The concat demuxer ignores the last entry's duration unless the file is repeated.
  lines.push(`file '${frames.at(-1).file}'`);
  const list = join(framesDir, 'frames.ffconcat');
  writeFileSync(list, lines.join('\n'));

  const fadeOut = Math.max(total - 0.8, 0).toFixed(2);
  execFileSync('ffmpeg', [
    '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', list,
    '-vf', `scale=1920:1080:flags=lanczos,fps=${FPS},fade=t=in:st=0:d=0.6,fade=t=out:st=${fadeOut}:d=0.8,format=yuv420p`,
    '-c:v', 'libx264', '-preset', 'slow', '-crf', '17', '-movflags', '+faststart', outPath,
  ], { stdio: 'inherit' });
  return total;
}

// --------------------------------------------------------------------------- helpers

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2);
let mouse = { x: VIEW.width / 2, y: VIEW.height / 2 };

async function moveTo(page, x, y, ms = 700) {
  const steps = Math.max(8, Math.round(ms / 16));
  const from = { ...mouse };
  for (let i = 1; i <= steps; i++) {
    const k = ease(i / steps);
    await page.mouse.move(from.x + (x - from.x) * k, from.y + (y - from.y) * k);
    await sleep(ms / steps);
  }
  mouse = { x, y };
}

async function pointAt(page, locator, ms, { scroll = true } = {}) {
  if (scroll) await locator.scrollIntoViewIfNeeded();
  const box = await locator.boundingBox();
  if (!box) throw new Error(`not visible: ${locator}`);
  await moveTo(page, box.x + box.width / 2, box.y + Math.min(box.height / 2, 18), ms);
}

async function click(page, locator, { ms = 700, settle = 500 } = {}) {
  await pointAt(page, locator, ms);
  await sleep(180);
  await page.mouse.down();
  await sleep(70);
  await page.mouse.up();
  await sleep(settle);
}

async function type(page, locator, text, delay = 75) {
  await click(page, locator, { settle: 200 });
  // Out of the way of the text about to appear under it.
  await moveTo(page, mouse.x + 150, mouse.y + 60, 400);
  await locator.pressSequentially(text, { delay });
}

// Wheel-scrolls whatever is under the pointer, a notch at a time, like a person would.
async function scroll(page, dy, ms = 1200) {
  const notches = Math.max(1, Math.round(ms / 40));
  for (let i = 0; i < notches; i++) {
    await page.mouse.wheel(0, dy / notches);
    await sleep(ms / notches);
  }
}

async function caption(page, text, { sub = '', top = false } = {}) {
  await page.evaluate(({ text, sub, top }) => {
    const el = document.getElementById('demo-caption');
    if (!el) return;
    const show = () => {
      el.innerHTML = '';
      el.append(text);
      if (sub) { const s = document.createElement('small'); s.textContent = sub; el.append(s); }
      el.classList.toggle('top', top);
      el.classList.add('on');
    };
    if (el.classList.contains('on')) { el.classList.remove('on'); setTimeout(show, 350); } else show();
  }, { text, sub, top });
}

const hideCaption = (page) => page.evaluate(() => document.getElementById('demo-caption')?.classList.remove('on'));

async function card(page, title, sub, ms) {
  await page.evaluate(({ title, sub }) => {
    const el = document.getElementById('demo-card');
    el.innerHTML = '<div class="mark">SBP</div><h1></h1><p></p>';
    el.querySelector('h1').textContent = title;
    el.querySelector('p').textContent = sub;
    el.classList.add('on');
  }, { title, sub });
  await sleep(ms);
}
const hideCard = (page) => page.evaluate(() => document.getElementById('demo-card').classList.remove('on'));

async function fastForward(page, factor, fn) {
  await page.evaluate((f) => {
    const el = document.getElementById('demo-ff');
    el.textContent = `▶▶ ${f}×`;
    el.classList.add('on');
  }, factor);
  const start = nowSec();
  try {
    await fn();
  } finally {
    await page.evaluate(() => document.getElementById('demo-ff').classList.remove('on'));
    fastSegments.push({ start, end: nowSec(), factor });
  }
}

// A conversation left by an earlier take would sit in the sidebar of this one. Only the
// demo user's own conversations titled with the demo question are touched.
async function clearEarlierTakes(ctx) {
  const res = await ctx.request.get('/api/chat/sessions');
  if (!res.ok()) return;
  const stem = DEMO.question.slice(0, 30);
  for (const s of await res.json()) {
    if (!String(s.id).startsWith('workspace:') && String(s.title || '').startsWith(stem)) {
      await ctx.request.delete(`/api/chat/sessions/${encodeURIComponent(s.id)}`);
    }
  }
}

// --------------------------------------------------------------------------- the tour

const browser = await chromium.launch({
  executablePath: process.env.CHROME_PATH || undefined,
  args: ['--hide-scrollbars', '--font-render-hinting=none'],
});
const ctx = await browser.newContext({ viewport: VIEW, deviceScaleFactor: SCALE, baseURL: BASE });

const login = await ctx.request.post('/api/auth/login', { data: { email: EMAIL, password: PASSWORD } });
if (!login.ok()) {
  console.error(`Sign-in to ${BASE} failed (${login.status()}).`);
  process.exit(1);
}
await clearEarlierTakes(ctx);
await ctx.addInitScript((theme) => localStorage.setItem('sbpeye-theme', theme), args.theme);
await ctx.addInitScript(OVERLAY);

const page = await ctx.newPage();
await page.goto('/circulars', { waitUntil: 'networkidle' });
await page.mouse.move(mouse.x, mouse.y);
// The workspace remembers its last search and open circular across sessions, so a
// previous take's state comes back here. Start each take from the plain list.
const clearSearch = page.getByRole('button', { name: 'Clear search' });
if (await clearSearch.isVisible()) {
  await clearSearch.click();
  await page.waitForLoadState('networkidle');
}
const closeBtn = page.getByRole('button', { name: 'Close circular' });
if (await closeBtn.isVisible()) await closeBtn.click();
await sleep(600);
await page.evaluate(() => document.getElementById('demo-card').classList.add('on'));
await sleep(800);

const stopScreencast = await startScreencast(page);
const scene = (name) => console.log(`${(nowSec() - t0).toFixed(1).padStart(5)}s  ${name}`);
const t0 = nowSec();

try {
  // 1 — title
  scene('title');
  await card(page, 'SBPEye', 'Every State Bank of Pakistan circular, law and regulation — searchable, connected, explained', 3600);
  await hideCard(page);
  await sleep(700);

  // 2 — search
  scene('search');
  await caption(page, 'Hybrid search across 3,600+ SBP circulars', { sub: 'Keyword and semantic retrieval, fused into one ranking' });
  await type(page, page.getByLabel('Search circulars'), DEMO.search, 110);
  await page.keyboard.press('Enter');
  await page.waitForLoadState('networkidle');
  await sleep(1400);
  await moveTo(page, 700, 420, 900);
  await scroll(page, 380, 1400);
  await sleep(500);

  // 3 — circular detail
  scene('circular');
  const result = page.locator('button.circular-result-item', { hasText: DEMO.circularRef }).first();
  await click(page, result, { ms: 900, settle: 300 });
  await caption(page, 'Each circular with its status, tags and relationships', { sub: 'Amended by, clarifies, added to — extracted from the text itself' });
  await sleep(1200);
  await page.waitForLoadState('networkidle');
  await pointAt(page, page.locator('.detail-rail'), 1000);
  await sleep(1200);
  await moveTo(page, 1000, 560, 900);
  await scroll(page, 260, 1100);
  await sleep(900);

  // 4 — amendment chain
  scene('chain');
  await click(page, page.getByRole('button', { name: 'View consolidated chain' }), { ms: 900, settle: 300 });
  await caption(page, 'Nine circulars, one consolidated view', { sub: 'What each requirement says today — and which circular changed it', top: true });
  await page.locator('.chain-chip').first().waitFor();
  await sleep(2000);
  await pointAt(page, page.locator('.provenance-chip').first(), 1000);
  await sleep(1600);
  await moveTo(page, 800, 620, 600);
  await scroll(page, 700, 2600);
  await sleep(1200);
  await page.keyboard.press('Escape');
  await sleep(600);

  // 5 — relationship graph
  scene('graph');
  await click(page, page.getByRole('button', { name: 'View relationship graph' }), { ms: 900, settle: 2200 });
  await caption(page, 'How circulars amend, clarify and supersede each other', { sub: 'Oldest to newest, one click to jump to any of them' });
  // The default view centres on this circular at a readable zoom; "show the whole chain"
  // fits all nine at a size nobody can read in a video. Walk the neighbours instead.
  for (const text of ['24 of', '07 of', 'BSD']) {
    const node = page.locator('.vue-flow__node').filter({ hasText: text }).first();
    if (await node.count() && await node.isVisible()) await pointAt(page, node, 1000, { scroll: false });
    await sleep(1500);
  }
  await sleep(1200);
  await page.keyboard.press('Escape');
  await hideCaption(page);
  await sleep(500);

  // 6 — laws & regulations
  scene('laws');
  await click(page, page.locator('a.sidebar-nav-item', { hasText: 'Laws' }), { settle: 900 });
  await caption(page, 'Laws and regulations, versioned by content', { sub: 'SBP replaces PDFs in place — SBPEye keeps every edition it has seen' });
  await type(page, page.getByPlaceholder(/Filter or search/), DEMO.lawFilter, 140);
  await sleep(900);
  await click(page, page.locator('button.sbp-row', { hasText: DEMO.lawTitle }).first(), { ms: 900, settle: 2200 });
  await caption(page, 'AI summaries, obligations and extracted values', { sub: 'Plus the circulars that amend, implement or clarify each one' });
  await pointAt(page, page.getByText('RELATED INSTRUMENTS', { exact: false }).first(), 1000);
  await sleep(1000);
  await scroll(page, 520, 2600);
  await sleep(800);
  await sleep(1600);

  // 7 — chat
  scene('chat');
  await click(page, page.locator('a.sidebar-nav-item', { hasText: 'Chat' }), { settle: 900 });
  await caption(page, 'Ask in plain English', { sub: 'Answers search circulars and laws, and cite every source', top: true });
  await type(page, page.locator('textarea'), DEMO.question, 38);
  await sleep(500);
  await page.keyboard.press('Enter');
  await fastForward(page, 4, async () => {
    await page.getByRole('button', { name: 'Regenerate response' }).waitFor({ timeout: 240_000 });
  });
  await sleep(700);
  await caption(page, 'Every claim linked to the circular it came from', { top: true });
  // The view follows the stream to the bottom; start the read from the top of the answer.
  await page.locator('.chat-messages').evaluate((el) => el.scrollTo({ top: 0, behavior: 'smooth' }));
  await sleep(1200);
  await moveTo(page, 900, 520, 800);
  await scroll(page, 1400, 8500);
  await sleep(800);
  // A citation already on screen: pointing at the first one would scroll back up to it.
  const onScreen = await page.locator('.chat-citation-pill').evaluateAll((pills) => pills.findIndex((p) => {
    const r = p.getBoundingClientRect();
    return r.top > 160 && r.bottom < innerHeight - 160;
  }));
  if (onScreen >= 0) await pointAt(page, page.locator('.chat-citation-pill').nth(onScreen), 900, { scroll: false });
  await sleep(2200);

  // 8 — end card
  scene('end');
  await hideCaption(page);
  await card(page, 'SBPEye', 'Search · Consolidate · Trace · Ask', 3200);
} finally {
  const endT = nowSec();
  await stopScreencast();
  await browser.close();
  if (frames.length) {
    const out = resolve(args.out);
    const secs = encode(out, endT);
    console.log(`\n${frames.length} frames → ${out} (${secs.toFixed(1)} s)`);
  }
  if (args['keep-frames']) console.log(`frames kept in ${framesDir}`);
  else rmSync(framesDir, { recursive: true, force: true });
}

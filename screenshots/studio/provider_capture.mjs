// dokploy-wizard — provider walkthrough capture (ADR 0043).
//
// The claim forms embed numbered walkthroughs; this runner adds the
// pictures. It differs from capture.mjs on purpose: the targets are
// PROVIDER pages (Contabo, OpenRouter, NVIDIA, OpenCode) behind a one-time
// MANUAL login at your own residential connection — no box, no playbook,
// no saved credentials. You drive the browser; every time a step's screen
// is on show you type a file name at this terminal, and the runner records
// the PNG plus character-precise redaction rectangles (the studio's
// Range.getClientRects discipline) so redact.mjs can blur your email,
// display name, avatar digits, and — via --secret — every key fragment
// the session shows. PII never ships: the committed PNG comes out of
// redact.mjs, never out of this script.
//
// Usage (from the operator machine, headful — a cloud IP re-meets the CF
// wall the doors died on; run `npm install` in this folder first, and set
// DW_CHROMIUM to a chromium binary if playwright-core's registry is empty,
// e.g. the project's own `~/.cache/ms-playwright/chromium-*/chrome-linux/
// chrome` installed by `playwright install chromium`):
//
//   node provider_capture.mjs --redact-env ../redact.env --provider contabo \
//        --start https://my.contabo.com/account/login \
//        --secret 'sk-or-v1-…visible-key…' [--secret …]
//
// The loop: each line you type at the prompt captures the CURRENT page as
// that name (bare file stem, e.g. `api-access-card`); empty line skips,
// `quit` ends. Names land verbatim as the final PNG stem, so choose them
// as you'll write them into walkthroughs.py (`image="api-access-card.png"`
// on the matching Step). Logins persist between runs in
// ~/.dokploy-wizard/capture-<slug> (outside the repo, outside the bundle).
//
// Then redact into the package in one step (area == slug is what the hub's
// /assets/<slug>/<name>.png lane serves):
//
//   node redact.mjs --in ../raw \
//        --out ../../src/dokploy_wizard/claim_gateway/walkthrough
//
// and set each Step.image, re-run `pytest tests/unit/test_claim_gateway.py`
// (the asset lane is PNG-only and traversal-guarded by test).

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import process from 'node:process';
import readline from 'node:readline';
import { chromium } from 'playwright-core';

const args = process.argv.slice(2);
const argValue = (name) => {
  const index = args.indexOf(name);
  return index >= 0 && index + 1 < args.length ? args[index + 1] : undefined;
};

function readEnvFile(file) {
  const values = {};
  for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith('#')) continue;
    const index = trimmed.indexOf('=');
    if (index > 0) values[trimmed.slice(0, index)] = trimmed.slice(index + 1);
  }
  return values;
}

const provider = argValue('--provider');
const start = argValue('--start');
if (!provider || !start) {
  console.error('need --provider <slug> and --start <url> (see header)');
  process.exit(2);
}
const outDir = argValue('--out') ?? path.join(import.meta.dirname, '..', 'raw');
const redactFile = argValue('--redact-env') ?? path.join(import.meta.dirname, '..', 'redact.env');

// The redaction set: whatever identity strings exist for THIS session. The
// redact.env patterns (the same keys capture.mjs blurs) plus every --secret
// the operator passed (a key visible on the page mid-capture is exactly as
// identifying as an email).
const patterns = [];
if (fs.existsSync(redactFile)) {
  const redactEnv = readEnvFile(redactFile);
  for (const [kind, key] of [
    ['email', 'REDACT_EMAIL'],
    ['login', 'REDACT_LOGIN'],
    ['org', 'REDACT_ORG'],
    ['ip', 'REDACT_BOX_IP'],
  ]) {
    const value = redactEnv[key];
    if (value) patterns.push({ kind, text: value });
  }
}
for (let i = 0; i < args.length; i += 1) {
  if (args[i] === '--secret' && args[i + 1]) patterns.push({ kind: 'secret', text: args[++i] });
}
if (patterns.length === 0) {
  console.log('[capture] no redaction patterns loaded — every shot will warn "nothing blurred"');
}
const escapeRe = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const keep = (readFileSyncMaybe(redactFile).REDACT_KEEP ?? '')
  .split(',')
  .map((entry) => entry.trim())
  .filter(Boolean);
function readFileSyncMaybe(file) {
  return fs.existsSync(file) ? readEnvFile(file) : {};
}
const combined = new RegExp(
  patterns
    .filter(({ text }) => !keep.includes(text))
    .map(({ text }) => escapeRe(text))
    .join('|') || '(?!x)x',
  'g',
);

// Character-precise rectangles (copied discipline from capture.mjs): every
// text-node occurrence via Range.getClientRects, plus conservative
// whole-field blurs for input/textarea VALUES the walker cannot reach.
async function collectRedactionRects(page) {
  return page.evaluate(
    ({ source, flags }) => {
      const regex = new RegExp(source, flags);
      const rects = [];
      const walk = (root) => {
        for (const node of root.childNodes ?? []) {
          if (node.nodeType === Node.TEXT_NODE) {
            const text = node.nodeValue ?? '';
            regex.lastIndex = 0;
            let match;
            while ((match = regex.exec(text)) !== null) {
              if (match[0].length === 0) continue;
              const range = document.createRange();
              range.setStart(node, match.index);
              range.setEnd(node, match.index + match[0].length);
              for (const rect of range.getClientRects()) {
                if (rect.width < 1 || rect.height < 1) continue;
                rects.push({
                  text: match[0],
                  x: rect.left + window.scrollX,
                  y: rect.top + window.scrollY,
                  w: rect.width,
                  h: rect.height,
                });
              }
            }
          } else if (node.nodeType === Node.ELEMENT_NODE) {
            const tag = node.tagName;
            if (tag !== 'SCRIPT' && tag !== 'STYLE') walk(node);
          }
        }
      };
      walk(document.body);
      for (const el of document.querySelectorAll('input, textarea')) {
        if (el.type === 'password') continue;
        const value = el.value ?? '';
        regex.lastIndex = 0;
        let hit = value;
        if (!regex.test(value)) {
          hit = el.placeholder ?? '';
          regex.lastIndex = 0;
          if (!regex.test(hit)) continue;
        }
        const box = el.getBoundingClientRect();
        if (box.width < 1 || box.height < 1) continue;
        rects.push({
          text: hit,
          x: box.left + window.scrollX,
          y: box.top + window.scrollY,
          w: box.width,
          h: box.height,
        });
      }
      const seen = new Set();
      return rects.filter((rect) => {
        const key = `${Math.round(rect.x)}:${Math.round(rect.y)}:${rect.text}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      });
    },
    { source: combined.source, flags: combined.flags },
  );
}

const profileDir = path.join(os.homedir(), '.dokploy-wizard', `capture-${provider}`);
fs.mkdirSync(profileDir, { recursive: true });
fs.mkdirSync(outDir, { recursive: true });

const context = await chromium.launchPersistentContext(profileDir, {
  headless: false,
  viewport: { width: 1440, height: 900 },
  deviceScaleFactor: 2, // redact.mjs multiplies rects by 2 — keep in lockstep
  executablePath: process.env.DW_CHROMIUM || undefined,
});
const page = context.pages()[0] ?? (await context.newPage());
await page.goto(start);
console.log(`[capture] ${provider}: log in however you like, show a step's screen,`);
console.log('[capture] then type its file stem at this prompt (empty line skips, quit ends).');

const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
const ask = (question) => new Promise((resolve) => rl.question(question, resolve));
let count = 0;
for (;;) {
  const name = (await ask(`[${provider}] shot name> `)).trim();
  if (name === 'quit' || name === 'exit') break;
  if (!name) continue;
  if (!/^[a-z0-9][a-z0-9._-]*$/.test(name)) {
    console.log('[capture] use a bare lowercase stem (letters, digits, dash, dot)');
    continue;
  }
  const rects = await collectRedactionRects(page);
  const png = path.join(outDir, `${provider}-${name}.png`);
  await page.screenshot({ path: png, fullPage: false });
  const meta = {
    shot: `${provider}-${name}`,
    // raw keeps the provider prefix (no collisions in the gitignored raw/
    // dir); outName strips it so the committed PNG is <name>.png under the
    // slug directory — exactly what the hub's assets/<slug>/<name>.png
    // lane serves.
    outName: name,
    area: provider,
    url: page.url(),
    caption: `${provider} — ${page.url()}`,
    rects,
  };
  fs.writeFileSync(path.join(outDir, `${provider}-${name}.meta.json`), JSON.stringify(meta, null, 2));
  count += 1;
  console.log(
    `[capture] ${png} (${rects.length} identity hit${rects.length === 1 ? '' : 's'})` +
      (rects.length === 0 ? ' — nothing blurred: check this one BY EYE before it ships' : ''),
  );
}
rl.close();
await context.close();
console.log(
  `[capture] ${count} shot(s). Redact with:  node redact.mjs --in ${outDir} ` +
    '--out ../../src/dokploy_wizard/claim_gateway/walkthrough' +
    '   (then set each Step.image in walkthroughs.py)',
);

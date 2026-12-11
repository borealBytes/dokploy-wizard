// Throwaway: dump the workspace detail page (anchors + text + png).
import { chromium } from 'playwright-core';
import { readFileSync } from 'node:fs';

const env = {};
for (const line of readFileSync(process.argv[2], 'utf8').split('\n')) {
  const t = line.trim();
  if (!t || t.startsWith('#') || !t.includes('=')) continue;
  const [k, ...r] = t.split('=');
  env[k] = r.join('=');
}
const browser = await chromium.launch({ args: ['--ignore-certificate-errors'] });
const page = await (await browser.newContext({ ignoreHTTPSErrors: true })).newPage();
await page.goto('https://coder.openmerge.me/login', { waitUntil: 'domcontentloaded' });
await page.locator('button:has-text("Casdoor"), a:has-text("Casdoor")').first().click();
await page.waitForURL((u) => u.hostname === 'auth.openmerge.me', { timeout: 20000 });
await page.waitForTimeout(1500);
await page.getByRole('textbox', { name: /username/i }).first().fill(env.DOKPLOY_ADMIN_EMAIL.split('@')[0]);
await page.getByRole('textbox', { name: /password/i }).first().fill(env.DOKPLOY_ADMIN_PASSWORD);
await page.locator('button:has-text("Sign In"), button:has-text("登录")').first().click();
const consent = page.locator('button:has-text("Allow"), button:has-text("Authorize")').first();
if (await consent.isVisible().catch(() => false)) await consent.click({ timeout: 5000 }).catch(() => {});
await page.waitForURL((u) => u.hostname === 'coder.openmerge.me', { timeout: 30000 });
await page.goto('https://coder.openmerge.me/workspaces', { waitUntil: 'domcontentloaded' });
await page.waitForTimeout(6000);
await page.click('table tbody tr td a');
await page.waitForTimeout(6000);
console.log('DETAIL URL:', page.url());
const anchors = await page.$$eval('a', (as) =>
  as.map((a) => ({ t: (a.textContent || '').trim().slice(0, 60), h: a.getAttribute('href') }))
);
console.log('APP-LIKE ANCHORS:', JSON.stringify(anchors.filter((a) => /hermes|opencode|code|desktop|open/i.test(a.t)), null, 1));
const btns = await page.$$eval('button', (bs) => bs.map((b) => (b.textContent || b.getAttribute('aria-label') || '').trim().slice(0, 40)));
console.log('BUTTONS:', JSON.stringify([...new Set(btns.filter(Boolean))]));
const pop = page.locator('button[aria-haspopup], button[aria-expanded]').first();
console.log('haspopup count:', await page.locator('button[aria-haspopup]').count(), 'expanded count:', await page.locator('button[aria-expanded]').count());
await pop.click().catch((e) => console.log('pop click fail', String(e).slice(0,80)));
await page.waitForTimeout(2000);
const anchors2 = await page.$$eval('a', (as) => as.map((a) => (a.textContent || '').trim().slice(0, 50)));
console.log('AFTER POPOPEN:', JSON.stringify([...new Set(anchors2)].filter((t) => /hermes|opencode|desktop|code|terminal/i.test(t))));
await page.screenshot({ path: process.argv[3], fullPage: false });
await browser.close();

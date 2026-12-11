// TOTALLY fresh verification for the front door on coder:
// 1) a brand-new browser context sees ONLY "Sign in with Casdoor" —
//    no email/password inputs;
// 2) signing in through the door lands the person on /workspaces.
// Usage: node door_verify.mjs <path-to-install.env> <out-prefix>
import { readFileSync } from 'node:fs';
import { chromium } from 'playwright-core';

const [envPath, prefix = '/tmp/opencode/door-verify'] = process.argv.slice(2);
const env = Object.fromEntries(
  readFileSync(envPath, 'utf8')
    .split('\n')
    .filter((l) => l.includes('=') && !l.trim().startsWith('#'))
    .map((l) => [l.slice(0, l.indexOf('=')).trim(), l.slice(l.indexOf('=') + 1).trim()]),
);
const root = env.ROOT_DOMAIN || 'openmerge.me';
const login = (env.DOKPLOY_ADMIN_EMAIL || '').split('@')[0];
const password = env.DOKPLOY_ADMIN_PASSWORD;
if (!login || !password) throw new Error('missing DOKPLOY_ADMIN_EMAIL/PASSWORD in env file');

const browser = await chromium.launch({ args: ['--ignore-certificate-errors'] });
const page = await (await browser.newContext({ viewport: { width: 1280, height: 800 } })).newPage();
const fail = (msg) => {
  console.log(`FAIL: ${msg}`);
  return browser.close().then(() => process.exit(1));
};

await page.goto(`https://coder.${root}/login`, { waitUntil: 'domcontentloaded' });
await page.waitForTimeout(3500); // SPA hydration
const emailInputs = await page.locator('input[name="email"], input[type="email"]').count();
const passwordInputs = await page.locator('input[name="password"], input[type="password"]').count();
const doorButton = page
  .locator('button:has-text("Casdoor"), a:has-text("Casdoor")')
  .first();
const hasDoor = await doorButton.isVisible().catch(() => false);
await page.screenshot({ path: `${prefix}-login.png` });
console.log(`login page: email inputs=${emailInputs} password inputs=${passwordInputs} casdoor option=${hasDoor}`);
if (emailInputs !== 0 || passwordInputs !== 0) await fail('the email/password form is still on the page');
if (!hasDoor) await fail('no Casdoor option rendered');

await doorButton.click();
await page.waitForURL((u) => u.hostname === `auth.${root}`, { timeout: 20000 });
// The authorize page already knows the org -> fill the PLAIN login name
// (correction 20: org-known pages auto-prefix, a qualified name bounces).
await page.getByRole('textbox', { name: /username/i }).first().fill(login);
await page.getByRole('textbox', { name: /password/i }).first().fill(password);
await page.locator('button:has-text("Sign In"), button:has-text("登录")').first().click();
const consent = page.locator('button:has-text("Allow"), button:has-text("Authorize")').first();
if (await consent.isVisible().catch(() => false)) await consent.click({ timeout: 5000 }).catch(() => {});
await page.waitForURL((u) => u.hostname === `coder.${root}`, { timeout: 30000 });
await page.waitForTimeout(2500);
if (page.url().includes('callback')) await fail(`parked on the callback: ${page.url()}`);
await page.screenshot({ path: `${prefix}-landing.png` });
console.log(`landed: ${page.url()}`);
if (!page.url().includes('/workspaces') && !page.url().includes('/templates')) {
  await fail(`door sign-in did not land on the workspace area: ${page.url()}`);
}
// Session is real: the users API answers for the fresh browser cookie.
const me = await page.evaluate(async () => (await fetch('/api/v2/users/me')).json());
console.log(`users/me: username=${me.username} login_type=${me.login_type}`);
if (me.login_type !== 'oidc') await fail('session reports a non-oidc login type');
console.log('PASS: one door only, sign-in lands, session is oidc-typed');
await browser.close();

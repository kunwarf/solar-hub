import { test, expect, type Page } from '@playwright/test';

/**
 * An open page gets live readings; a hidden one does not ask for them.
 * Uses the same stack and variables as inverter-settings.spec.ts.
 */
const env = process.env;
const API = env.SETTINGS_E2E_API ?? '';

test.skip(!API, 'SETTINGS_E2E_API is not set');
test.describe.configure({ timeout: 60_000 });

test.beforeEach(async ({ page, request }) => {
  const response = await request.post(`${API}/auth/login`, {
    data: { email: env.SETTINGS_E2E_OWNER, password: env.SETTINGS_E2E_PASSWORD },
  });
  const { user, tokens } = await response.json();
  await page.addInitScript(
    ([u, t]) => {
      localStorage.setItem('solar_hub_access_token', t.access_token);
      localStorage.setItem('solar_hub_refresh_token', t.refresh_token);
      localStorage.setItem('solar_hub_user', JSON.stringify(u));
    },
    [user, tokens] as const,
  );
});

function powerFlow(page: Page) {
  const seen = { urls: [] as string[], readings: new Set<string>() };
  page.on('response', async (r) => {
    if (!r.url().includes('/dashboard/power-flow') || r.request().method() !== 'GET') return;
    seen.urls.push(r.url());
    const body = await r.json().catch(() => null);
    if (body?.timestamp) seen.readings.add(body.timestamp);
  });
  return seen;
}

test('An open dashboard receives new readings every few seconds', async ({ page }, info) => {
  const seen = powerFlow(page);
  await page.goto('/');
  await page.getByText(/Skip for now/).click({ timeout: 15_000 }).catch(() => {});  // first login only
  // At one reading a minute this would take two minutes.
  await expect.poll(() => seen.readings.size, { timeout: 40_000 }).toBeGreaterThanOrEqual(3);
  expect(seen.urls.every((u) => !u.includes('background'))).toBeTruthy();
  await page.screenshot({ path: info.outputPath('dashboard.png') });
});

test('A hidden page does not ask for live readings', async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(document, 'hidden', { get: () => true }));
  const seen = powerFlow(page);
  await page.goto('/');
  await expect.poll(() => seen.urls.length, { timeout: 30_000 }).toBeGreaterThanOrEqual(2);
  expect(seen.urls.every((u) => u.includes('background=true'))).toBeTruthy();
});

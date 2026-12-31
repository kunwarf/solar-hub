import { test, expect, type APIRequestContext, type Page } from '@playwright/test';

/**
 * The bill of the nightly job is what the owner sees.
 * Uses the same stack and variables as inverter-settings.spec.ts, plus
 * SETTINGS_E2E_BILLING_SITE: a site that the job has billed.
 */
const env = process.env;
const API = env.SETTINGS_E2E_API ?? '';
const SITE = env.SETTINGS_E2E_BILLING_SITE ?? '';

test.skip(!API || !SITE, 'SETTINGS_E2E_API or SETTINGS_E2E_BILLING_SITE is not set');
test.describe.configure({ timeout: 60_000 });

async function login(page: Page, request: APIRequestContext) {
  const { user, tokens } = await (await request.post(`${API}/auth/login`, {
    data: { email: env.SETTINGS_E2E_OWNER, password: env.SETTINGS_E2E_PASSWORD },
  })).json();
  await page.addInitScript(([u, t]) => {
    localStorage.setItem('solar_hub_access_token', t.access_token);
    localStorage.setItem('solar_hub_refresh_token', t.refresh_token);
    localStorage.setItem('solar_hub_user', JSON.stringify(u));
  }, [user, tokens] as const);
  return { Authorization: `Bearer ${tokens.access_token}` };
}

for (const [name, viewport] of [['desktop', { width: 1280, height: 900 }], ['phone', { width: 390, height: 844 }]] as const) {
  test(`Billing page shows the saved bill (${name})`, async ({ page, request }, info) => {
    await page.setViewportSize(viewport);
    const headers = await login(page, request);
    const saved = await (await request.get(`${API}/billing/running?site_id=${SITE}`, { headers })).json();
    expect(saved.bill_final_rs_to_date).toBeGreaterThan(0);

    await page.goto('/billing');
    await page.getByText(/Skip for now/).click({ timeout: 5_000 }).catch(() => {});  // first login only
    const amount = saved.bill_final_rs_to_date.toFixed(2);
    await expect(page.getByText(`₨${amount}`, { exact: true })).toBeVisible({ timeout: 20_000 });
    await page.screenshot({ path: info.outputPath(`${name}.png`), fullPage: true });
  });
}

test('Tariff settings are saved, and a refused save is not called saved', async ({ page, request }, info) => {
  const headers = await login(page, request);
  const read = async () => (await (await request.get(`${API}/sites`, { headers })).json())
    .items.find((s: { id: string }) => s.id === SITE).configuration;
  const before = await read();
  await page.goto('/settings/tariff');
  await page.getByText(/Skip for now/).click({ timeout: 5_000 }).catch(() => {});
  const next = before.disco_provider === 'fesco' ? 'KELECTRIC' : 'FESCO';
  await page.getByRole('combobox').first().click();
  await page.getByRole('option', { name: next === 'FESCO' ? /FESCO/ : /K-?Electric/i }).click();
  await page.getByRole('button', { name: /^Save/ }).first().click();
  await expect(page.getByText('Tariff Settings Saved', { exact: true })).toBeVisible();
  const after = await read();
  expect(after.disco_provider).toBe(next.toLowerCase());
  expect(after.inverter_count).toBe(before.inverter_count);
  await page.reload();
  await expect(page.getByRole('combobox').first()).toContainText(next === 'FESCO' ? /FESCO/ : /K-?Electric/i);
  await page.screenshot({ path: info.outputPath('tariff.png') });

  await page.route(`**/sites/${SITE}`, (route) =>
    route.request().method() === 'PUT' ? route.fulfill({ status: 403, json: { detail: 'No' } }) : route.continue());
  await page.getByRole('button', { name: /^Save/ }).first().click();
  await expect(page.getByText('Save Failed', { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath('refused.png') });
});

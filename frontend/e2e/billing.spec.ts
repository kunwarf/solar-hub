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

async function login(page: Page, request: APIRequestContext, email = env.SETTINGS_E2E_OWNER) {
  const { user, tokens } = await (await request.post(`${API}/auth/login`, {
    data: { email, password: env.SETTINGS_E2E_PASSWORD },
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

test('The sanctioned load reaches the server and an edit is not undone', async ({ page, request }, info) => {
  const headers = await login(page, request);
  const read = async () => (await (await request.get(`${API}/sites`, { headers })).json())
    .items.find((s: { id: string }) => s.id === SITE).configuration;
  const before = await read();
  let lists = 0;
  page.on('request', (r) => { if (/\/sites(\?|$)/.test(r.url()) && r.method() === 'GET') lists++; });
  await page.goto('/settings/tariff');
  await page.getByText(/Skip for now/).click({ timeout: 5_000 }).catch(() => {});
  const load = page.getByLabel('Sanctioned Load (kW)');
  await expect(load).toHaveValue(String(before.sanctioned_load_kw));
  const save = page.getByRole('button', { name: 'Save Settings' });
  await load.fill('0');
  await expect(save).toBeDisabled();
  await load.fill('17.5');
  const minimum = page.getByLabel('Minimum billed demand (%)');
  await expect(minimum).toHaveValue('');
  await minimum.fill('101');
  await expect(save).toBeDisabled();
  await minimum.fill('40');
  const loaded = lists;
  await page.waitForTimeout(1500);                     // long enough for the old reload loop
  await expect(load).toHaveValue('17.5');
  expect(lists).toBe(loaded);
  await page.screenshot({ path: info.outputPath('load.png'), fullPage: true });
  await save.click();
  await expect(page.getByText('Tariff Settings Saved', { exact: true })).toBeVisible();
  expect(await read()).toEqual({ ...before, sanctioned_load_kw: 17.5, minimum_demand_pct: 40, tariff_category: 'residential',
    disco_provider: before.disco_provider ?? 'lesco' });
  await load.fill(String(before.sanctioned_load_kw));
  await minimum.fill('');
  await save.click();
  await expect.poll(async () => (await read()).sanctioned_load_kw).toBe(before.sanctioned_load_kw);
  expect((await read()).minimum_demand_pct).toBeNull();
});

test('A home without system details is asked for them once (phone)', async ({ page, request }, info) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await login(page, request);
  await page.route(/\/sites(\?|$)/, async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const s of body.items) s.configuration = null;
    await route.fulfill({ response, json: body });
  });
  let sent: { configuration: Record<string, unknown> } | undefined;
  await page.route(`**/sites/${SITE}`, async (route) => {
    sent = route.request().postDataJSON();
    await route.fulfill({ status: 500, json: {} });    // this home keeps its details
  });
  await page.goto('/settings/tariff');
  await page.getByText(/Skip for now/).click({ timeout: 5_000 }).catch(() => {});
  await expect(page.getByText('Your solar system')).toBeVisible();
  await expect(page.getByLabel('Sanctioned Load (kW)')).toHaveValue('');   // never guessed
  const save = page.getByRole('button', { name: 'Save Settings' });
  await expect(save).toBeDisabled();
  await page.getByLabel('Number of panels').fill('18');
  await page.getByLabel('Watts per panel').fill('555');
  await page.getByLabel('Inverter size (kW)').fill('8');
  await page.screenshot({ path: info.outputPath('first.png'), fullPage: true });
  await save.click();
  await expect.poll(() => sent?.configuration.system_capacity_kw).toBe(9.99);
  expect(sent!.configuration).not.toHaveProperty('sanctioned_load_kw');
});

test('Recalculate Billing gives the same bill as the nightly job', async ({ page, request }, info) => {
  const headers = await login(page, request);
  // The latest day of the nightly job; today is only added by a recalculation.
  const yesterday = new Date(Date.now() + 5 * 3600e3 - 24 * 3600e3).toISOString().slice(0, 10);   // in Pakistan
  const bill = async () => (await (await request.get(
    `${API}/billing/running?site_id=${SITE}&target_date=${yesterday}`, { headers })).json());
  const nightly = await bill();
  expect(nightly.date).toBe(yesterday);
  // Only a real check when the provider's rates differ from the site's own.
  const own = (await (await request.get(`${API}/billing/config/${SITE}`, { headers })).json()).prices;
  expect(nightly.bill_peak_energy_rs).not.toBeCloseTo(nightly.net_import_peak_kwh * own.price_peak_import, 0);
  await page.goto('/billing');
  await page.getByText(/Skip for now/).click({ timeout: 5_000 }).catch(() => {});
  const done = page.waitForResponse((r) => r.url().includes('/billing/recalculate') && r.request().method() === 'POST');
  await page.getByRole('button', { name: 'Recalculate Billing' }).click();
  expect((await (await done).json()).failed_dates).toEqual([]);
  const again = await bill();
  expect(again.generated_at).not.toBe(nightly.generated_at);
  for (const key of ['bill_final_rs_to_date', 'bill_off_energy_rs', 'bill_peak_energy_rs', 'fixed_prorated_rs', 'import_peak_kwh']) {
    expect(again[key], key).toBe(nightly[key]);
  }
  await page.screenshot({ path: info.outputPath('recalculated.png') });
});

test('A viewer sees the bill but cannot change it', async ({ page, request }, info) => {
  const headers = await login(page, request, 'viewer@example.com');
  expect((await request.get(`${API}/billing/config/${SITE}`, { headers })).status()).toBe(200);
  const period = `site_id=${SITE}&period_start=2026-12-30&period_end=2026-12-30`;
  expect((await request.post(`${API}/billing/recalculate?${period}`, { headers })).status()).toBe(403);
  await page.goto('/billing');
  await page.getByText(/Skip for now/).click({ timeout: 5_000 }).catch(() => {});
  await expect(page.getByRole('button', { name: 'Refresh Data' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Recalculate Billing' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Configure Billing' })).toHaveCount(0);
  await page.screenshot({ path: info.outputPath('viewer.png') });
});

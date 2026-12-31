import { test, expect, type Page, type APIRequestContext } from '@playwright/test';

/**
 * Inverter settings against simulated inverters (no real hardware).
 *
 * Needs the whole stack: System A, System B, the device server and one
 * simulator per family:
 *   python -m tools.modbus_device_simulator --family powdrive|senergy|voltronic
 * and these variables; without them the tests are skipped:
 *   SETTINGS_E2E_API      System A, e.g. http://127.0.0.1:28000/api/v1
 *   SETTINGS_E2E_POWDRIVE / _SENERGY / _VOLTRONIC   device ids
 *   SETTINGS_E2E_OWNER / _VIEWER / _PASSWORD        logins
 */
const env = process.env;
const API = env.SETTINGS_E2E_API ?? '';
const DEVICE = {
  powdrive: env.SETTINGS_E2E_POWDRIVE ?? '',
  senergy: env.SETTINGS_E2E_SENERGY ?? '',
  voltronic: env.SETTINGS_E2E_VOLTRONIC ?? '',
};

test.skip(!API, 'SETTINGS_E2E_API is not set');
test.describe.configure({ timeout: 90_000 });

async function login(page: Page, request: APIRequestContext, email = env.SETTINGS_E2E_OWNER!) {
  const response = await request.post(`${API}/auth/login`, {
    data: { email, password: env.SETTINGS_E2E_PASSWORD },
  });
  expect(response.ok()).toBeTruthy();
  const { user, tokens } = await response.json();
  await page.addInitScript(
    ([u, t]) => {
      localStorage.setItem('solar_hub_access_token', t.access_token);
      localStorage.setItem('solar_hub_refresh_token', t.refresh_token);
      localStorage.setItem('solar_hub_user', JSON.stringify(u));
    },
    [user, tokens] as const,
  );
  return { Authorization: `Bearer ${tokens.access_token}` };
}

/** Collects what the page asks of the inverter, and page errors. */
function record(page: Page) {
  const seen = { reads: [] as string[][], writes: [] as Record<string, unknown>[], errors: [] as string[] };
  page.on('pageerror', (e) => seen.errors.push(e.message));
  page.on('request', (r) => {
    if (r.method() !== 'POST') return;
    if (r.url().endsWith('/query-settings')) seen.reads.push(r.postDataJSON().setting_keys);
    if (r.url().endsWith('/update-settings')) seen.writes.push(r.postDataJSON().settings);
  });
  return seen;
}

async function open(page: Page, id: string) {
  await page.goto(`/devices/${id}/settings`);
  await expect(page.getByText(/^Read at /)).toBeVisible({ timeout: 45_000 });
  await expect(page.getByText('Reading from the inverter…')).toHaveCount(0);
}

async function openGroup(page: Page, title: string) {
  await page.getByRole('button', { name: /All settings/ }).click();
  await page.getByRole('button', { name: new RegExp(title) }).click();
  // A section must never claim a failed read before it has tried.
  await expect(page.getByText('Could not read these settings')).toHaveCount(0);
  await expect(page.getByText('Reading from the inverter…')).toHaveCount(0, { timeout: 45_000 });
}

const row = (page: Page, label: string) =>
  page.getByText(label, { exact: true }).locator('xpath=ancestor::div[contains(@class,"border-b")][1]');

/** Value the inverter itself reports, read again through the API. */
async function onDevice(request: APIRequestContext, headers: Record<string, string>, id: string, key: string) {
  const url = `${API}/devices/${id}/commands`;
  const { command_id } = await (
    await request.post(`${url}/query-settings`, { headers, data: { setting_keys: [key] } })
  ).json();
  let status: any;
  await expect(async () => {
    status = await (await request.get(`${url}/${command_id}/status`, { headers })).json();
    expect(status.status).toBe('completed');
  }).toPass({ timeout: 30_000 });
  return status.result.settings[key];
}

test('Powdrive: one read on open, only the changed value is sent and saved', async ({ page, request }, info) => {
  const seen = record(page);
  const headers = await login(page, request);
  await open(page, DEVICE.powdrive);
  expect(seen.reads).toHaveLength(1);
  await expect(page.getByText('Read-only for now.', { exact: false })).toBeVisible();
  await page.screenshot({ path: info.outputPath('home.png'), fullPage: true });

  await openGroup(page, 'Current limits');
  expect(seen.reads[1]).toEqual(['battery_max_charge_current_a', 'battery_max_discharge_current_a']);
  const input = row(page, 'Max charge current').getByRole('spinbutton');
  const next = (await input.inputValue()) === '42' ? 43 : 42;
  await input.fill(String(next));
  await page.getByRole('button', { name: 'Apply' }).click();
  await expect(page.getByText('Saved and checked on the inverter')).toBeVisible({ timeout: 45_000 });
  await page.screenshot({ path: info.outputPath('saved.png') });

  expect(seen.writes).toEqual([{ battery_max_charge_current_a: next }]);
  expect(await onDevice(request, headers, DEVICE.powdrive, 'battery_max_charge_current_a')).toBe(next);
  expect(seen.errors).toEqual([]);
});

test('Senergy: a value above the rated power is refused with the reason', async ({ page, request }, info) => {
  const seen = record(page);
  const headers = await login(page, request);
  await open(page, DEVICE.senergy);
  const before = await onDevice(request, headers, DEVICE.senergy, 'max_charge_power');

  await openGroup(page, 'Charging & discharging limits');
  await row(page, 'Max charge power').getByRole('spinbutton').fill('90000');
  await page.getByRole('button', { name: 'Apply' }).click();
  await expect(page.getByText('Not everything was saved')).toBeVisible({ timeout: 45_000 });
  await expect(page.getByText(/^Max charge power: not accepted \(Value 90000 exceeds this inverter's limit \d+\)$/)).toBeVisible();
  await page.screenshot({ path: info.outputPath('refused.png') });

  expect(await onDevice(request, headers, DEVICE.senergy, 'max_charge_power')).toBe(before);
  expect(seen.errors).toEqual([]);
});

test('Senergy: an option and a time show their real values and are saved', async ({ page, request }, info) => {
  const seen = record(page);
  const headers = await login(page, request);
  await open(page, DEVICE.senergy);
  await openGroup(page, 'TOU charge windows');
  const select = row(page, 'Window 1 — Repeat').getByRole('combobox');
  const before = await onDevice(request, headers, DEVICE.senergy, 'charge_frequency_1');
  await expect(select).toHaveValue(String(before));
  const next = before === 1 ? 0 : 1;
  await select.selectOption(String(next));

  const time = row(page, 'Window 1 — Start').locator('input[type="time"]');
  const [clock, hhmm] = (await time.inputValue()) === '06:45' ? ['17:05', 1705] : ['06:45', 645];
  await time.fill(clock);
  await page.getByRole('button', { name: 'Apply' }).click();
  await expect(page.getByText('Saved and checked on the inverter')).toBeVisible({ timeout: 45_000 });
  await page.screenshot({ path: info.outputPath('option.png') });
  expect(seen.writes).toEqual([{ charge_frequency_1: next, charge_start_time_1: hhmm }]);
  expect(await onDevice(request, headers, DEVICE.senergy, 'charge_start_time_1')).toBe(hhmm);
  expect(await onDevice(request, headers, DEVICE.senergy, 'charge_frequency_1')).toBe(next);
});

test('Voltronic: strategy is saved', async ({ page, request }, info) => {
  const seen = record(page);
  const headers = await login(page, request);
  await open(page, DEVICE.voltronic);
  const before = await onDevice(request, headers, DEVICE.voltronic, 'set_output_priority');
  const [next, label] = before === 'sbu' ? ['solar', 'Solar First'] : ['sbu', 'Solar → Battery → Utility'];
  await page.getByText(label, { exact: true }).click();
  await page.getByRole('button', { name: 'Apply' }).first().click();
  await expect(page.getByText('Saved and checked on the inverter')).toBeVisible({ timeout: 45_000 });
  await page.screenshot({ path: info.outputPath('voltronic.png'), fullPage: true });
  expect(seen.writes).toEqual([{ set_output_priority: next }]);
  expect(await onDevice(request, headers, DEVICE.voltronic, 'set_output_priority')).toBe(next);
  expect(seen.errors).toEqual([]);
});

test('A viewer sees the settings but cannot change them', async ({ page, request }, info) => {
  const seen = record(page);
  const headers = await login(page, request, env.SETTINGS_E2E_VIEWER!);
  await open(page, DEVICE.powdrive);
  await expect(page.getByText('Read-only.', { exact: true })).toBeVisible();
  await openGroup(page, 'Current limits');
  await expect(row(page, 'Max charge current').getByRole('spinbutton')).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Apply' })).toHaveCount(0);
  await page.screenshot({ path: info.outputPath('viewer.png') });

  const refused = await request.post(`${API}/devices/${DEVICE.powdrive}/commands/update-settings`, {
    headers,
    data: { settings: { battery_max_charge_current_a: 10 } },
  });
  expect(refused.status()).toBe(403);
  expect(seen.writes).toEqual([]);
});

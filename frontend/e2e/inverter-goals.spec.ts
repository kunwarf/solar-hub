import { test, expect, type Page, type APIRequestContext } from '@playwright/test';

/**
 * Goals against simulated inverters.  Same stack and variables as
 * inverter-settings.spec.ts, with GOAL_SEND_FAMILIES=powdrive,senergy on
 * System A.  Changes the same simulators, so run it on its own.
 */
const env = process.env;
const API = env.SETTINGS_E2E_API ?? '';
const POWDRIVE = env.SETTINGS_E2E_POWDRIVE ?? '';
const SENERGY = env.SETTINGS_E2E_SENERGY ?? '';
const VOLTRONIC = env.SETTINGS_E2E_VOLTRONIC ?? '';

test.skip(!API, 'SETTINGS_E2E_API is not set');
test.describe.configure({ timeout: 90_000 });

async function login(page: Page, request: APIRequestContext, email = env.SETTINGS_E2E_OWNER!) {
  const response = await request.post(`${API}/auth/login`, { data: { email, password: env.SETTINGS_E2E_PASSWORD } });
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

function record(page: Page) {
  const seen = { reads: 0, sent: [] as Record<string, any>[], errors: [] as string[] };
  page.on('pageerror', (e) => seen.errors.push(e.message));
  page.on('request', (r) => {
    if (r.method() !== 'POST') return;
    if (r.url().endsWith('/query-settings')) seen.reads += 1;
    if (/\/(goal\/approve|update-settings)$/.test(r.url())) seen.sent.push(r.postDataJSON());
  });
  return seen;
}

const panel = (page: Page) => page.getByRole('region', { name: 'Your goal' });

async function pick(page: Page, id: string, goal: RegExp) {
  await page.goto(`/devices/${id}/settings`);
  await expect(panel(page)).toBeVisible({ timeout: 45_000 });
  await panel(page).getByRole('button', { name: goal }).click();
}

const plan = (page: Page) => panel(page).getByText('Expected until 10:00 tomorrow');

/** Hand back every setting an earlier test or a restarted simulator changed. */
async function releaseAll(page: Page) {
  const buttons = panel(page).getByRole('button', { name: 'Return to automatic' });
  for (let left = await buttons.count(); left > 0; left -= 1) {
    await buttons.first().click();
    await expect(buttons).toHaveCount(left - 1, { timeout: 20_000 });
  }
}

test('Powdrive: a plan is shown first and sent only after approval', async ({ page, request }, info) => {
  const seen = record(page);
  const headers = await login(page, request);
  await pick(page, POWDRIVE, /Sell as much as allowed/);
  await expect(plan(page)).toBeVisible({ timeout: 45_000 });
  await releaseAll(page);
  expect(seen.sent).toEqual([]);
  await page.screenshot({ path: info.outputPath('plan.png'), fullPage: true });

  await panel(page).getByRole('button', { name: "Approve today's plan" }).click();
  const review = page.getByRole('alertdialog');
  await expect(review.getByText('Goal: Sell as much as allowed.', { exact: false })).toBeVisible();
  await page.screenshot({ path: info.outputPath('review.png'), animations: 'disabled' });
  await review.getByRole('button', { name: 'Send to inverter' }).click();
  await expect(page.getByText('The plan is on the inverter')).toBeVisible({ timeout: 60_000 });
  await expect(panel(page).getByText('Your goal now')).toBeVisible();
  await expect(panel(page).getByText('Suggestions only, day 1 of 14')).toBeVisible();
  await expect(panel(page).getByText('The inverter already holds this plan.', { exact: false })).toBeVisible({ timeout: 20_000 });
  await page.screenshot({ path: info.outputPath('approved.png'), fullPage: true });

  expect(seen.sent).toHaveLength(1);
  const { changes, previous, goal } = seen.sent[0];
  expect(goal).toBe('sell');
  expect(Object.keys(changes).length).toBeGreaterThan(0);
  for (const key of Object.keys(changes)) expect(changes[key], key).not.toEqual(previous[key]);

  const history = await (await request.get(`${API}/devices/${POWDRIVE}/setting-changes`, { headers })).json();
  expect(JSON.stringify(history)).toContain('Sell as much as allowed');
  expect(seen.errors).toEqual([]);
});

test('Senergy: what needs an untested register is shown and held back', async ({ page, request }, info) => {
  const seen = record(page);
  await login(page, request);
  await pick(page, SENERGY, /Make the battery last/);
  await expect(plan(page)).toBeVisible({ timeout: 45_000 });
  await releaseAll(page);
  await expect(panel(page).getByText('Not sent yet.', { exact: false }).first()).toBeVisible();
  await page.screenshot({ path: info.outputPath('plan.png'), fullPage: true });

  const approve = panel(page).getByRole('button', { name: "Approve today's plan" });
  if (await approve.isVisible()) {
    await approve.click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Send to inverter' }).click();
    await expect(page.getByText('The plan is on the inverter')).toBeVisible({ timeout: 60_000 });
    expect(Object.keys(seen.sent[0].changes)).not.toContain('grid_tied_stop_discharge_soc');
    expect(Object.keys(seen.sent[0].changes)).not.toContain('time_based_control_enable');
  }
  expect(seen.errors).toEqual([]);
});

test('Voltronic: a suggestion only, and no selling', async ({ page, request }, info) => {
  const seen = record(page);
  const headers = await login(page, request);
  await pick(page, VOLTRONIC, /Maximise self-sufficiency/);
  await expect(plan(page)).toBeVisible({ timeout: 45_000 });
  await expect(panel(page).getByText('This plan is a suggestion only.', { exact: false })).toBeVisible();
  await expect(panel(page).getByRole('button', { name: /Sell as much/ })).toHaveCount(0);
  await expect(panel(page).getByRole('button', { name: "Approve today's plan" })).toHaveCount(0);
  await page.screenshot({ path: info.outputPath('plan.png'), fullPage: true });

  const refused = await request.post(`${API}/devices/${VOLTRONIC}/goal/approve`, {
    headers, data: { goal: 'self', changes: { set_output_priority: 'sbu' } },
  });
  expect(refused.status()).toBe(409);

  // Choosing it starts the days of suggestions, and sends nothing
  const other = (await (await request.get(`${API}/devices/${VOLTRONIC}/goal`, { headers })).json()).goal === 'care'
    ? /Maximise self-sufficiency/ : /Make the battery last/;
  await panel(page).getByRole('button', { name: other }).click();
  await panel(page).getByRole('button', { name: 'Make this my goal' }).click();
  await expect(page.getByText('This is your goal now')).toBeVisible();
  await expect(panel(page).getByRole('button', { name: other })).toContainText('Your goal now');
  await expect(panel(page).getByRole('button', { name: 'Make this my goal' })).toHaveCount(0);
  await expect(panel(page).getByText(/Suggestions only, day \d+ of 14/)).toBeVisible();
  await page.screenshot({ path: info.outputPath('chosen.png'), fullPage: true });
  expect(seen.sent).toEqual([]);
  expect(seen.errors).toEqual([]);
});

test('Phone: a viewer sees the plan but cannot approve or release', async ({ page, request }, info) => {
  await page.setViewportSize({ width: 375, height: 812 });
  const headers = await login(page, request, env.SETTINGS_E2E_VIEWER!);
  await pick(page, SENERGY, /Maximise self-sufficiency/);
  await expect(plan(page)).toBeVisible({ timeout: 45_000 });
  await expect(panel(page).getByRole('button', { name: /Approve|Return to automatic/ })).toHaveCount(0);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await panel(page).screenshot({ path: info.outputPath('phone.png') });

  for (const [path, data] of [
    ['approve', { goal: 'self', changes: { hybrid_work_mode: 0 } }],
    ['release', { group: 'strategy' }],
  ] as const) {
    const r = await request.post(`${API}/devices/${SENERGY}/goal/${path}`, { headers, data });
    expect(r.status(), path).toBe(403);
  }
  const chosen = await request.put(`${API}/devices/${SENERGY}/goal`, { headers, data: { goal: 'self' } });
  expect(chosen.status()).toBe(403);
});

test('The highest demand is shown and can be corrected from the bill', async ({ page, request }, info) => {
  const seen = record(page);
  await login(page, request);
  await pick(page, VOLTRONIC, /Make the battery last/);
  await expect(plan(page)).toBeVisible({ timeout: 45_000 });
  await expect(panel(page).getByRole('heading', { name: 'Highest demand on this bill' })).toBeVisible();
  await expect(panel(page).getByText('Highest so far, measured by us')).toBeVisible();
  await expect(panel(page).getByRole('heading', { name: /^Usual home use on a \w+day$/ })).toBeVisible();

  await panel(page).getByRole('button', { name: 'Correct from my bill' }).click();
  const dialog = page.getByRole('alertdialog');
  const input = dialog.getByRole('spinbutton', { name: /Highest demand on the bill/ });
  await input.fill('500');
  await expect(dialog.getByRole('button', { name: 'Use this number' })).toBeDisabled();
  await input.fill('3.4');
  await page.screenshot({ path: info.outputPath('correct.png'), animations: 'disabled' });
  await dialog.getByRole('button', { name: 'Use this number' }).click();
  await expect(panel(page).getByText('Highest so far, from your bill')).toBeVisible({ timeout: 20_000 });
  await panel(page).screenshot({ path: info.outputPath('corrected.png') });

  await panel(page).getByRole('button', { name: 'Correct from my bill' }).click();
  await dialog.getByRole('button', { name: 'Use the measured value' }).click();
  await expect(panel(page).getByText('Highest so far, measured by us')).toBeVisible({ timeout: 20_000 });
  expect(seen.sent).toEqual([]);
  expect(seen.errors).toEqual([]);
});

test('A viewer cannot correct the highest demand', async ({ request }) => {
  const { tokens } = await (await request.post(`${API}/auth/login`, {
    data: { email: env.SETTINGS_E2E_VIEWER, password: env.SETTINGS_E2E_PASSWORD },
  })).json();
  const r = await request.put(`${API}/devices/${VOLTRONIC}/highest-demand`, {
    headers: { Authorization: `Bearer ${tokens.access_token}` }, data: { kw: 1 },
  });
  expect(r.status()).toBe(403);
});

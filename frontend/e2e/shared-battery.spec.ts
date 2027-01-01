import { test, expect, type Page, type APIRequestContext } from '@playwright/test';

/**
 * Three inverters on one battery: one goal, one plan, a part for each.
 * Same stack and variables as inverter-goals.spec.ts, and two more simulated
 * Senergy inverters at the same site: SETTINGS_E2E_SENERGY_MORE=id,id.
 * Waits for the job that runs every 2 minutes.
 */
const env = process.env;
const API = env.SETTINGS_E2E_API ?? '';
const FIRST = env.SETTINGS_E2E_SENERGY ?? '';
const MORE = (env.SETTINGS_E2E_SENERGY_MORE ?? '').split(',').filter(Boolean);

test.skip(!API || MORE.length !== 2, 'SETTINGS_E2E_SENERGY_MORE is not set');
test.describe.configure({ mode: 'serial', timeout: 120_000 });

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

const goal = (page: Page) => page.getByRole('region', { name: 'Your goal' });

async function fits(page: Page) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow, 'the page is wider than the screen').toBeLessThanOrEqual(0);
}

test('The owner says which inverters share a battery', async ({ page, request }, info) => {
  const headers = await login(page, request);
  const reset = await request.put(`${API}/devices/${FIRST}/shared-battery`, { headers, data: { inverters: [] } });
  expect(reset.ok()).toBeTruthy();
  await page.goto(`/devices/${FIRST}/settings`);
  await expect(goal(page).getByText('Is this battery also connected to another inverter?')).toBeVisible({ timeout: 30_000 });
  await goal(page).getByRole('button', { name: 'Set up a shared battery' }).click();

  const dialog = page.getByRole('alertdialog');
  await expect(dialog.getByRole('checkbox')).toHaveCount(2);
  await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
  await dialog.getByLabel(/Senergy 2/).check();
  await dialog.getByLabel(/Senergy 3/).check();
  await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();       // the size is needed
  await dialog.getByLabel(/Size of the whole battery/).fill('30');
  await page.screenshot({ path: info.outputPath('ask.png') });
  await dialog.getByRole('button', { name: 'Save' }).click();

  await expect(goal(page).getByText('3 inverters share one battery of 30 kWh.')).toBeVisible();
  await expect(goal(page).getByText('Senergy 1, Senergy 2, Senergy 3.')).toBeVisible();
  for (const id of MORE) {
    const state = await (await request.get(`${API}/devices/${id}/goal`, { headers })).json();
    expect(state.shared.inverters.map((i: { id: string }) => i.id)).toEqual([FIRST, ...MORE]);
    expect(state.goal).toBeNull();
  }
});

test('One plan is approved once and sent to all three', async ({ page, request }, info) => {
  const errors: string[] = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await login(page, request);
  await page.goto(`/devices/${MORE[0]}/settings`);                                  // from any of them
  await goal(page).getByRole('button', { name: /Make the battery last/ }).click({ timeout: 30_000 });
  await expect(goal(page).getByText(/3 inverters share this battery, so they get one plan/)).toBeVisible({ timeout: 90_000 });
  // After an earlier run they already hold this plan: it can be chosen, and the other goal is sent.
  const mine = goal(page).getByRole('button', { name: 'Make this my goal' });
  await expect(mine.or(goal(page).getByRole('button', { name: "Approve today's plan" }))).toBeVisible();
  if (await mine.isVisible()) {
    await mine.click();
    await expect(goal(page).getByText('Your goal now')).toBeVisible();
    await goal(page).getByRole('button', { name: /Maximise self-sufficiency/ }).click();
    await expect(goal(page).getByRole('button', { name: "Approve today's plan" })).toBeVisible({ timeout: 30_000 });
  }
  await expect(goal(page).getByText('What this changes on the inverters')).toBeVisible();
  await goal(page).getByText(/settings? on 3 inverters/).first().click();
  await page.screenshot({ path: info.outputPath('plan.png'), fullPage: true });

  await goal(page).getByRole('button', { name: "Approve today's plan" }).click();
  const dialog = page.getByRole('alertdialog');
  await expect(dialog.getByRole('heading', { name: /changes to 3 inverters\?/ })).toBeVisible();
  for (const n of [1, 2, 3]) await expect(dialog.getByRole('heading', { name: `Senergy ${n}` })).toBeAttached();
  await page.screenshot({ path: info.outputPath('review.png') });
  await dialog.getByRole('button', { name: 'Send to the inverters' }).click();
  await expect(page.getByText('The plan is on the inverters')).toBeVisible({ timeout: 90_000 });
  await expect(goal(page).getByText('Your goal now')).toBeVisible();
  expect(errors).toEqual([]);
});

test('Phone: one results page for the battery, and a viewer cannot change it', async ({ page, request }, info) => {
  await page.setViewportSize({ width: 360, height: 780 });
  await login(page, request, env.SETTINGS_E2E_VIEWER!);
  await page.goto(`/devices/${MORE[1]}/settings`);
  await expect(goal(page).getByText('3 inverters share one battery of 30 kWh.')).toBeVisible({ timeout: 30_000 });
  await expect(goal(page).getByRole('button', { name: /shared battery/ })).toHaveCount(0);
  await fits(page);
  await page.screenshot({ path: info.outputPath('phone-panel.png') });

  await expect(async () => {
    await page.goto(`/results?device=${MORE[1]}`);
    await expect(page.getByText('3 inverters share this battery', { exact: true })).toBeVisible({ timeout: 10_000 });
    await expect(page.getByRole('region', { name: "Today's plan" })).toBeVisible({ timeout: 5_000 });
  }).toPass({ timeout: 100_000 });
  await expect(page.getByRole('region', { name: 'The selected day' }).getByText(/share a battery|one battery|Made the plan|this battery changed/).first()).toBeVisible();
  await fits(page);
  await page.screenshot({ path: info.outputPath('phone-results.png'), fullPage: true });
});

test('Phone: the dialog fits the screen', async ({ page, request }, info) => {
  await page.setViewportSize({ width: 360, height: 780 });
  await login(page, request);
  await page.goto(`/devices/${FIRST}/settings`);
  await goal(page).getByRole('button', { name: 'Change shared battery' }).click({ timeout: 30_000 });
  const dialog = page.getByRole('alertdialog');
  await dialog.getByLabel(/Senergy 3/).uncheck();
  await expect(dialog.getByText(/The goal is chosen again after this/)).toBeVisible();
  const box = (await dialog.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(360);
  expect(box.y + box.height).toBeLessThanOrEqual(780);
  await page.screenshot({ path: info.outputPath('phone-ask.png') });
  await dialog.getByRole('button', { name: 'Cancel' }).click();
});

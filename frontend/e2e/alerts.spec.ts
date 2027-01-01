import { test, expect, type APIRequestContext, type Page } from '@playwright/test';

/**
 * Alert Center with the alerts the server opens by itself. Same stack and variables as
 * inverter-settings.spec.ts, plus SETTINGS_E2E_ALERTS=1 once these four alerts are open:
 * an inverter with a fault, 12 % battery and no grid, and another one that stopped answering.
 * docs/ALERTS.md says how to bring the simulators into that state.
 */
const env = process.env;
const API = env.SETTINGS_E2E_API ?? '';
test.skip(!API || !env.SETTINGS_E2E_ALERTS, 'SETTINGS_E2E_API or SETTINGS_E2E_ALERTS is not set');
test.describe.configure({ mode: 'serial' });

async function signIn(page: Page, request: APIRequestContext, email = env.SETTINGS_E2E_OWNER) {
  const { user, tokens } = await (await request.post(`${API}/auth/login`, {
    data: { email, password: env.SETTINGS_E2E_PASSWORD },
  })).json();
  await page.addInitScript(([u, t]) => {
    localStorage.setItem('solar_hub_access_token', t.access_token);
    localStorage.setItem('solar_hub_refresh_token', t.refresh_token);
    localStorage.setItem('solar_hub_user', JSON.stringify(u));
  }, [user, tokens] as const);
  await page.goto('/alerts');
  await page.getByText(/Skip for now/).click({ timeout: 5_000 }).catch(() => {});
  return { Authorization: `Bearer ${tokens.access_token}` };
}

test('The four alerts are shown and can be acknowledged', async ({ page, request }, info) => {
  const headers = await signIn(page, request);
  for (const title of [/ is offline$/, / reports a fault$/, /^Battery is low$/, /^Grid power is off$/]) {
    await expect(page.getByRole('heading', { name: title }).first()).toBeVisible();
  }
  await expect(page.getByText(/F18 AC over current/)).toBeVisible();
  const badge = page.locator('aside a[href="/alerts"] span').last();
  const before = Number(await badge.innerText());
  expect(before).toBeGreaterThanOrEqual(4);
  await page.screenshot({ path: info.outputPath('alerts.png'), fullPage: true });

  const card = page.locator('.glass-card', { has: page.getByRole('heading', { name: 'Battery is low' }) }).first();
  await card.getByRole('button', { name: 'Acknowledge' }).click();
  await expect(page.getByText('Alert acknowledged')).toBeVisible();
  await expect(card.getByRole('button', { name: 'Acknowledge' })).toHaveCount(0);
  const { items } = await (await request.get(`${API}/alerts?status=acknowledged`, { headers })).json();
  expect(items.map((a: { title: string }) => a.title)).toContain('Battery is low');
  await page.reload();
  await expect(badge).toHaveText(String(before - 1));

  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Grid power is off' }).first()).toBeVisible();
  expect((await page.getByRole('heading', { name: 'Alert Center' }).first().boundingBox())!.x).toBeLessThan(40);
  await page.screenshot({ path: info.outputPath('alerts-phone.png') });
});

test('The owner switches an alert off and changes the battery limit', async ({ page, request }, info) => {
  const headers = await signIn(page, request);
  const open = () => page.getByRole('tab', { name: 'Preferences' }).click();
  await open();
  const grid = page.getByRole('switch', { name: 'Grid power off' });
  const limit = page.getByRole('slider');
  await expect(page.getByRole('switch')).toHaveCount(4);
  await expect(grid).toBeChecked();
  await expect(page.getByText('20 %')).toBeVisible();
  await page.screenshot({ path: info.outputPath('preferences.png'), fullPage: true });

  await grid.click();
  await expect(page.getByText('Grid power off: off')).toBeVisible();
  await limit.focus();
  await limit.press('ArrowRight');
  await expect(page.getByText('Battery limit: 21 %')).toBeVisible();
  await page.reload();
  await open();
  await expect(grid).not.toBeChecked();
  await expect(page.getByText('21 %')).toBeVisible();

  await grid.click();
  await expect(page.getByText('Grid power off: on')).toBeVisible();
  await limit.focus();
  await limit.press('ArrowLeft');
  await expect(page.getByText('Battery limit: 20 %')).toBeVisible();

  const { items: orgs } = await (await request.get(`${API}/organizations`, { headers })).json();
  const { items: rules } = await (await request.get(
    `${API}/alerts/rules?organization_id=${orgs[0].id}`, { headers })).json();
  expect(rules.map((r: { is_active: boolean }) => r.is_active)).toEqual([true, true, true, true]);
  expect((await request.delete(`${API}/alerts/rules/${rules[0].id}`, { headers })).status()).toBe(409);
});

test('A viewer sees the alerts but cannot change them', async ({ page, request }) => {
  await signIn(page, request, env.SETTINGS_E2E_VIEWER);
  await page.getByRole('tab', { name: 'Preferences' }).click();
  // This person owns another home as well, where the switches do work
  const home = page.locator('.glass-card', { hasText: "Test's Organization" }).last();
  await expect(home.getByRole('switch')).toHaveCount(4);
  for (const one of await home.getByRole('switch').all()) await expect(one).toBeDisabled();
});

import { test, expect } from '@playwright/test';

/**
 * Alert Center with stored alerts. Same stack and variables as inverter-settings.spec.ts, plus
 * SETTINGS_E2E_ALERTS=1: the owner has the alerts "E2E Battery low" (warning) and "E2E Inverter offline"
 * (critical, without a measured value), both active. Nothing in the app creates alerts yet.
 */
const env = process.env;
const API = env.SETTINGS_E2E_API ?? '';
test.skip(!API || !env.SETTINGS_E2E_ALERTS, 'SETTINGS_E2E_API or SETTINGS_E2E_ALERTS is not set');

test('Stored alerts are shown and can be acknowledged', async ({ page, request }, info) => {
  const { user, tokens } = await (await request.post(`${API}/auth/login`, {
    data: { email: env.SETTINGS_E2E_OWNER, password: env.SETTINGS_E2E_PASSWORD },
  })).json();
  const headers = { Authorization: `Bearer ${tokens.access_token}` };
  await page.addInitScript(([u, t]) => {
    localStorage.setItem('solar_hub_access_token', t.access_token);
    localStorage.setItem('solar_hub_refresh_token', t.refresh_token);
    localStorage.setItem('solar_hub_user', JSON.stringify(u));
  }, [user, tokens] as const);

  const { items } = await (await request.get(`${API}/alerts?status=active`, { headers })).json();
  const alert = items.find((a: { title: string }) => a.title === 'E2E Battery low');
  const site = await request.get(`${API}/sites/${alert.site_id}`, { headers });
  expect(site.status()).toBe(200);
  expect((await site.json()).alert_count).toBeGreaterThanOrEqual(2);

  await page.goto('/alerts');
  await page.getByText(/Skip for now/).click({ timeout: 5_000 }).catch(() => {});
  await expect(page.getByRole('heading', { name: 'E2E Inverter offline' })).toBeVisible();
  await page.screenshot({ path: info.outputPath('alerts.png') });
  const card = page.locator('.glass-card', { has: page.getByRole('heading', { name: 'E2E Battery low' }) });
  await card.getByRole('button', { name: 'Acknowledge' }).click();
  await expect(page.getByText('Alert acknowledged')).toBeVisible();
  await expect(card.getByRole('button', { name: 'Acknowledge' })).toHaveCount(0);
  expect((await (await request.get(`${API}/alerts/${alert.id}`, { headers })).json()).status).toBe('acknowledged');
});

import { test, expect, type Page, type APIRequestContext } from '@playwright/test';

/**
 * Daily results, "just for today" and automatic planning, against simulated
 * inverters.  Same stack and variables as inverter-goals.spec.ts, and:
 * the Powdrive has a goal for more than 14 days and stored days with results
 * (SETTINGS_E2E_DAYS=1).  Waits for the job that runs every 2 minutes.
 */
const env = process.env;
const API = env.SETTINGS_E2E_API ?? '';
const POWDRIVE = env.SETTINGS_E2E_POWDRIVE ?? '';
const SENERGY = env.SETTINGS_E2E_SENERGY ?? '';
const VOLTRONIC = env.SETTINGS_E2E_VOLTRONIC ?? '';

test.skip(!API || !env.SETTINGS_E2E_DAYS, 'SETTINGS_E2E_DAYS is not set');
test.describe.configure({ timeout: 400_000 });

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

const region = (page: Page, name: string) => page.getByRole('region', { name });

async function fits(page: Page) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow, 'the page is wider than the screen').toBeLessThanOrEqual(0);
}

test('Results: every day, what was learned, and today', async ({ page, request }, info) => {
  const errors: string[] = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await login(page, request);
  await page.goto(`/results?device=${POWDRIVE}`);
  await expect(region(page, 'All days').getByRole('heading')).toContainText('% on its own energy', { timeout: 30_000 });
  const day = region(page, 'The selected day');
  await expect(day.getByText('Automatic: the system sent the plan')).toBeVisible();
  await expect(day.getByRole('row', { name: /Own energy \d+% \d+%/ })).toBeVisible();
  await expect(region(page, 'What was learned').getByRole('heading', { name: /A usual \w+day/ })).toBeVisible();
  await expect(region(page, 'How good the predictions are').getByText(/used now/).first()).toBeVisible();
  await expect(region(page, "Today's plan").getByText('Steps until 06:00')).toBeVisible();
  await page.screenshot({ path: info.outputPath('results.png'), fullPage: true });

  const buttons = region(page, 'All days').getByRole('button');
  await buttons.first().click();
  await expect(day.getByText('Suggestion only: the plan was not sent')).toBeVisible();
  await expect(day.getByText(/this same day would have reached about \d+%/)).toBeVisible();
  await buttons.last().click();
  await expect(day.getByRole('heading', { name: /this day is not over yet/ })).toBeVisible();
  await region(page, 'What was learned').getByRole('button', { name: 'Friday' }).click();
  await expect(region(page, 'What was learned').getByRole('heading', { name: /A usual Friday/ })).toBeVisible();
  expect(errors).toEqual([]);
});

for (const [name, id] of [['many days', POWDRIVE], ['one day', VOLTRONIC]] as const) {
  test(`Phone: results with ${name} fit a small screen`, async ({ page, request }, info) => {
    await page.setViewportSize({ width: 360, height: 740 });
    await login(page, request, env.SETTINGS_E2E_VIEWER!);
    await page.goto(`/results?device=${id}`);
    await expect(region(page, "Today's plan")).toBeVisible({ timeout: 30_000 });
    await expect(region(page, 'What was learned')).toBeVisible();
    await fits(page);
    for (const button of await page.locator('main section button').all()) {
      const box = await button.boundingBox();
      expect(box!.height, await button.innerText()).toBeGreaterThanOrEqual(44);
    }
    await page.screenshot({ path: info.outputPath('phone.png'), fullPage: true });
  });
}

test('A viewer cannot change today or automatic; an untested type cannot send', async ({ page, request }) => {
  const viewer = await login(page, request, env.SETTINGS_E2E_VIEWER!);
  const owner = await login(page, request);
  const put = async (headers: Record<string, string>, id: string, path: string, data: object) =>
    (await request.put(`${API}/devices/${id}/goal/${path}`, { headers, data })).status();
  expect(await put(viewer, POWDRIVE, 'today', { today: 'pause' })).toBe(403);
  expect(await put(viewer, POWDRIVE, 'automatic', { automatic: true })).toBe(403);
  expect(await put(owner, VOLTRONIC, 'today', { today: 'away' })).toBe(409);
  expect(await put(owner, VOLTRONIC, 'automatic', { automatic: true })).toBe(409);
  expect(await put(owner, SENERGY, 'automatic', { automatic: true })).toBe(409);      // not 14 days yet
  expect((await request.get(`${API}/devices/${POWDRIVE}/goal/days`, { headers: viewer })).status()).toBe(200);
});

test('Just for today, then automatic, pause and back', async ({ page, request }, info) => {
  const headers = await login(page, request);
  const panel = region(page, 'Your goal');
  const events = async () => {
    const [today] = await (await request.get(`${API}/devices/${POWDRIVE}/goal/days`, { headers })).json();
    return { how: today.how as string, texts: today.events.map((e: { text: string }) => e.text) as string[] };
  };
  const wait = { timeout: 170_000, intervals: [3_000] };
  await request.put(`${API}/devices/${POWDRIVE}/goal/automatic`, { headers, data: { automatic: false } });
  await request.put(`${API}/devices/${POWDRIVE}/goal/today`, { headers, data: { today: null } });

  // A person sees the plan for today first
  await page.goto(`/devices/${POWDRIVE}/settings`);
  await panel.getByRole('button', { name: 'We are away' }).click({ timeout: 45_000 });
  await expect(panel.getByText('Expected until 10:00 tomorrow')).toBeVisible({ timeout: 45_000 });
  const back = panel.getByRole('button', { name: 'Return to automatic' });
  for (let left = await back.count(); left > 0; left -= 1) {
    await back.first().click();
    await expect(back).toHaveCount(left - 1, { timeout: 20_000 });
  }
  await panel.getByRole('button', { name: 'Charge to 100% now' }).click();
  await panel.getByRole('button', { name: 'Use this for today' }).click({ timeout: 45_000 });
  await expect(page.getByRole('alertdialog').getByText('It ends by itself at 06:00.', { exact: false })).toBeVisible();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Send to inverter' }).click();
  await expect(page.getByText('The plan is on the inverter')).toBeVisible({ timeout: 60_000 });
  await expect(panel.getByRole('status')).toContainText('Charge to 100% now counts until 06:00.');
  await page.screenshot({ path: info.outputPath('today.png'), fullPage: true });
  await panel.getByRole('button', { name: 'Back to my goal now' }).click();
  await expect(panel.getByRole('status')).toHaveCount(0);
  await expect.poll(async () => (await events()).texts.join('\n'), wait).toContain('The inverter has the settings it had before.');

  // Automatic only after the person says so
  await page.reload();
  await panel.getByRole('button', { name: 'Let it run automatically' }).click({ timeout: 45_000 });
  await page.screenshot({ path: info.outputPath('ask.png'), animations: 'disabled' });
  await page.getByRole('button', { name: 'Yes, run automatically' }).click();
  await expect(panel.getByText('Automatic is on.')).toBeVisible();
  await expect.poll(async () => (await events()).how, wait).toBe('automatic');
  await expect.poll(async () => (await events()).texts.at(-1), wait).toMatch(/Sent to the inverter and checked|already holds this plan/);

  await panel.getByRole('button', { name: 'Pause automation' }).click();
  await expect(panel.getByRole('status')).toContainText('The inverter keeps the settings it already has.');
  await page.setViewportSize({ width: 360, height: 740 });
  await page.reload();
  await expect(panel.getByRole('status')).toBeVisible({ timeout: 45_000 });
  await fits(page);
  await panel.screenshot({ path: info.outputPath('phone.png') });
  await panel.getByRole('button', { name: 'Go back to suggestions' }).click();
  await expect(panel.getByRole('heading', { name: 'Automatic planning' })).toBeVisible();
  const { texts } = await events();
  expect(texts.join('\n')).toContain('Automatic planning was switched off by');
});

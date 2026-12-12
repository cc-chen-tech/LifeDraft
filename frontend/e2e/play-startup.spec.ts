import { test, expect } from '@playwright/test';

test('play has a visible fallback and native reload even without JavaScript', async ({ browser, baseURL }) => {
  const page = await browser.newPage({ baseURL, javaScriptEnabled: false });
  try {
    await page.goto('/play?gameId=42');
    const shell = page.getByTestId('play-hydration-shell');
    await expect(shell.getByText('正在打开这一页')).toBeVisible();
    const reload = shell.getByRole('link', { name: '加载太慢？重新打开' });
    await expect(reload).toBeVisible({ timeout: 12_000 });
    const request = page.waitForRequest((req) => req.isNavigationRequest());
    await reload.click();
    expect((await request).url()).toBe(new URL('/play?gameId=42', baseURL).href);
  } finally {
    await page.close();
  }
});

test('a stalled restore can be retried without a second save read or story generation', async ({ page }) => {
  let attempts = 0;
  const unexpected: string[] = [];
  await page.route('**/api/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/games/active') {
      attempts++;
      if (attempts === 1) return; // Leave the first request pending until the client cancels it.
      await route.fulfill({ json: {
        game_id: 42, constraint_level: 'expert',
        player_state: { player_name: '林舟', week: 1, current_round: 1, age: 22 },
        progress: { week: 1, current_round: 1, rounds_per_week: 3 },
        round_info: { week: 1, current_round: 1 },
        current_event: {
          event_description: '书页间夹着一片银杏叶。',
          options: [{ text: '翻开扉页' }, { text: '收好书签' }],
        },
      } });
      return;
    }
    if (/^\/api\/games\/42(\/(event|choice))?$/.test(path)) unexpected.push(path);
    await route.fulfill({ status: 404, json: {} });
  });
  await page.goto('/play', { waitUntil: 'domcontentloaded' });
  await expect(page.getByText('正在恢复当前进度')).toBeVisible();
  const retry = page.getByRole('button', { name: '重新连接' });
  await expect(retry).toBeVisible({ timeout: 20_000 });
  await retry.click();
  await expect(page.getByText('翻开扉页').first()).toBeVisible();
  expect(attempts).toBe(2);
  expect(unexpected).toEqual([]);
});

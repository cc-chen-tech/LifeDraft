import { test, expect } from '@playwright/test';

test('a sudden departure and return still checks the real session on the active page', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));

  for (let turn = 0; turn < 4; turn++) {
    await page.goto('/');
    await page.evaluate(() => sessionStorage.setItem('story2-auth-session', '1'));
    await page.goto('/saves');
  }

  await expect.poll(() => page.evaluate(() => sessionStorage.getItem('story2-auth-session'))).toBeNull();
  const session = page.waitForResponse(response => new URL(response.url()).pathname === '/api/auth/me');
  await page.goto('/');
  const result = await session;
  expect(result.status()).toBe(401);
  expect(errors).toEqual([]);
});

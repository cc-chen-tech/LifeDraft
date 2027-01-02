import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { basename, resolve } from 'node:path';
import { expect, test } from '@playwright/test';

// Only test.sh's throwaway SQLite instance ever issues codes. The website
// intentionally has no endpoint for confirming receipts or granting credit.
function issue(publicId: string, paid = false) {
  const file = process.env.E2E_MEMBERSHIP_DB;
  if (!file || basename(file) !== 'story2-e2e.sqlite') throw new Error('Missing isolated E2E database');
  const output = execFileSync(process.env.PYTHON || 'python3', ['-m', 'src.services.membership_operator'], {
    input: [publicId, ...(paid ? ['2', '9.90', randomUUID()] : ['1']), 'YES', ''].join('\n'),
    cwd: resolve(__dirname, '../..'),
    env: { ...process.env, DATABASE_URL: 'sqlite:///' + file },
    encoding: 'utf8',
    timeout: 30000,
  });
  const code = /\b[A-F0-9]{4}(?:-[A-F0-9]{4}){7}\b/.exec(output)?.[0];
  if (!code) throw new Error('No redemption code from the operator');
  return code;
}

test('a reader can join by invitation, activate a verified payment and reopen the same balance', async ({ page }) => {
  test.setTimeout(90000);
  await page.setViewportSize({ width: 360, height: 740 });
  const owner = await page.request.post('/api/auth/register', { data: { display_name: '新读者' } });
  expect(owner.ok()).toBe(true);
  const { user } = await owner.json();
  await page.goto('/');
  const open = page.getByRole('button', { name: '会员中心' });
  await expect(page.getByRole('button', { name: '登出' })).toBeVisible({ timeout: 20000 });
  await open.click({ timeout: 6000 });
  const panel = page.getByRole('dialog', { name: '会员中心' });
  await expect(panel.getByText(user.public_id)).toBeVisible();
  await expect(panel.getByText('¥9.9', { exact: true })).toBeVisible();
  await expect(panel.getByText('¥29.9', { exact: true })).toBeVisible();
  const field = panel.getByLabel('兑换码', { exact: true });
  const submit = panel.getByRole('button', { name: '兑换', exact: true });
  await field.fill('WRONG');
  await submit.click();
  await expect(panel.getByRole('alert')).toContainText('核对');
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  if (!process.env.E2E_MEMBERSHIP_DB) return;
  await field.fill(issue(user.public_id));
  await submit.click();
  await expect(panel.getByText('还可续写 3 章')).toBeVisible();
  await expect(field).toHaveValue('');
  const paidCode = issue(user.public_id, true);
  await page.reload();
  await expect(page.getByRole('button', { name: '登出' })).toBeVisible();
  await open.click();
  await expect(panel).toContainText('首购包 10 章待兑换');
  await expect(panel).toContainText('无需重复付款');
  await expect(panel).not.toContainText('确认名额和收款方式');
  await field.fill(paidCode);
  await submit.click();
  await expect(panel.getByText('还可续写 13 章')).toBeVisible();
  await expect(panel.getByText(/^首购包余 10 章，.*到期/)).toBeVisible();
  await expect(panel).not.toContainText('确认名额和收款方式');
  await expect(field).toHaveValue('');
  await field.fill(paidCode);
  await submit.click();
  await expect(panel.getByText(/这个码已经兑换过/)).toBeVisible();
  await expect(panel.getByText('还可续写 13 章')).toBeVisible();
  await page.reload();
  await expect(page.getByRole('button', { name: '登出' })).toBeVisible();
  await open.click();
  await expect(panel.getByText('还可续写 13 章')).toBeVisible();
  await expect(panel).not.toContainText(paidCode);
  await panel.getByRole('button', { name: '关闭会员中心' }).click();
  await expect(open).toBeVisible();
  const voice = await page.request.get('/api/voice-reading/settings');
  expect((await voice.json()).sleep_mode_available).toBe(true);
});

test('last free chapter stays readable and a blocked choice offers redemption without advancing', async ({ page }) => {
  test.skip(!process.env.E2E_MEMBERSHIP_DB, 'Requires the disposable database from test.sh');
  test.setTimeout(90000);
  const response = await page.request.post('/api/auth/register', { data: { display_name: '读者' } });
  const { user } = await response.json();
  const join = await page.request.post('/api/membership/redeem', { data: { code: issue(user.public_id) } });
  expect(join.ok()).toBe(true);
  let gameId = 0;
  for (let i = 0; i < 3; i++) {
    const game = await page.request.post('/api/games', {
      data: { player_name: '林舟', life_vision: '经营书店', language: 'zh',
        character_settings: {
          era: { name: '现代', period: '现代', year: 2026 },
          age: { age: 22, stage: '青年' },
          personality: { traits: ['勇敢'] }, background: { occupation: '店主' },
        } },
    });
    expect(game.status()).toBe(201);
    gameId = (await game.json()).game_id;
    const event = await page.request.post(`/api/games/${gameId}/event-sync`);
    expect(event.status()).toBe(200);
  }
  const balance = await page.request.get('/api/membership');
  expect((await balance.json()).remaining).toBe(0);
  const gameURL = `/api/games/${gameId}`;
  const id = async () => (await (await page.request.get(gameURL)).json()).current_event.event_id;
  const original = await id();
  await page.goto(`/play?gameId=${gameId}`);
  const show = page.getByRole('button', { name: '查看选项' });
  const option = page.getByRole('button', { name: /选择 1：/ });
  await expect(show.or(option).first()).toBeVisible({ timeout: 30000 });
  if (!await option.isVisible()) await show.click();
  await option.click();
  const panel = page.getByRole('dialog', { name: '会员中心' });
  await expect(panel.getByText('本期章节已用完')).toBeVisible();
  expect(await id()).toBe(original);
  await panel.getByLabel('兑换码', { exact: true }).fill(issue(user.public_id, true));
  await panel.getByRole('button', { name: '兑换', exact: true }).click();
  await expect(panel.getByText('还可续写 10 章')).toBeVisible();
  await panel.getByRole('button', { name: '关闭会员中心' }).click();
  await expect(show.or(option).first()).toBeVisible();
  expect(await id()).toBe(original);
  if ((await (await page.request.get(gameURL)).json()).timeline?.version === 2) {
    if (!await option.isVisible()) await show.click();
    await option.click();
    await expect.poll(async () => (await (await page.request.get('/api/membership')).json()).remaining,
      { timeout: 25000 }).toBe(9);
    expect(await id()).not.toBe(original);
  }
});

test('invitation link resumes after login and never reveals the login key in the membership sheet', async ({ page }) => {
  const user = await (await page.request.post('/api/auth/register', {
    data: { display_name: '受邀读者' },
  })).json();
  await page.context().clearCookies();
  await page.goto('/?membership=1');
  const login = page.getByRole('form', { name: '登录账户' });
  await expect(login).toBeVisible({ timeout: 15000 });
  await login.locator('input').first().fill(user.user.private_id);
  await login.getByRole('button', { name: '登录', exact: true }).click();
  const panel = page.getByRole('dialog', { name: '会员中心' });
  await expect(panel.getByText(user.user.public_id)).toBeVisible();
  await expect(panel).not.toContainText(user.user.private_id);
});

test('a new invited reader sees the login key privately before joining the pilot', async ({ page }) => {
  await page.goto('/?membership=1');
  await page.getByRole('button', { name: '没有账户？注册' }).click();
  const register = page.getByRole('form', { name: '创建账户' });
  await register.locator('input').fill('会员新读者');
  await register.getByRole('button', { name: '创建账户' }).click();
  const panel = page.getByRole('dialog', { name: '会员中心' });
  const saved = page.getByRole('button', { name: '我已保存密钥，开始体验' });
  await expect(saved).toBeVisible();
  await expect(panel).toHaveCount(0);
  await saved.click();
  await expect(panel.getByRole('button', { name: '复制公开 ID' })).toBeVisible();
  await expect(panel).toContainText('首次兑换即加入试运营');
  await expect(panel).not.toContainText('私有密钥');
});

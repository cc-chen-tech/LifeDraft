import path from 'node:path';
import { expect, test } from '@playwright/test';
import { openPlayTools } from './helpers/play-tools';

test('会员上传未完稿后直接进入原阅读器，前文可读且普通存档可恢复', async ({page}) => {
  const privateId = process.env.E2E_IMPORT_LOGIN;
  expect(privateId, 'Run via ./test.sh e2e-core with its isolated account').toBeTruthy();
  const login = await page.request.post('/api/auth/login', {data: { private_id: privateId }});
  expect(login.ok()).toBeTruthy();
  const inputErrors: string[] = [];
  page.on('console', msg => {
    if (msg.type() === 'error' && msg.text().includes('controlled input')) inputErrors.push(msg.text());
  });
  await page.goto('/');
  await expect(page.getByRole('heading', {name: '开始新故事'})).toBeVisible();
  await expect(page.getByRole('link', {name:'新游戏'}).or(page.getByRole('button', {name:'新游戏'}))).toBeVisible();
  await expect(page.getByText('欢迎回来，原稿读者')).toBeVisible();
  const entry = page.getByRole('button', {name: '导入故事 会员功能'});
  await entry.click();
  await page.getByRole('button', {name:'上传 PDF'}).click();
  await page.getByLabel('选择 PDF 文件').setInputFiles(path.join(__dirname, 'fixtures', 'huishuidu.pdf'));
  await expect(page.getByText('huishuidu.pdf', {exact:true})).toBeVisible();
  expect(inputErrors).toHaveLength(0);
  const submitted = page.waitForResponse(r => r.url().endsWith('/api/story-imports') && r.request().method() === 'POST');
  await page.getByRole('button', {name:'开始续写'}).click();
  const receipt = await submitted;
  expect(receipt.status()).toBe(202);
  const jobId = await receipt.request().headerValue('x-import-id');
  expect(jobId).toMatch(/^[a-f0-9]{32}$/);
  await expect(page).toHaveURL(/\/play$/, {timeout: 30000});
  // Production uses the daily reader. A checkout without .env starts in
  // weekly mode, which displays ordinary current chapters in an article.
  const dailyReader = page.getByRole('region', {name:'故事正文'});
  const weeklyReader = page.getByRole('article');
  const currentReader = dailyReader.or(weeklyReader);
  await expect(currentReader.getByText(/明早八点要是有人来收钥匙，先看他/).first()).toBeVisible();
  await expect(currentReader.getByText(/会员功能|导入故事/)).toHaveCount(0);
  const tools = await openPlayTools(page);
  await tools.getByRole('button', {name:'打开历史回顾'}).click();
  const history = page.getByRole('dialog', {name:'历史回顾'});
  await expect(history.getByRole('button', {name:/第二章 缺角/})).toBeVisible();
  await history.getByRole('button', {name:/第一章 最后一班/}).click();
  await expect(page.getByRole('region', {name:'故事正文'}).getByText(/父亲失踪的第七年/).first()).toBeVisible();
  await page.getByRole('button', {name:'下一章', exact:true}).click();
  await expect(page.getByRole('region', {name:'故事正文'}).getByText(/河上传来两下短促的铃声/).first()).toBeVisible();
  await page.getByRole('button', {name:'返回当前', exact:true}).click();
  const job = await (await page.request.get('/api/story-imports/' + jobId)).json();
  const game = await (await page.request.get('/api/games/' + job.game_id)).json();
  expect(game.current_event.options.filter((o:{likely_choice:boolean}) => o.likely_choice)).toHaveLength(1);
  expect(game.player_state.day_history).toHaveLength(0);
  expect(game.player_state.character_settings.relationships.key_people[0].name).toBe('周叔');
  const daily = game.player_state.timeline?.version === 2;
  await page.reload();
  await expect((daily ? dailyReader : weeklyReader).getByText(/明早八点要是有人来收钥匙，先看他/).first()).toBeVisible({timeout:15000});
  const choice = page.getByRole('button', {name:/先检查箱底的票根/});
  if (!await choice.isVisible()) await page.getByRole('button', {name:'查看选项'}).click();
  await choice.click();
  if (!daily) {
    await expect.poll(async () => {
      const saved = await (await page.request.get('/api/games/' + job.game_id)).json();
      return saved.player_state.round_history[0];
    }, {timeout: 30000}).toMatchObject({
      week: 0, round: 0, choice: '先检查箱底的票根',
      event_description: game.current_event.event_description,
      story_continuation: expect.stringContaining('我把票根按日期排开'),
    });
    return;
  }
  await expect(page.getByRole('region', {name:'故事正文'}).getByText(/我把票根按日期排开/).first()).toBeVisible({timeout:30000});
  const after = await (await page.request.get('/api/games/' + job.game_id)).json();
  expect(after.player_state.timeline.day_index).toBe(1);
  expect(after.player_state.day_history[0].choice).toBe('先检查箱底的票根');
  expect(after.player_state.day_history[0].event_description).toBe(game.current_event.event_description);
});

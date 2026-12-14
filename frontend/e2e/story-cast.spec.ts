import { expect, test } from '@playwright/test';

test('a reader can recast a speaker and reopen the saved cast', async ({ page }) => {
  const timeline = {
    version: 2, start_date: '2026-01-05', current_date: '2026-01-05',
    day_index: 0, day_number: 1, completed_days: 0, week_number: 1, weekday: 1, total_days: 672,
  };
  const state = {
    game_id: 880018,
    player_state: { player_name: '林远', age: 26, timeline_version: 2, timeline, day_history: [] },
    progress: { timeline },
    round_info: { timeline, current_round: 0, game_over: false },
    current_event: {
      event_id: 'day:0', revision: 1, story_date: '2026-01-05',
      event_description: '陈建国问道：“你真的想清楚了吗？”',
      options: [{ text: '点头' }, { text: '沉默' }],
    },
    constraint_level: 'expert',
  };
  await page.route('**/api/games/{880018,active}', route => route.fulfill({ json: state }));
  await page.route('**/api/auth/me', route => route.fulfill({ json: { user_id: 1 } }));
  await page.route('**/api/client-log', route => route.fulfill({ json: {} }));
  await page.route('**/api/story-video/**', route => route.fulfill({ status: 404, json: {} }));
  await page.route('**/api/images/**', route => route.fulfill({ status: 404, json: {} }));
  const actor = {
    id: 'chen', name: '陈建国', age: 46, voice_id: 'executive', manual: false,
    sample: '“你真的想清楚了吗？”', suggestions: ['executive', 'gentle'],
  };
  const cast = { enabled: false, revision: 0, actors: [actor] };
  const revisions: number[] = [];
  await page.route('**/api/voice-reading/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith('/audio/test.wav')) {
      const header = Buffer.from('52494646243e000057415645666d74201000000001000100401f0000803e00000200100064617461003e0000', 'hex');
      return route.fulfill({ contentType: 'audio/wav', body: Buffer.concat([header, Buffer.alloc(16000)]) });
    }
    if (path.endsWith('/settings')) {
      return route.fulfill({ json: {
        selected_voice_color: 'female-shaonv', selected_speed: 1, auto_read_enabled: false,
        voice_catalog: [['female-shaonv', '少女音色'], ['executive', '沉稳高管'], ['gentle', '温润男声']]
          .map(([voice_id, label]) => ({ voice_id, label, language: '普通话', group: '标准音色' })),
      } });
    }
    if (path.endsWith('/cast/880018')) {
      if (request.method() === 'PATCH') {
        const data = request.postDataJSON();
        expect(data.revision).toBe(cast.revision);
        cast.revision++;
        if (data.actor_id) {
          expect(data.actor_id).toBe('chen');
          actor.voice_id = data.voice_id || 'executive';
          actor.manual = Boolean(data.voice_id);
        } else cast.enabled = data.enabled;
      }
      return route.fulfill({ json: cast });
    }
    if (path.endsWith('/read')) {
      expect(request.postDataJSON().context).toMatchObject({ week: 1, round_number: 0, stage: 'event', day_index: 0 });
      revisions.push(request.postDataJSON().cast_revision ?? 0);
      return route.fulfill({ json: {
        job_id: revisions.length, status: 'ready', playback_mode: 'audio', provider: 'minimax',
        segments: [{ paragraph_index: 0, status: 'ready', audio_url: '/api/voice-reading/audio/test.wav', duration_ms: 1000 }],
      } });
    }
    return route.fulfill({ status: 404, json: {} });
  });
  await page.goto('/play?gameId=880018');
  await expect.poll(() => revisions).toEqual([0]);
  await page.getByRole('button', { name: '朗读设置' }).click();
  await page.getByRole('button', { name: '多人配音' }).click();
  await expect.poll(() => revisions).toEqual([0, 1]);
  await page.locator('summary').filter({ hasText: '陈建国' }).click({ timeout: 5000 });
  const dialog = page.getByRole('dialog', { name: '朗读设置' });
  await expect(dialog.getByText(actor.sample)).toBeVisible();
  await dialog.getByLabel('陈建国的音色').selectOption('gentle');
  expect(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
  await dialog.getByRole('button', { name: '使用此声音' }).click();
  await expect.poll(() => revisions).toEqual([0, 1, 2]);
  await page.reload();
  await expect.poll(() => revisions).toEqual([0, 1, 2, 2]);
  await page.getByRole('button', { name: '朗读设置' }).click();
  await expect(dialog.getByText('温润男声 · 手动')).toBeVisible();
  await dialog.getByRole('button', { name: '单人朗读' }).click();
  await expect.poll(() => revisions).toEqual([0, 1, 2, 2, 0]);
});

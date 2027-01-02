import { expect, test, type Page, type Route } from '@playwright/test';

function createPlayableWav(): Buffer {
  const sampleRate = 8_000;
  const sampleCount = sampleRate;
  const dataLength = sampleCount * 2;
  const wav = Buffer.alloc(44 + dataLength);

  wav.write('RIFF', 0);
  wav.writeUInt32LE(36 + dataLength, 4);
  wav.write('WAVEfmt ', 8);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(sampleRate, 24);
  wav.writeUInt32LE(sampleRate * 2, 28);
  wav.writeUInt16LE(2, 32);
  wav.writeUInt16LE(16, 34);
  wav.write('data', 36);
  wav.writeUInt32LE(dataLength, 40);
  for (let sample = 0; sample < sampleCount; sample++) {
    wav.writeInt16LE(Math.round(1200 * Math.sin(2 * Math.PI * 220 * sample / sampleRate)), 44 + sample * 2);
  }
  return wav;
}

async function stubHighQualityNarration(page: Page): Promise<void> {
  await page.route('**/api/voice-reading/cast/*', route => route.fulfill({
    json: { enabled: false, revision: 0, actors: [] },
  }));
  await page.route('**/api/voice-reading/settings', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        auto_read_enabled: false,
        selected_voice_color: 'warm_female',
        selected_speed: 1,
        tts_provider: 'minimax',
        tts_provider_available: true,
        backend_audio_enabled: true,
        playback_mode: 'audio',
      }),
    }),
  );
  await page.route('**/api/voice-reading/progress**', (route) =>
    route.fulfill({ status: 404, contentType: 'application/json', body: '{}' }),
  );
  await page.route('**/api/voice-reading/read', async (route) => {
    const request = route.request().postDataJSON();
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        job_id: 901,
        status: 'ready',
        playback_mode: 'audio',
        provider: 'minimax',
        model: 'speech-2.8-turbo',
        message: '',
        segments: [{
          paragraph_index: 0,
          status: 'ready',
          audio_url: '/api/voice-reading/audio/e2e.mp3',
          duration_ms: Math.max(1_000, String(request.context.text).length * 100),
          media_type: 'audio/mpeg',
        }],
      }),
    });
  });
}

async function installDailyChoiceFixture(page: Page, promoted = false, sleep = false) {
  const gameId = 880001;
  const summaryRequests: unknown[] = [];
  let polls = 0;
  await page.route(`**/api/games/${gameId}/summary`, async route => {
    expect(route.request().headers()['x-story-source-branch']).toBe('original');
    summaryRequests.push(route.request().postDataJSON());
    await route.fulfill({ status: 202, json: {
      job_id: 'life', status: 'summarizing', completed_parts: 1, total_parts: 3,
    } });
  });
  await page.route(`**/api/games/${gameId}/summary/life`, async route => {
    polls += 1;
    if (polls === 2) {
      currentEvent = {
        ...currentEvent,
        event_id: 'daily-reloaded',
        event_description: '林舟收到另一封信，转身走向车站。',
        options: [{ text: '前往车站', effects: {} }, { text: '回家', effects: {} }],
      };
      return route.fulfill({ status: 409, json: { detail: 'stale_life_summary' } });
    }
    await route.fulfill({ json: { summary_text: '信封与仓库的故事。', start_week: 1, end_week: 96 } });
  });
  await page.route(`**/api/story-video/${gameId}`, (route) =>
    route.fulfill({ json: { member: false, enabled: false } }),
  );
  const playableAudio = createPlayableWav();
  let dayIndex = 0;
  let currentEvent: Record<string, unknown> | null = {
    event_id: 'daily-0',
    revision: 1,
    story_date: '2026-08-13',
    event_description: '林舟把追索失落往事的愿望，压进无名信带来的迟疑里。\n\n雨后的书铺里，他发现了一封没有署名的信，窗外的雨声渐渐停了。',
    options: [
      { text: '拆开信封', effects: { knowledge: 2 } },
      { text: '先询问掌柜', likely_choice: true, effects: { mood: 1 } },
    ],
  };
  let choiceCalls = 0;
  let narrationCalls = 0;
  const narratedTexts: string[] = [];
  let musicCalls = 0;
  page.on('request', (request) => {
    if (new URL(request.url()).pathname.startsWith('/api/music/')) {
      musicCalls += 1;
    }
  });
  await page.route('**/api/voice-reading/audio/day-*.wav', async route => {
    const range = /^bytes=(\d+)-(\d*)$/.exec(await route.request().headerValue('range') ?? '');
    const start = Number(range?.[1] ?? 0);
    const end = Math.min(Number(range?.[2] || playableAudio.length - 1), playableAudio.length - 1);
    const body = playableAudio.subarray(start, end + 1);
    await route.fulfill({
      status: range ? 206 : 200,
      contentType: 'audio/wav',
      headers: {
        'accept-ranges': 'bytes', 'content-length': String(body.length),
        ...(range ? { 'content-range': `bytes ${start}-${end}/${playableAudio.length}` } : {}),
      },
      body,
    });
  });

  const timeline = () => ({
    version: 2,
    start_date: '2026-08-13',
    current_date: `2026-08-${13 + dayIndex}`,
    day_index: dayIndex,
    day_number: dayIndex + 1,
    completed_days: dayIndex,
    week_number: 1,
    weekday: 4 + dayIndex,
    total_days: 672,
  });
  const gameState = () => ({
    game_id: gameId,
    player_state: {
      player_name: '林舟',
      age: 22,
      energy: 80,
      mood: 70,
      knowledge: 52,
      wealth: 10000,
      timeline_version: 2,
      timeline: timeline(),
      current_event_data: currentEvent,
      day_history: dayIndex
        ? [{ day_index: 0, story_date: '2026-08-13', event_description: '第一天的故事' }]
        : [],
      character_settings: { era: { year: 2026 }, age: { age: 22 } },
    },
    progress: { timeline: timeline() },
    round_info: { timeline: timeline(), current_round: dayIndex, game_over: false },
    current_event: currentEvent,
    constraint_level: 'expert',
  });

  await page.route('**/api/auth/me', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ user_id: 1, public_id: 'DAILY-E2E', display_name: 'Daily E2E' }),
    }),
  );
  await page.route('**/api/games/active', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(gameState()) }),
  );
  await page.route(`**/api/games/${gameId}/choice`, async (route) => {
    choiceCalls += 1;
    expect(route.request().postDataJSON()).toEqual({
      option_index: sleep && dayIndex === 0 ? 1 : 0,
      event_id: `daily-${dayIndex}`,
      revision: 1,
      ...(sleep ? { sleep_mode: true } : {}),
    });
    if (sleep) {
      expect(route.request().headers()['x-story-source-branch']).toBe('original');
      expect(route.request().headers()['x-story-source-sha256']).toMatch(/^[a-f0-9]{64}$/);
    }
    dayIndex += 1;
    currentEvent = promoted ? nextEvent() : null;
    await route.fulfill({
      status: 200,
      headers: { 'Content-Type': 'text/event-stream' },
      body:
        `event: complete\ndata: ${JSON.stringify({
          effects_applied: { knowledge: 2 },
          story_continuation: '',
          transition_text: '信封尚未拆尽沉默，时间已携着余韵走向明日。',
          need_weekly_summary: false,
          next_timeline: timeline(),
          game_over: false,
        })}\n\ndata: [DONE]\n\n`,
    });
  });
  const nextEvent = () => dayIndex === 2 ? {
      event_id: 'daily-2',
      revision: 1,
      story_date: '2026-08-15',
      event_description: '第三天，他在仓库里认出了旧印章。\n\n掌柜请他留下喝茶。',
      options: [
        { text: '坐下喝茶', likely_choice: true, effects: { energy: 1 } },
        { text: '先去街上看看', effects: { knowledge: 1 } },
      ],
    } : {
      event_id: 'daily-1',
      revision: 1,
      story_date: '2026-08-14',
      event_description: '第二天，林舟循着信上的线索来到河边仓库。\n\n晨雾里的仓门半掩着。',
      options: [
        { text: '进入仓库', ...(sleep ? { likely_choice: true } : {}), effects: { energy: -2 } },
        { text: '绕到后门观察', effects: { knowledge: 1 } },
      ],
    };
  await page.route(`**/api/games/${gameId}/event`, async (route) => {
    currentEvent = nextEvent();
    await route.fulfill({
      status: 200,
      headers: { 'Content-Type': 'text/event-stream' },
      body: `event: complete\ndata: ${JSON.stringify(currentEvent)}\n\ndata: [DONE]\n\n`,
    });
  });
  await page.route(`**/api/games/${gameId}`, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(gameState()) });
      return;
    }
    await route.continue();
  });
  await page.route(`**/api/images/scenes/${gameId}`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ scenes: [] }) }),
  );
  await page.route(`**/api/images/scene/${gameId}/**`, (route) =>
    route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'fixture' }) }),
  );
  await page.route('**/api/voice-reading/cast/*', route => route.fulfill({
    json: { enabled: false, revision: 0, actors: [] },
  }));
  await page.route('**/api/voice-reading/settings', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        auto_read_enabled: !sleep,
        sleep_mode_available: sleep,
        selected_voice_color: 'warm_female',
        selected_speed: 1,
        tts_provider: 'minimax',
        tts_model: 'speech-2.8-turbo',
        tts_provider_available: true,
        backend_audio_enabled: true,
        playback_mode: 'audio',
      }),
    }),
  );
  await page.route('**/api/voice-reading/progress**', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ json: { paragraph_index: 0, position_ms: 0, completed: false } });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: route.request().postData() || '{}',
    });
  });
  const recording = async (route: Route) => {
    narrationCalls += 1;
    const request = route.request().postDataJSON();
    narratedTexts.push(String(request.context.text));
    const paragraphs = String(request.context.text).split(/\n\s*\n/);
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        job_id: narrationCalls,
        progress: null,
        status: 'ready',
        playback_mode: 'audio',
        provider: 'minimax',
        model: 'speech-2.8-turbo',
        message: '',
        segments: paragraphs.map((_: string, paragraphIndex: number) => ({
          paragraph_index: paragraphIndex,
          status: 'ready',
          audio_url: `/api/voice-reading/audio/day-${dayIndex}-${paragraphIndex}.wav`,
          start_ms: 0, end_ms: 1_000, duration_ms: 1_000,
          media_type: 'audio/wav',
        })),
      }),
    });
  };
  await page.route('**/api/voice-reading/read', recording);
  await page.route('**/api/voice-reading/current-cache', recording);
  return {
    gameId, gameState, summaryRequests, narratedTexts,
    get dayIndex() { return dayIndex; },
    get choiceCalls() { return choiceCalls; },
    get narrationCalls() { return narrationCalls; },
    expectNoMusic() {
      expect(musicCalls).toBe(0);
    },
    get polls() { return polls; },
  };
}

test('sleep mode returns to the original options after membership expires without resubmitting', async ({ page }) => {
  const fixture = await installDailyChoiceFixture(page, true, true);
  const requests: string[] = [];
  await page.route(`**/api/games/${fixture.gameId}/choice`, async route => {
    expect(route.request().postDataJSON()).toMatchObject({ sleep_mode: true, option_index: 1 });
    requests.push('choice');
    await route.fulfill({ status: 403, json: { detail: { code: 'SLEEP_MODE_UNAVAILABLE' } } });
  });
  await page.route(`**/api/games/${fixture.gameId}/choice-snapshot`, async route => {
    expect(route.request().method()).toBe('GET');
    requests.push('snapshot');
    await route.fulfill({ json: fixture.gameState() });
  });
  await page.goto(`/play?gameId=${fixture.gameId}`);
  await page.getByRole('button', { name: '朗读设置' }).click();
  const toggle = page.getByRole('checkbox', { name: '睡眠模式' });
  await expect(toggle).toBeEnabled();
  await page.locator('label').filter({ has: toggle }).click();
  await expect(page.getByText('睡眠模式已关闭', { exact: true })).toBeVisible({ timeout: 10_000 });
  await page.getByRole('button', { name: '返回选项' }).click();
  await expect(page.getByRole('button', { name: /拆开信封/ }).first()).toBeVisible();
  expect(requests).toEqual(['choice', 'snapshot']);
  expect(fixture.dayIndex).toBe(0);
  await page.getByRole('button', { name: '朗读设置' }).click();
  await expect(toggle).not.toBeChecked();
});

test('sleep mode plays all three days, selecting only the first two recommendations', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 610 });
  const fixture = await installDailyChoiceFixture(page, true, true);
  const heard: string[] = [];
  await page.exposeFunction('heardScene', (source: string) => { heard.push(source); });
  await page.addInitScript(() => {
    const played = new Set<string>();
    document.addEventListener('timeupdate', event => {
      const audio = event.target;
      if (!(audio instanceof HTMLAudioElement) || audio.paused || audio.seeking || audio.muted ||
          audio.currentTime < 0.1 || !audio.currentSrc.includes('day-') || played.has(audio.currentSrc)) return;
      played.add(audio.currentSrc);
      void (window as Window & { heardScene?: (source: string) => void }).heardScene?.(
        new URL(audio.currentSrc).pathname.split('/').pop()!,
      );
    }, true);
  });
  await page.goto(`/play?gameId=${fixture.gameId}`);
  const settings = page.getByRole('dialog', { name: '朗读设置' });
  const toggle = settings.getByRole('checkbox', { name: '睡眠模式' });
  const length = settings.getByRole('combobox', { name: '连听天数' });
  await page.getByRole('button', { name: '朗读设置' }).click();
  await expect(toggle).toBeEnabled();
  await expect(toggle).not.toBeChecked();
  await expect(settings.getByRole('checkbox', { name: '下一章自动播放' })).not.toBeChecked();
  await settings.locator('label').filter({ has: page.getByRole('checkbox', { name: '睡眠模式' }) }).click();
  await expect(length).toHaveValue('10');
  await expect(length).toBeInViewport({ ratio: 1, timeout: 1_500 });
  await length.selectOption('3');
  await expect(length).toHaveValue('3');

  // No further input until the last day's normal choice sheet returns.
  const choices = page.getByRole('dialog', { name: '你的选择' });
  await expect(choices.getByRole('button', { name: /坐下喝茶/ })).toBeVisible({ timeout: 20_000 });
  expect(heard).toEqual(['0-0', '0-1', '1-0', '1-1', '2-0', '2-1'].map(id => `day-${id}.wav`));
  expect(fixture.choiceCalls).toBe(2);
  expect(fixture.dayIndex).toBe(2);
  await choices.getByRole('button', { name: '关闭选项' }).click();
  await page.getByRole('button', { name: '朗读设置' }).click();
  await expect(toggle).not.toBeChecked();
  await expect(length).toHaveCount(0);
  await expect(settings.getByRole('checkbox', { name: '下一章自动播放' })).not.toBeChecked();
  fixture.expectNoMusic();
});

for (const scenario of ['played', 'skipped', 'requires a source', 'skipped, requires a source'] as const) {
  test(`a choice starts the next day's audio without another tap (${scenario})`, async ({ page }) => {
    const listenFirst = !scenario.startsWith('skipped');
    const promoted = scenario === 'skipped, requires a source';
    const fixture = await installDailyChoiceFixture(page, promoted);
    const { gameId, expectNoMusic } = fixture;
    // Only simulate per-element permission. Decode, play, timeupdate and end
    // each WAV with the native player, through the real transition screen.
    await page.addInitScript((requiresSource: boolean) => {
      const allowed = new WeakSet<HTMLMediaElement>();
      const play = HTMLMediaElement.prototype.play;
      let inClick = false;
      document.addEventListener('click', event => {
        inClick = event.isTrusted;
        // Also reset after clicks whose propagation stops inside the dialog.
        setTimeout(() => { inClick = false; }, 0);
      }, true);
      // Next.js can delegate React handlers to document itself.
      window.addEventListener('click', () => { inClick = false; });
      HTMLMediaElement.prototype.play = function () {
        if (inClick && (!requiresSource || this.hasAttribute('src'))) allowed.add(this);
        if (this.src.includes('day-1-') && (document.querySelector('[data-testid="daily-transition-layer"]') ||
            !document.querySelector('[aria-label="故事正文"]'))) {
          document.documentElement.dataset.earlyPlay = 'true';
        }
        return allowed.has(this) ? play.call(this) : Promise.reject(new DOMException('Tap required', 'NotAllowedError'));
      };
      const heard = new Set<string>();
      document.addEventListener('timeupdate', event => {
        const audio = event.target;
        if (audio instanceof HTMLAudioElement && !audio.paused && !audio.seeking && audio.currentTime > 0.1) {
          heard.add(new URL(audio.currentSrc).pathname);
          document.documentElement.dataset.played = Array.from(heard).join(',');
        }
      }, true);
    }, scenario.includes('requires a source'));
    await page.goto(`/play?gameId=${gameId}`);
    await expect(page.getByText('语音已就绪，点播放继续朗读')).toBeVisible();
    const sheet = page.getByRole('dialog', { name: '你的选择' });
    if (listenFirst) {
      await page.getByRole('button', { name: '播放朗读', exact: true }).click();
      await expect(sheet).toBeVisible({ timeout: 10_000 });
    }
    // Hold the final event until we observe the committed recording in the
    // transition. Its bytes may load but it must not play or advance yet.
    if (promoted) {
      await page.route(`**/api/games/${gameId}/event`, async route => {
        await page.locator('audio[src$="day-1-0.wav"]').waitFor({ state: 'attached' });
        await route.fallback();
      });
    }
    await (listenFirst ? sheet : page).getByRole('button', { name: /拆开信封/ }).click();
    await expect(page.getByTestId('daily-transition-layer')).toBeVisible();
    await expect(sheet.getByRole('button', { name: /进入仓库/ })).toBeVisible({ timeout: 15_000 });
    expect(fixture.narrationCalls).toBe(2);
    await expect(page.locator('html')).not.toHaveAttribute('data-early-play', 'true');
    const files = listenFirst ? ['0-0', '0-1', '1-0', '1-1'] : ['1-0', '1-1'];
    await expect(page.locator('html')).toHaveAttribute('data-played',
      files.map(id => `/api/voice-reading/audio/day-${id}.wav`).join(','));
    expectNoMusic();
  });
}

test('daily choice settles once and automatically opens the next calendar day', async ({ page }) => {
  const fixture = await installDailyChoiceFixture(page);
  const { gameId, summaryRequests, narratedTexts } = fixture;
  await page.addInitScript(() => {
    const playback = { play: 0, pause: 0 };
    Object.defineProperty(window, '__storyAudioEvents', { value: playback });
    HTMLMediaElement.prototype.play = function play() {
      playback.play += 1;
      return Promise.resolve();
    };
    HTMLMediaElement.prototype.pause = function pause() {
      playback.pause += 1;
    };
  });

  await page.goto(`/play?gameId=${gameId}`);
  await expect(page.getByRole('heading', { name: '听故事' })).toBeVisible();
  await expect(page.getByText('公元 2026 年 8 月 13 日')).toBeVisible();
  await expect(page.getByRole('button', { name: '拆开信封' })).toBeVisible();
  await expect(page.getByPlaceholder('输入你想做的事...')).toHaveCount(0);
  await expect.poll(() => fixture.narrationCalls).toBe(1);
  await expect.poll(() => page.evaluate(() => (window as unknown as { __storyAudioEvents: { play: number } }).__storyAudioEvents.play)).toBeGreaterThan(0);

  const story = page.getByRole('region', { name: '故事正文' });
  await expect(story.getByText('林舟把追索失落往事的愿望，压进无名信带来的迟疑里。')).toBeVisible();
  const settingsTrigger = page.getByRole('button', { name: '朗读设置' });
  await settingsTrigger.click();
  const settings = page.getByRole('dialog', { name: '朗读设置' });
  await expect(settings.getByRole('checkbox', { name: '下一章自动播放' })).toBeChecked();
  const libraryTrigger = settings.getByRole('button', { name: '查看全部中文音色' });
  await libraryTrigger.click();
  const library = page.getByRole('dialog', { name: '全部中文音色' });
  await expect(library.getByRole('searchbox')).toBeVisible();
  await library.getByRole('button', { name: '关闭全部中文音色' }).click();
  await expect(libraryTrigger).toBeFocused();
  const screenshot = test.info().outputPath('reading-preferences.png');
  await page.screenshot({ path: screenshot });
  await test.info().attach('reading-preferences', { path: screenshot, contentType: 'image/png' });
  await settings.getByRole('button', { name: '关闭朗读设置' }).click();
  await expect(settingsTrigger).toBeFocused();

  await page.getByRole('button', { name: /^(打开工具|更多)$/ }).first().click();
  await page.getByRole('button', { name: '生成人生总结' }).click();
  const summary = page.getByRole('dialog', { name: '人生总结' });
  await expect(summary).toContainText('已整理 1 / 3 段');
  await expect(summary).toContainText('信封与仓库的故事。');
  await expect(summary).toContainText('第1-96周');
  await summary.getByRole('button', { name: '关闭人生总结' }).click();
  await expect(summary).toBeHidden();

  const collapse = page.getByRole('button', { name: '收起故事正文' });
  const before = await collapse.boundingBox();
  expect(before!.height).toBeGreaterThanOrEqual(44);
  await collapse.click();
  const expand = page.getByRole('button', { name: '查看故事正文' });
  await expect(expand).toHaveAttribute('aria-expanded', 'false');
  await expect(story).toHaveCount(0);
  await expand.click();
  await expect(collapse).toHaveAttribute('aria-expanded', 'true');
  const second = story.getByRole('button', { name: '雨后的书铺里，他发现了一封没有署名的信，窗外的雨声渐渐停了。' });
  await expect(second).toHaveAttribute('title', '从第 2 段开始朗读');
  await second.click();
  await expect(second).toHaveAttribute('aria-current', 'true');
  await expect(page.locator('audio[data-active="true"]')).toHaveAttribute('src', `/api/voice-reading/audio/day-${fixture.dayIndex}-1.wav`);
  const choices = page.getByRole('dialog', { name: '你的选择' });
  await expect(choices).toHaveCount(0);
  await page.locator('audio[data-active="true"]').dispatchEvent('ended');
  await expect(choices.getByRole('button', { name: /拆开信封/ })).toBeInViewport({ ratio: 1 });
  await expect(choices.getByRole('button', { name: /推荐.*先询问掌柜/ })).toBeInViewport({ ratio: 1 });
  const choiceScreenshot = test.info().outputPath('chapter-choices.png');
  await page.screenshot({ path: choiceScreenshot });
  await test.info().attach('chapter-choices', { path: choiceScreenshot, contentType: 'image/png' });
  await choices.getByRole('button', { name: '关闭选项' }).click();
  await expect(choices).toHaveCount(0);
  await page.getByRole('button', { name: '查看选项' }).click();
  const pausesBeforeChoice = await page.evaluate(() => (window as unknown as { __storyAudioEvents: { pause: number } }).__storyAudioEvents.pause);
  const transitionStartedAt = Date.now();
  await choices.getByRole('button', { name: /拆开信封/ }).click();

  await expect(page.getByText('信封尚未拆尽沉默，时间已携着余韵走向明日。')).toBeVisible();
  await expect(page.getByText('公元 2026 年 8 月 14 日')).toHaveCount(1);
  await expect(
    page
      .getByTestId('daily-transition-layer')
      .getByText('公元 2026 年 8 月 14 日', { exact: true }),
  ).toBeVisible();
  await expect(page.getByRole('button', { name: '进入仓库' })).toBeHidden();
  await expect(page.getByRole('heading', { name: '听故事' })).toBeVisible();
  await expect(page.getByRole('button', { name: '进入仓库' })).toBeVisible();
  await expect(choices).toHaveCount(0);
  expect(Date.now() - transitionStartedAt).toBeGreaterThanOrEqual(900);
  await expect(page.getByRole('button', { name: /进入周中|进入周末|确认并继续/ })).toHaveCount(0);
  await expect.poll(() => fixture.narrationCalls).toBe(2);
  await expect.poll(() => page.evaluate(() => (window as unknown as { __storyAudioEvents: { pause: number } }).__storyAudioEvents.pause)).toBeGreaterThan(pausesBeforeChoice);
  expect(fixture.choiceCalls).toBe(1);
  await expect(summary).toBeHidden();
  expect(summaryRequests).toEqual([{ weeks: null }]);
  expect(fixture.polls).toBe(1);
  fixture.expectNoMusic();
  expect(narratedTexts).not.toContain('信封尚未拆尽沉默，时间已携着余韵走向明日。');

  // Another session changes this save during the second explicit review.
  await page.getByRole('button', { name: /^(打开工具|更多)$/ }).first().click();
  await page.getByRole('button', { name: '生成人生总结' }).click();
  await expect(summary).toContainText('存档进度已更新');
  await expect(summary).not.toContainText('信封与仓库的故事。');
  await summary.getByRole('button', { name: '重新读取存档' }).click();
  await expect(page.getByRole('button', { name: '前往车站' })).toBeVisible();
  await expect(summary).toBeHidden();
  expect(summaryRequests).toEqual([{ weeks: null }, { weeks: null }]);
  expect(fixture.polls).toBe(2);
  expect(fixture.choiceCalls).toBe(1);
  fixture.expectNoMusic();
});

test('migrated save resumes on its mapped calendar date without legacy controls', async ({ page }) => {
  const gameId = 880002;
  const timeline = {
    version: 2,
    start_date: '2026-01-05',
    current_date: '2026-01-14',
    day_index: 9,
    day_number: 10,
    completed_days: 9,
    week_number: 2,
    weekday: 3,
    total_days: 672,
  };
  const state = {
    game_id: gameId,
    player_state: {
      player_name: '旧存档角色',
      age: 30,
      timeline_version: 2,
      timeline,
      day_history: [{ day_index: 6, story_date: '2026-01-11', event_description: '旧周末正文' }],
      character_settings: { era: { year: 2026 } },
    },
    progress: { timeline },
    round_info: { timeline, current_round: 9, game_over: false },
    current_event: {
      event_id: 'day:9',
      revision: 1,
      story_date: '2026-01-14',
      event_description: [
        '迁移后的未选择事件仍停留在原周中映射日期。',
        '他把整捆旧信按日期摊开，逐一辨认信封上褪色的字迹。'.repeat(16),
      ].join('\n\n'),
      options: [{ text: '查看旧信' }, { text: '暂时收起' }],
    },
    constraint_level: 'expert',
  };

  await page.route(`**/api/games/${gameId}`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(state) }),
  );
  await page.route('**/api/games/active', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(state) }),
  );
  await page.route('**/api/auth/me', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: '{}' }),
  );
  await stubHighQualityNarration(page);
  await page.route(`**/api/images/**/${gameId}**`, (route) =>
    route.fulfill({ status: 404, contentType: 'application/json', body: '{}' }),
  );

  await page.goto(`/play?gameId=${gameId}`);
  await expect(page.getByText('公元 2026 年 1 月 14 日')).toBeVisible();
  await expect(page.getByText('迁移后的未选择事件仍停留在原周中映射日期。')).toBeVisible();
  await expect(page.getByRole('button', { name: '查看旧信' })).toBeVisible();
  await expect(page.getByRole('button', { name: /进入周中|进入周末|确认并继续/ })).toHaveCount(0);
  const passages = page.getByRole('region', { name: '故事正文' });
  await passages.focus();
  await passages.press('End');
  const choices = page.getByRole('dialog', { name: '你的选择' });
  await expect(choices.getByRole('button', { name: /查看旧信/ })).toBeInViewport({ ratio: 1 });
  await page.keyboard.press('Escape');
  await expect(choices).toHaveCount(0);
  await expect(page.getByRole('button', { name: '查看选项' })).toBeFocused();
});

test('refresh after a saved choice safely retries generation on the advanced day', async ({ page }) => {
  const gameId = 880003;
  const timeline = {
    version: 2,
    start_date: '2026-08-13',
    current_date: '2026-08-14',
    day_index: 1,
    day_number: 2,
    completed_days: 1,
    week_number: 1,
    weekday: 5,
    total_days: 672,
  };
  const state = {
    game_id: gameId,
    player_state: {
      player_name: '断线恢复角色',
      age: 22,
      timeline_version: 2,
      timeline,
      day_history: [{
        event_id: 'daily-0',
        day_index: 0,
        story_date: '2026-08-13',
        event_description: '第一天已结算',
        choice: '继续',
        transition_text: '今日的回声渐远，明日已从静处缓缓靠近。',
        postprocessing_status: 'pending',
      }],
      character_settings: { era: { year: 2026 } },
    },
    progress: { timeline },
    round_info: { timeline, current_round: 1, game_over: false },
    current_event: null,
    constraint_level: 'expert',
  };
  let generationCalls = 0;

  await page.route(`**/api/games/${gameId}`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(state) }),
  );
  await page.route('**/api/games/active', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(state) }),
  );
  await page.route(`**/api/games/${gameId}/event`, async (route) => {
    generationCalls += 1;
    await route.fulfill({
      status: 200,
      headers: { 'Content-Type': 'text/event-stream' },
      body: `event: complete\ndata: ${JSON.stringify({
        event_id: 'daily-1',
        revision: 1,
        story_date: '2026-08-14',
        event_description: '刷新后，第二天故事在正确日期重新生成。',
        options: [{ text: '继续调查' }, { text: '先休息' }],
      })}\n\ndata: [DONE]\n\n`,
    });
  });
  await page.route('**/api/auth/me', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: '{}' }),
  );
  await stubHighQualityNarration(page);
  await page.route(`**/api/images/**/${gameId}**`, (route) =>
    route.fulfill({ status: 404, contentType: 'application/json', body: '{}' }),
  );

  await page.goto(`/play?gameId=${gameId}`);
  await expect(page.getByText('今日的回声渐远，明日已从静处缓缓靠近。')).toBeVisible();
  await expect(page.getByText('公元 2026 年 8 月 14 日')).toHaveCount(1);
  await expect(
    page
      .getByTestId('daily-transition-layer')
      .getByText('公元 2026 年 8 月 14 日', { exact: true }),
  ).toBeVisible();
  await expect(page.getByText('刷新后，第二天故事在正确日期重新生成。')).toBeVisible();
  await expect(page.getByRole('button', { name: '继续调查' })).toBeVisible();
  expect(generationCalls).toBe(1);
});

test('continue from home, retry the opening and settle once into the next day', async ({ page }) => {
  const gameId = 880004;
  const timeline = {
    version: 2,
    start_date: '2026-08-13',
    current_date: '2026-08-13',
    day_index: 0,
    day_number: 1,
    completed_days: 0,
    week_number: 1,
    weekday: 4,
    total_days: 672,
  };
  const state = {
    game_id: gameId,
    player_state: {
      player_name: '林岚',
      age: 28,
      timeline_version: 2,
      timeline,
      day_history: [],
      character_settings: { name: '林岚', life_vision: '开一间社区书店' },
      resume_view: {
        phase: 'failed',
        failure: {
          code: 'RETRY_EXHAUSTED',
          summary: '故事生成未能完成',
          detail: 'daily_opening_not_single_sentence',
          retryable: true,
          attempts_used: 2,
          quality_level: 'master',
        },
      },
    },
    progress: { timeline },
    round_info: { timeline, current_round: 0, game_over: false },
    current_event: null,
    constraint_level: 'master',
  };
  const story = '林岚想开一间社区书店，却还凑不齐租金。她决定先把账目理清。\n\n清晨她来到旧街店面，房东催她答复。';
  let generationCalls = 0;

  let choiceCalls = 0;
  const tomorrow = {
    ...timeline, day_index: 1, completed_days: 1, day_number: 2, weekday: 5, current_date: '2026-08-14',
  };
  await page.route('**/api/games', route => route.fulfill({ json: [
    { game_id: gameId + 1, player_name: '草稿', has_progress: false, week: 0 },
    { game_id: gameId, player_name: '林岚', has_progress: true, week: 0 },
  ] }));
  await page.route('**/api/presets', route => route.fulfill({ json: [] }));
  await page.route(`**/api/games/${gameId}`, route => route.fulfill({
    json: choiceCalls === 0 ? state : {
      ...state,
      player_state: { ...state.player_state, timeline: tomorrow, resume_view: null, day_history: [
        { day_index: 0, story_date: timeline.current_date, choice: '争取宽限', event_description: story },
      ] },
      progress: { timeline: tomorrow },
      round_info: { ...state.round_info, timeline: tomorrow, current_round: 1 },
    },
  }));
  await page.route(`**/api/games/${gameId}/choice`, route => {
    choiceCalls++;
    expect(route.request().postDataJSON()).toEqual({
      event_id: 'daily-0-retried', revision: 1, option_index: 1,
    });
    return route.fulfill({
      contentType: 'text/event-stream',
      body: `event: complete\ndata: ${JSON.stringify({ next_timeline: tomorrow, game_over: false })}\n\ndata: [DONE]\n\n`,
    });
  });
  await page.route(`**/api/games/${gameId}/event`, async (route) => {
    generationCalls += 1;
    const event = choiceCalls === 0 ? {
      event_id: 'daily-0-retried',
      revision: 1,
      story_date: timeline.current_date,
      event_description: story,
      options: [{ text: '签下租约', effects: {} }, { text: '争取宽限', effects: {} }],
    } : {
      event_id: 'daily-1',
      revision: 1,
      story_date: tomorrow.current_date,
      event_description: '房东答应再等两天，林岚把合同收进了包里。',
      options: [{ text: '找合伙人', effects: {} }, { text: '再看看其他铺面', effects: {} }],
    };
    const retry = choiceCalls === 0 ? 'event: status\ndata: {"phase":"retry","attempt":2,"max_attempts":2}\n\n' : '';
    await route.fulfill({
      contentType: 'text/event-stream',
      body: `${retry}event: complete\ndata: ${JSON.stringify(event)}\n\ndata: [DONE]\n\n`,
    });
  });
  await page.route('**/api/auth/me', route =>
    route.fulfill({ json: { user_id: 1, display_name: '体验用户', public_id: 'daily-qa' } }),
  );
  await stubHighQualityNarration(page);
  // Home also restores the saved portrait. The query-based endpoints must
  // belong to the same fixture user as the game and the auth check.
  await page.route(`**/api/images/game/${gameId}*`, route =>
    route.fulfill({ json: { images: [], total: 0 } }),
  );
  for (const path of ['jobs/latest', 'candidates', 'selection']) {
    await page.route(`**/api/images/character/${path}?game_id=${gameId}`, route =>
      route.fulfill({ json: null }),
    );
  }
  await page.route(`**/api/images/scene*/${gameId}**`, (route) =>
    route.fulfill({ status: 404, contentType: 'application/json', body: '{}' }),
  );
  await page.route(`**/api/story-video/${gameId}`, route =>
    route.fulfill({ json: { member: false, enabled: false } }),
  );

  await page.goto('/');
  await page.getByRole('button', { name: /继续游戏.*林岚/ }).click();
  const failure = page.getByRole('alert').filter({ hasText: '故事生成未能完成' });
  await expect(failure).toBeVisible();
  await failure.getByRole('button', { name: '再次生成' }).click();
  const storyRegion = page.getByRole('region', { name: '故事正文' });
  await expect(storyRegion.getByText(
    '林岚想开一间社区书店，却还凑不齐租金。她决定先把账目理清。',
  )).toBeVisible();
  await expect(storyRegion.getByText('清晨她来到旧街店面，房东催她答复。')).toBeVisible();
  await expect(page.getByRole('button', { name: '签下租约' })).toBeVisible();
  await expect(failure).not.toBeVisible();
  expect(generationCalls).toBe(1);
  await page.getByRole('button', { name: /争取宽限/ }).click();
  await expect(page.getByTestId('daily-transition-layer')).toContainText('争取宽限');
  await expect(storyRegion.getByText('房东答应再等两天，林岚把合同收进了包里。')).toBeVisible();
  await expect(page.getByRole('button', { name: /找合伙人/ })).toBeVisible();
  expect(choiceCalls).toBe(1);
  expect(generationCalls).toBe(2);
});

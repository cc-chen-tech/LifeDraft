import { expect, test, type Locator, type Page, type Route } from '@playwright/test';
import { openPlayTools } from './helpers/play-tools';

const GAME_ID = 880101;
const AUDIO_DURATION_SECONDS = 12;
const SECOND_PARAGRAPH = '第二段：他沿着墨迹留下的线索走向河边仓库。';
const LONG_PARAGRAPH = SECOND_PARAGRAPH + '雨点落在信封上，字迹渐渐洇开。'.repeat(20);
const STALL_WATCHDOG_MS = 8_000;
const FIXTURE_AUDIO_PATH = '/api/voice-reading/audio/fixture-chapter.wav';

type AudioDiagnostic = {
  paragraphIndex: number;
  mediaState: string;
  currentTimeMs: number;
  observedAtMs: number;
};

type AudioRouteRequest = {
  path: string;
  observedAtMs: number;
};

type AudioFixture = {
  audioRequests: string[];
  audioRouteRequests: AudioRouteRequest[];
  rangeRequests: string[];
  choiceRequests: number;
  diagnostics: AudioDiagnostic[];
};

type FixtureOptions = {
  longStory?: boolean;
  history?: boolean;
  autoRead?: boolean;
  firstParagraph?: string;
  separateScenes?: 'distinct' | 'repeated';
  failFirstAudioRequest?: boolean;
  progress?: { paragraphIndex: number; positionMs: number };
  stallFirstJobPoll?: boolean;
  secondParagraph?: string;
  secondWordCues?: [number, number][];
};

/**
 * Produce a short PCM WAV in memory so the browser decodes real audio without
 * committing an opaque binary fixture. The low sample rate keeps each test
 * fixture below 200 KiB while retaining enough duration for the 8s watchdog.
 */
function createPlayableWav(): Buffer {
  const sampleRate = 8_000;
  const sampleCount = sampleRate * AUDIO_DURATION_SECONDS;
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
  for (let sample = 0; sample < sampleCount; sample += 1) {
    const amplitude = Math.round(Math.sin((sample / sampleRate) * Math.PI * 2 * 440) * 1_200);
    wav.writeInt16LE(amplitude, 44 + sample * 2);
  }
  return wav;
}

function parseRange(range: string | undefined, byteLength: number): { start: number; end: number } | null {
  if (!range) return null;
  const match = /^bytes=(\d*)-(\d*)$/.exec(range);
  if (!match) return null;
  const [, startText, endText] = match;
  if (!startText && !endText) return null;
  if (!startText) {
    const suffixLength = Number(endText);
    return { start: Math.max(0, byteLength - suffixLength), end: byteLength - 1 };
  }
  const start = Number(startText);
  const end = endText ? Math.min(Number(endText), byteLength - 1) : byteLength - 1;
  if (start > end || start >= byteLength) return null;
  return { start, end };
}

async function fulfillRangeAudio(route: Route, wav: Buffer, fixture: AudioFixture, shouldFail: boolean): Promise<void> {
  const request = route.request();
  const range = (await request.headerValue('range')) ?? undefined;
  const path = new URL(request.url()).pathname;
  fixture.audioRequests.push(path);
  // Browser diagnostic Date.now() and this test-process Date.now() use the
  // same local host's Unix wall-clock epoch, so their deltas are comparable.
  fixture.audioRouteRequests.push({ path, observedAtMs: Date.now() });
  if (range) fixture.rangeRequests.push(range);

  if (shouldFail) {
    await route.fulfill({ status: 503, contentType: 'text/plain', body: 'temporary audio transport failure' });
    return;
  }

  const selection = parseRange(range, wav.length);
  if (range && !selection) {
    await route.fulfill({
      status: 416,
      headers: { 'accept-ranges': 'bytes', 'content-range': `bytes */${wav.length}` },
    });
    return;
  }
  const body = selection ? wav.subarray(selection.start, selection.end + 1) : wav;
  await route.fulfill({
    status: selection ? 206 : 200,
    contentType: 'audio/wav',
    headers: {
      'accept-ranges': 'bytes',
      'content-length': String(body.length),
      ...(selection ? { 'content-range': `bytes ${selection.start}-${selection.end}/${wav.length}` } : {}),
    },
    body,
  });
}

function observeAudioDiagnostics(page: Page, fixture: AudioFixture): void {
  page.on('console', async (message) => {
    if (message.type() !== 'info' || message.args().length < 2) return;
    const [label, diagnostic] = message.args();
    if (await label.jsonValue() !== '[StoryListeningExperience] audio') return;
    const value = await diagnostic.jsonValue() as AudioDiagnostic;
    if (typeof value.mediaState === 'string') fixture.diagnostics.push(value);
  });
}

async function installFixture(page: Page, options: FixtureOptions = {}): Promise<AudioFixture> {
  const fixture: AudioFixture = {
    audioRequests: [],
    audioRouteRequests: [],
    rangeRequests: [],
    choiceRequests: 0,
    diagnostics: [],
  };
  const wav = createPlayableWav();
  let failNextAudioRequest = options.failFirstAudioRequest === true;
  const story = [
    options.firstParagraph ?? '第一段：雨后的书铺里，林舟发现了一封没有署名的信。',
    options.secondParagraph ?? (options.longStory ? LONG_PARAGRAPH : SECOND_PARAGRAPH),
    '第三段：晨雾散去时，仓门后传来熟悉的脚步声。',
  ].join('\n\n');
  const timeline = {
    version: 2,
    start_date: '2026-08-13',
    current_date: '2026-08-13',
    day_index: options.history ? 2 : 0,
    day_number: options.history ? 3 : 1,
    completed_days: options.history ? 2 : 0,
    week_number: 1,
    weekday: 4,
    total_days: 672,
  };
  const gameState = {
    game_id: GAME_ID,
    player_state: {
      player_name: '林舟',
      day_history: options.history ? [0, 1].map(day => ({
        day_index: day, story_date: `2026-08-1${day + 1}`,
        event_description: `回顾第${day + 1}天。${story}`,
      })) : undefined,
      age: 22,
      timeline_version: 2,
      timeline,
      character_settings: { era: { year: 2026 }, age: { age: 22 } },
    },
    progress: { timeline },
    round_info: { timeline, current_round: 0, game_over: false },
    current_event: {
      event_id: 'audio-transport-day-0',
      revision: 1,
      story_date: '2026-08-13',
      event_description: story,
      options: [{ text: '拆开信封' }, { text: '先询问掌柜' }],
    },
    constraint_level: 'expert',
  };

  await page.route('**/api/auth/me', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ user_id: 1, public_id: 'AUDIO-E2E', display_name: 'Audio E2E' }),
  }));
  await page.route('**/api/games/active', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(gameState),
  }));
  await page.route(`**/api/games/${GAME_ID}`, (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(gameState),
  }));
  await page.route(`**/api/images/**/${GAME_ID}**`, (route) => route.fulfill({
    status: 404,
    contentType: 'application/json',
    body: JSON.stringify({ detail: 'fixture' }),
  }));
  await page.route('**/api/voice-reading/cast/*', route => route.fulfill({
    json: { enabled: false, revision: 0, actors: [] },
  }));
  await page.route('**/api/voice-reading/settings', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({
      auto_read_enabled: options.autoRead ?? true,
      selected_voice_color: 'warm_female',
      selected_speed: 1,
      tts_provider: 'minimax',
      tts_model: 'speech-2.8-turbo',
      tts_provider_available: true,
      backend_audio_enabled: true,
      playback_mode: 'audio',
    }),
  }));
  await page.route('**/api/voice-reading/progress**', (route) => {
    if (route.request().method() !== 'GET') return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    if (!options.progress) return route.fulfill({ status: 404, contentType: 'application/json', body: '{}' });
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        paragraph_index: options.progress.paragraphIndex,
        position_ms: options.progress.positionMs,
        completed: false,
      }),
    });
  });
  const sceneIndex = (index: number) => options.separateScenes === 'repeated' && index === 1 ? 0 : index;
  const readyJob = {
    job_id: 777,
    status: options.separateScenes ? 'failed' : 'ready',
    playback_mode: 'audio',
    provider: 'minimax',
    model: 'speech-2.8-turbo',
    message: '',
    segments: [0, 1, 2].map((paragraph_index) => ({
      paragraph_index,
      status: 'ready',
      audio_url: options.separateScenes ? `/api/voice-reading/audio/scene-${sceneIndex(paragraph_index)}.wav` : FIXTURE_AUDIO_PATH,
      duration_ms: options.separateScenes ? 12_000 : 4_000,
      media_type: 'audio/wav',
      start_ms: options.separateScenes ? 0 : paragraph_index * 4_000,
      end_ms: options.separateScenes ? 12_000 : (paragraph_index + 1) * 4_000,
      word_cues: paragraph_index === 1 ? options.secondWordCues : undefined,
    })),
  };
  await page.route('**/api/voice-reading/read', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(options.history && !options.separateScenes
      ? {
        ...readyJob,
        segments: readyJob.segments.map(segment => ({
          ...segment,
          audio_url: `/api/voice-reading/audio/day-${route.request().postDataJSON().context.day_index}.wav`,
        })),
      }
      : options.stallFirstJobPoll
      ? { ...readyJob, status: 'processing', segments: [] }
      : readyJob),
  }));
  let polls = 0;
  await page.route('**/api/voice-reading/jobs/777', async (route) => {
    polls += 1;
    if (options.stallFirstJobPoll && polls === 1) {
      // Reproduce the incident with a real fetch deadline, not a fabricated
      // error object. The backend can finish after the browser has aborted.
      await new Promise((resolve) => setTimeout(resolve, 22_000));
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(readyJob) }).catch(() => undefined);
      return;
    }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(readyJob) });
  });
  await page.route('**/api/voice-reading/audio/*.wav', (route) => {
    const path = new URL(route.request().url()).pathname;
    const shouldFail = failNextAudioRequest && path === FIXTURE_AUDIO_PATH;
    if (shouldFail) failNextAudioRequest = false;
    return fulfillRangeAudio(route, wav, fixture, shouldFail);
  });
  await page.route(`**/api/games/${GAME_ID}/choice`, (route) => {
    fixture.choiceRequests += 1;
    return route.fulfill({
      status: 200,
      headers: { 'content-type': 'text/event-stream' },
      body: `event: complete\ndata: ${JSON.stringify({ effects_applied: {}, story_continuation: '', game_over: false })}\n\ndata: [DONE]\n\n`,
    });
  });
  return fixture;
}

async function expectRealPlayback(page: Page): Promise<void> {
  await expect.poll(
    () => page.locator('audio[data-active="true"]').evaluate(async (element) => {
      const audio = element as HTMLAudioElement;
      if (!audio.currentSrc || audio.muted || audio.paused || audio.seeking || audio.ended) return false;
      // A restored position can be nonzero even while play() is stalled.
      // Sample the same player across a short window, excluding seek jumps.
      const { currentSrc, currentTime } = audio;
      let sought = false;
      const onSeek = () => { sought = true; };
      audio.addEventListener('seeking', onSeek);
      await new Promise(resolve => setTimeout(resolve, 120));
      audio.removeEventListener('seeking', onSeek);
      if (sought || audio.seeking || audio.currentSrc !== currentSrc
        || !audio.isConnected || audio.dataset.active !== 'true') return false;
      const advance = audio.currentTime - currentTime;
      return audio.ended ? advance > 0 : !audio.paused && !audio.muted && advance > 0.05;
    }),
    { timeout: 15_000, message: 'Expected the active audio clock to advance without seeking' },
  ).toBe(true);
}

function routeRequestsForPath(fixture: AudioFixture, path: string): AudioRouteRequest[] {
  return fixture.audioRouteRequests.filter((request) => request.path === path);
}

async function expectErrorWatchdogArmed(
  fixture: AudioFixture,
  paragraphIndex: number,
  path: string,
): Promise<AudioDiagnostic> {
  await expect.poll(
    () => fixture.diagnostics.some((diagnostic) => (
      diagnostic.mediaState === 'error'
      && diagnostic.paragraphIndex === paragraphIndex
    )) && routeRequestsForPath(fixture, path).length === 1,
    { timeout: 5_000 },
  ).toBe(true);
  const diagnostic = [...fixture.diagnostics]
    .reverse()
    .find((entry) => entry.mediaState === 'error' && entry.paragraphIndex === paragraphIndex);
  if (!diagnostic) throw new Error(`Missing error diagnostic for paragraph ${paragraphIndex}`);
  return diagnostic;
}

async function installScene(page: Page, ready?: Promise<void>) {
  const scene = {
    scene_id: 1, week: 0, round_number: 0, stage: 'event', day_index: 0,
    image_url: '/api/images/reader-fixture.png', scene_description: '书铺',
  };
  await page.route('**/api/images/reader-fixture.png', route => route.fulfill({
    contentType: 'image/png',
    body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64'),
  }));
  await page.route('**/api/images/scenes/**', async route => {
    await ready;
    return route.fulfill({ json: { scenes: [scene] } });
  });
  await page.route('**/api/images/scene/**', async route => {
    await ready;
    return route.fulfill({ json: scene });
  });
}

// Model WebKit's per-element permission while keeping the real decoder, HTTP
// range requests and playback clock. A previous click on the page is insufficient.
async function requireMediaGesture(page: Page) {
  await page.addInitScript(() => {
    const allowed = new WeakSet<HTMLMediaElement>();
    const play = HTMLMediaElement.prototype.play;
    let click: Event | undefined;
    window.addEventListener('click', event => { if (event.isTrusted) click = event; }, true);
    HTMLMediaElement.prototype.play = function () {
      if (click && click.eventPhase !== Event.NONE) allowed.add(this);
      if (!allowed.has(this)) return Promise.reject(new DOMException('Tap required', 'NotAllowedError'));
      return play.call(this);
    };
  });
}

async function selectFirstHistoryChapter(page: Page) {
  const tools = await openPlayTools(page);
  await tools.getByRole('button', { name: '打开历史回顾', exact: true }).click();
  await page.getByRole('button', { name: /第 1 天：阅读正文/ }).click();
  await expect(page.getByText('历史回顾 · 只读')).toBeVisible();
}

async function openPausedReader(page: Page) {
  await page.goto(`/play?gameId=${GAME_ID}`);
  const blocked = page.getByText('语音已就绪，点播放继续朗读', { exact: true });
  const pause = page.getByRole('button', { name: '暂停朗读', exact: true });
  await expect(blocked.or(pause).first()).toBeVisible();
  if (await blocked.isVisible()) await page.getByRole('button', { name: '播放朗读', exact: true }).click();
  await expectRealPlayback(page);
  await pause.click();
}

async function seekTo(page: Page, seconds: number) {
  await page.locator('audio[data-active="true"]').evaluate((audio: HTMLAudioElement, time) => {
    audio.currentTime = time;
  }, seconds);
  await expect(page.getByRole('slider', { name: '朗读进度' })).toHaveValue(String(seconds * 1000));
}

function characterVisible(row: Locator, index: number) {
  return row.evaluate((el, offset) => {
    const range = document.createRange();
    range.setStart(el.firstChild!, offset);
    range.setEnd(el.firstChild!, offset + 1);
    const glyph = range.getBoundingClientRect();
    const pane = el.parentElement!.getBoundingClientRect();
    return glyph.top >= pane.top && glyph.bottom <= pane.bottom
      && el.contains(document.elementFromPoint(glyph.x + glyph.width / 2, glyph.y + glyph.height / 2));
  }, index);
}

test.describe('StoryListeningExperience audio transport', () => {
  test('buffers the next history chapter before the end and promotes the same player at its saved cue', async ({ page }) => {
    const fixture = await installFixture(page, { history: true, progress: { paragraphIndex: 1, positionMs: 500 } });
    await requireMediaGesture(page);
    const next = '/api/voice-reading/audio/day-1.wav';
    let nextReads = 0;
    let nextWrites = 0;
    page.on('request', request => {
      if (request.url().endsWith('/voice-reading/read') && request.postDataJSON().context.day_index === 1) nextReads++;
      if (request.method() === 'PATCH' && request.url().endsWith('/voice-reading/progress') &&
          request.postDataJSON().day_index === 1) nextWrites++;
    });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expect(page.getByText('语音已就绪，点播放继续朗读')).toBeVisible();
    await selectFirstHistoryChapter(page);
    const active = page.locator('audio[data-active=true]');
    await expect(active).toHaveAttribute('src', /day-0.wav$/);
    await expectRealPlayback(page);
    await active.evaluate(el => { (el as HTMLAudioElement).currentTime = 7; });
    const buffered = page.locator(`audio[src="${next}"]`);
    await expect.poll(() => buffered.evaluateAll(nodes =>
      nodes.some(n => (n as HTMLAudioElement).readyState >= HTMLMediaElement.HAVE_FUTURE_DATA),
    ), { timeout: 3500 }).toBe(true);
    await expect(active).toHaveAttribute('src', /day-0.wav$/);
    await expect(page.getByText('第 1 章 / 共 2 章')).toBeVisible();
    expect(await buffered.evaluate(el => {
      const player = el as HTMLAudioElement;
      player.dataset.prepared = 'yes';
      player.addEventListener('loadstart', () => { player.dataset.reloaded = 'yes'; });
      let endedAt: number;
      document.querySelector('audio[data-active=true]')!.addEventListener('ended', () => {
        endedAt = performance.now();
      }, { once: true });
      player.addEventListener('playing', () => {
        player.dataset.startGap = String(performance.now() - endedAt);
        const sample = () => {
          if (player.paused || player.seeking || player.currentTime <= 4.55) return;
          player.dataset.advanceGap = String(performance.now() - endedAt);
          player.removeEventListener('timeupdate', sample);
        };
        player.addEventListener('timeupdate', sample);
      }, { once: true });
      return player.paused;
    })).toBe(true);
    expect(nextWrites).toBe(0);
    expect(nextReads).toBe(1);
    expect(fixture.audioRequests).toContain(next);
    await active.evaluate(el => { (el as HTMLAudioElement).currentTime = 11.4; });
    await expect(page.getByText('第 2 章 / 共 2 章')).toBeVisible();
    await expect(active).toHaveAttribute('data-prepared', 'yes');
    await expectRealPlayback(page);
    await expect(active).not.toHaveAttribute('data-reloaded', 'yes');
    // Bound the measured gap, independently of the normal 15s playback retry.
    await expect(active).toHaveAttribute('data-advance-gap', /\d/);
    const gaps = await active.evaluate(el => [Number(el.dataset.startGap), Number(el.dataset.advanceGap)]);
    expect(gaps[0]).toBeLessThan(1200);
    expect(gaps[1]).toBeLessThan(1800);
    expect(await active.evaluate(el => (el as HTMLAudioElement).currentTime)).toBeGreaterThanOrEqual(4.5);
    expect(nextReads).toBe(1);
    expect(fixture.choiceRequests).toBe(0);
  });

  test('a history tap starts saved audio and carries permission through chapter changes', async ({ page }) => {
    await installFixture(page, { history: true, progress: { paragraphIndex: 1, positionMs: 500 } });
    await requireMediaGesture(page);
    await page.goto(`/play?gameId=${GAME_ID}`);
    const blocked = page.getByText('语音已就绪，点播放继续朗读');
    await expect(blocked).toBeVisible();
    await selectFirstHistoryChapter(page);
    const audio = page.locator('audio[data-active=true]');
    await expect(audio).toHaveAttribute('src', /day-0.wav$/);
    await expectRealPlayback(page);
    expect(await audio.evaluate(el => (el as HTMLAudioElement).currentTime)).toBeGreaterThanOrEqual(4.5);
    await audio.evaluate(el => { (el as HTMLAudioElement).currentTime = 11; });
    await expect(page.getByText('第 2 章 / 共 2 章')).toBeVisible();
    await expect(audio).toHaveAttribute('src', /day-1.wav$/);
    await expectRealPlayback(page);
    await page.getByRole('button', { name: '上一章', exact: true }).click();
    await expect(audio).toHaveAttribute('src', /day-0.wav$/);
    await expectRealPlayback(page);
    await page.getByRole('button', { name: '返回当前', exact: true }).click();
    await expect(audio).toHaveAttribute('src', /day-2.wav$/);
    await expectRealPlayback(page);
    await expect(blocked).toHaveCount(0);
  });

  test('a history gesture also covers a separately buffered next paragraph', async ({ page }) => {
    await installFixture(page, { history: true, separateScenes: 'distinct' });
    await requireMediaGesture(page);
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expect(page.getByText('语音已就绪，点播放继续朗读')).toBeVisible();
    await selectFirstHistoryChapter(page);
    await expectRealPlayback(page);
    const next = page.locator('audio[src$="scene-1.wav"]');
    await expect(next).toHaveCount(1);
    await next.evaluate(node => { node.dataset.warmed = 'yes'; });
    await page.locator('audio[data-active=true]').evaluate(node => {
      (node as HTMLAudioElement).currentTime = 11;
    });
    await expect(next).toHaveAttribute('data-active', 'true');
    await expect(next).toHaveAttribute('data-warmed', 'yes');
    await expectRealPlayback(page);
    const active = page.locator('audio[data-active=true]');
    await active.evaluate(el => { (el as HTMLAudioElement).currentTime = 11; });
    await expect(active).toHaveAttribute('src', /scene-2.wav$/);
    await expectRealPlayback(page);
    // If only separate scenes are available, the last one may warm the
    // first scene of the next chapter. A manual advance can use it too.
    await active.evaluate(el => { (el as HTMLAudioElement).currentTime = 7; });
    const first = page.locator('audio[src$="scene-0.wav"]');
    await expect(first).toHaveCount(1, { timeout: 3500 });
    await first.evaluate(el => { el.dataset.incoming = 'yes'; });
    await page.getByRole('button', { name: '下一章', exact: true }).click();
    await expect(page.getByText('第 2 章 / 共 2 章')).toBeVisible();
    await expect(active).toHaveAttribute('data-incoming', 'yes');
    await expectRealPlayback(page);
  });

  test('manual history playback finishes every scene with next-chapter autoplay off', async ({ page }) => {
    const fixture = await installFixture(page, { history: true, autoRead: false, separateScenes: 'distinct' });
    const reads: number[] = [];
    page.on('request', request => {
      if (request.url().endsWith('/voice-reading/read')) reads.push(request.postDataJSON().context.day_index);
    });
    await requireMediaGesture(page);
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expect(page.locator('audio[data-active=true]')).toHaveAttribute('src', /scene-0.wav$/);
    await selectFirstHistoryChapter(page);
    const audio = page.locator('audio[data-active=true]');
    await expect(audio).toHaveAttribute('src', /scene-0.wav$/);
    await expect.poll(() => audio.evaluate(el => (el as HTMLAudioElement).readyState)).toBeGreaterThan(1);
    expect(await audio.evaluate(el => (el as HTMLAudioElement).paused)).toBe(true);
    expect(fixture.diagnostics.some(entry => entry.mediaState === 'playing')).toBe(false);
    await page.getByRole('button', { name: '播放朗读', exact: true }).click();
    await expectRealPlayback(page);
    for (const scene of [1, 2]) {
      await audio.evaluate(el => { (el as HTMLAudioElement).currentTime = 11; });
      await expect(audio).toHaveAttribute('src', new RegExp(`scene-${scene}.wav$`));
      await expectRealPlayback(page);
    }
    await audio.evaluate(el => { (el as HTMLAudioElement).currentTime = 11; });
    await expect.poll(() => audio.evaluate(el => (el as HTMLAudioElement).ended)).toBe(true);
    await expect(page.getByText('第 1 章 / 共 2 章')).toBeVisible();
    expect(reads).not.toContain(1);
  });

  test('follows word timestamps through a long pause, a fast passage and a backward seek', async ({ page }) => {
    const last = LONG_PARAGRAPH.length - 2;
    await installFixture(page, {
      longStory: true,
      secondWordCues: [[50, 0], [300, 5], [2400, 155], [2700, last]],
    });
    await openPausedReader(page);
    const story = page.getByRole('region', { name: '故事正文' });
    const second = story.getByRole('button').nth(1);
    // The chapter's second paragraph starts at 4s. Its first line is still
    // being read at 6s even though half of the paragraph's time has elapsed.
    await seekTo(page, 6);
    await expect.poll(() => characterVisible(second, 5)).toBe(true);
    await seekTo(page, 6.8);
    await expect.poll(() => characterVisible(second, last)).toBe(true);
    await seekTo(page, 6.5);
    await expect.poll(() => characterVisible(second, 155)).toBe(true);
    await story.press('Home');
    await seekTo(page, 7);
    await expect.poll(() => story.evaluate(el => el.scrollTop)).toBe(0);
    await page.getByRole('button', { name: '回到正在朗读' }).click();
    await expect.poll(() => characterVisible(second, last)).toBe(true);
    await seekTo(page, 6);
    await expect.poll(() => characterVisible(second, 5)).toBe(true);
  });

  test('uses the currently playing scene clock for word timestamps before chapter assembly', async ({ page }) => {
    const last = LONG_PARAGRAPH.length - 2;
    await installFixture(page, {
      longStory: true, separateScenes: 'distinct',
      secondWordCues: [[0, 0], [7000, 150], [9000, last]],
    });
    await openPausedReader(page);
    const second = page.getByRole('region', { name: '故事正文' }).getByRole('button').nth(1);
    await second.click();
    await expectRealPlayback(page);
    await page.getByRole('button', { name: '暂停朗读', exact: true }).click();
    const active = page.locator('audio[data-active="true"]');
    await expect(active).toHaveAttribute('src', /scene-1\.wav$/);
    await active.evaluate(node => { (node as HTMLAudioElement).currentTime = 6; });
    await expect(page.getByRole('slider', { name: '朗读进度' })).toHaveValue('18000');
    await expect.poll(() => characterVisible(second, 0)).toBe(true);
    await active.evaluate(node => { (node as HTMLAudioElement).currentTime = 9.5; });
    await expect.poll(() => characterVisible(second, last)).toBe(true);
  });

  test('follows a long paragraph through its last line and respects manual reading', async ({ page, isMobile }) => {
    if (isMobile) await page.setViewportSize({ width: 393, height: 727 });
    await installFixture(page, { longStory: true });
    await openPausedReader(page);

    const story = page.getByRole('region', { name: '故事正文' });
    const second = story.getByRole('button').nth(1);
    const bottomOverflow = () => second.evaluate(row =>
      row.getBoundingClientRect().bottom - row.parentElement!.getBoundingClientRect().bottom);
    // The second paragraph occupies seconds 4 through 8.
    await seekTo(page, 4);
    // The fixed mobile dock must not cover the bottom of the reading area.
    await expect.poll(() => story.evaluate(el => {
      const box = el.getBoundingClientRect();
      return el.contains(document.elementFromPoint(box.left + box.width / 2, box.bottom - 2));
    })).toBe(true);
    const overflow = await bottomOverflow();
    expect(overflow).toBeGreaterThan(0);
    await seekTo(page, 6);
    const remaining = await bottomOverflow();
    expect(remaining).toBeGreaterThan(0);
    expect(remaining).toBeLessThan(overflow);
    await seekTo(page, 7.8);
    await expect.poll(() => characterVisible(second, LONG_PARAGRAPH.length - 1)).toBe(true);
    await seekTo(page, 4);
    await expect.poll(bottomOverflow).toBeCloseTo(overflow, 0);

    await story.press('Home');
    await expect.poll(() => story.evaluate(el => el.scrollTop)).toBe(0);
    await seekTo(page, 7.8);
    expect(await story.evaluate(el => el.scrollTop)).toBe(0);
    await page.getByRole('button', { name: '回到正在朗读' }).click();
    await expect.poll(() => characterVisible(second, LONG_PARAGRAPH.length - 1)).toBe(true);
    await expect(page.getByRole('dialog', { name: '你的选择' })).toHaveCount(0);
  });

  test('keeps the spoken line visible across uneven line breaks and reflow while paused', async ({ page }) => {
    // Half the characters occupy just a few lines, followed by many short replies.
    const intro = '雨点落在信封上，字迹渐渐洇开。'.repeat(10);
    const replies = '\n嗯。'.repeat(intro.length / 3);
    await installFixture(page, { secondParagraph: intro + '灯' + replies });
    await openPausedReader(page);
    const story = page.getByRole('region', { name: '故事正文' });
    const second = story.getByRole('button').nth(1);
    await seekTo(page, 6);
    await expect.poll(() => characterVisible(second, intro.length)).toBe(true);
    await story.evaluate(el => { el.style.width = '55%'; });
    await expect.poll(() => characterVisible(second, intro.length)).toBe(true);
  });

  test('keeps playback controls and the long paragraph visible when the illustration arrives late', async ({ page, isMobile }) => {
    if (isMobile) await page.setViewportSize({ width: 320, height: 568 });
    await installFixture(page, { longStory: true });
    let showImage!: () => void;
    await installScene(page, new Promise<void>(resolve => { showImage = resolve; }));
    await openPausedReader(page);
    await seekTo(page, 7.8);
    const second = page.getByRole('region', { name: '故事正文' }).getByRole('button').nth(1);
    await expect.poll(() => characterVisible(second, LONG_PARAGRAPH.length - 1)).toBe(true);
    showImage();
    await expect(page.locator('[data-reader-image="ready"]')).toBeVisible();
    await expect.poll(() => characterVisible(second, LONG_PARAGRAPH.length - 1)).toBe(true);
    await expect(page.getByRole('button', { name: '播放朗读', exact: true })).toBeInViewport({ ratio: 1 });
  });

  test('returning from the choices keeps the spoken line below the sticky player', async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 568 });
    await installFixture(page, { longStory: true });
    await installScene(page);
    await openPausedReader(page);
    const story = page.getByRole('region', { name: '故事正文' });
    const second = story.getByRole('button').nth(1);
    await seekTo(page, 7.8);
    await story.press('Home');
    const resume = page.getByRole('button', { name: '回到正在朗读' });
    await expect(resume).toBeVisible();
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    await resume.click();
    // Home can still be animating on the compositor when we click. A single
    // visible frame immediately after returning doesn't prove we stayed there.
    await story.evaluate(async el => {
      let last = el.scrollTop;
      let stableFrames = 0;
      while (stableFrames < 4) {
        await new Promise(requestAnimationFrame);
        stableFrames = el.scrollTop === last ? stableFrames + 1 : 0;
        last = el.scrollTop;
      }
    });
    await expect.poll(() => characterVisible(second, Math.floor(LONG_PARAGRAPH.length * 0.95))).toBe(true);
    await seekTo(page, 4);
    await expect.poll(() => characterVisible(second, 0)).toBe(true);
  });

  test('a natural paragraph change keeps the same choice under the finger', async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 667 });
    await installFixture(page, { longStory: true });
    await installScene(page);
    await openPausedReader(page);
    await expect(page.locator('[data-reader-image="ready"]')).toBeVisible();
    await seekTo(page, 2);
    await page.getByRole('button', { name: '播放朗读', exact: true }).click();
    // Scroll the outer page to the choices without touching the transcript.
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    const rows = page.getByRole('region', { name: '故事正文' }).getByRole('button');
    await expect(rows.first()).toHaveAttribute('aria-current', 'true');
    const option = page.getByRole('button', { name: /先询问掌柜/ });
    const point = await option.evaluate(el => {
      const rect = el.getBoundingClientRect();
      return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
    });
    const hitsOption = () => option.evaluate((el, { x, y }) => el.contains(document.elementFromPoint(x, y)), point);
    expect(await hitsOption()).toBe(true);
    await expect(rows.nth(1)).toHaveAttribute('aria-current', 'true');
    expect(await hitsOption()).toBe(true);
  });

  test('clears the dock when only the viewport height changes at the minimum pane size', async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 548 });
    await installFixture(page, { longStory: true });
    await installScene(page);
    await openPausedReader(page);
    await expect(page.locator('[data-reader-image="ready"]')).toBeVisible();
    const rows = page.getByRole('region', { name: '故事正文' }).getByRole('button');
    await seekTo(page, 0);
    await expect.poll(() => characterVisible(rows.first(), 0)).toBe(true);
    await seekTo(page, 7.8);
    await expect.poll(() => characterVisible(rows.nth(1), LONG_PARAGRAPH.length - 1)).toBe(true);
    await page.setViewportSize({ width: 320, height: 390 });
    await expect.poll(() => characterVisible(rows.nth(1), LONG_PARAGRAPH.length - 1)).toBe(true);
  });

  test('manual reading reveals choices while narration continues after selecting a paragraph', async ({ page, isMobile }) => {
    const fixture = await installFixture(page, { longStory: true });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const story = page.getByRole('region', { name: '故事正文' });
    const first = story.getByRole('button').first();
    await first.click();
    const choices = page.getByRole('dialog', { name: '你的选择' });
    await expect(choices).toHaveCount(0);
    if (isMobile) {
      await story.press('End');
    } else {
      await story.hover();
      await page.mouse.wheel(0, 1600);
    }
    await expect(choices.getByRole('button', { name: /拆开信封/ })).toBeInViewport({ ratio: 1 });
    await expectRealPlayback(page);
    await choices.getByRole('button', { name: '关闭选项' }).click();
    await expect(choices).toHaveCount(0);
    expect(fixture.choiceRequests).toBe(0);
  });

  test('recovers the original voice after a real 20s job poll timeout', async ({ page }) => {
    const fixture = await installFixture(page, { stallFirstJobPoll: true });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expect(page.getByRole('heading', { name: '听故事' })).toBeVisible();
    // Allow the 20s request deadline, the 15s hidden-page retry backoff, and
    // enough scheduler margin for a loaded full-suite run.
    await expect.poll(() => fixture.audioRequests.length, { timeout: 45_000 }).toBeGreaterThan(0);
    await expect(page.locator('audio[data-active="true"]')).toHaveAttribute('src', FIXTURE_AUDIO_PATH);
    // A long wait can outlive WebKit's autoplay permission. Only take the
    // gesture path when the player explicitly reports a browser policy denial.
    const blocked = page.getByText('语音已就绪，点播放继续朗读', { exact: true });
    const playing = page.getByRole('button', { name: '暂停朗读', exact: true });
    await expect(blocked.or(playing).first()).toBeVisible();
    if (await blocked.isVisible()) {
      await page.getByRole('button', { name: '播放朗读', exact: true }).click();
    }
    await expectRealPlayback(page);
    await expect(page.getByText('高质量语音暂时不可用，已切换浏览器朗读')).toHaveCount(0);
    expect(new Set(fixture.audioRequests)).toEqual(new Set([FIXTURE_AUDIO_PATH]));
  });

  test('retries the final paused progress after HTTP 503 without new playback events', async ({ page }) => {
    await installFixture(page);
    let failNextWrite = false;
    const writes: { body: unknown; at: number }[] = [];
    await page.route('**/api/voice-reading/progress**', async (route) => {
      if (route.request().method() === 'GET') return route.fallback();
      if (!failNextWrite && writes.length === 0) return route.fallback();
      writes.push({ body: route.request().postDataJSON(), at: Date.now() });
      if (failNextWrite) {
        failNextWrite = false;
        return route.fulfill({
          status: 503,
          headers: { 'retry-after': '2' },
          contentType: 'application/json',
          body: JSON.stringify({ detail: { error_code: 'progress_store_busy', message: 'store busy' } }),
        });
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const audio = page.locator('audio[data-active="true"]');
    await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime)).toBeGreaterThan(0.8);
    failNextWrite = true;
    await page.getByRole('button', { name: '暂停朗读' }).click();
    await expect(page.getByRole('button', { name: '播放朗读' })).toBeVisible();
    await expect.poll(() => writes.length, { timeout: 8_000 }).toBe(2);
    expect(writes[1].body).toEqual(writes[0].body);
    expect(writes[1].at - writes[0].at).toBeGreaterThanOrEqual(1_800);
    expect(writes[1].body).toMatchObject({ paragraph_index: 0, completed: false });
    expect((writes[1].body as { position_ms: number }).position_ms).toBeGreaterThan(500);
    expect(await audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(true);
    await expect(page.getByText('高质量语音暂时不可用，已切换浏览器朗读')).toHaveCount(0);
  });

  test('retries the completed chapter after a gateway 502 without another tap', async ({ page }) => {
    await installFixture(page);
    const writes: { paragraph_index: number; position_ms: number; completed: boolean }[] = [];
    await page.route('**/api/voice-reading/progress**', async route => {
      if (route.request().method() === 'GET') return route.fallback();
      const body = route.request().postDataJSON();
      if (!body.completed && !writes.length) return route.fallback();
      writes.push(body);
      if (writes.length === 1) {
        return route.fulfill({ status: 502, contentType: 'text/html', body: '<h1>Bad Gateway</h1>' });
      }
      return route.fulfill({ json: {} });
    });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const active = page.locator('audio[data-active="true"]');
    await active.evaluate(node => { (node as HTMLAudioElement).currentTime = 11.5; });
    await expect.poll(() => writes.length, { timeout: 8_000 }).toBe(2);
    expect(writes[0]).toMatchObject({ paragraph_index: 2, position_ms: 4000, completed: true });
    expect(writes[1]).toEqual(writes[0]);
    await expect(page.getByRole('dialog', { name: '你的选择' })).toBeVisible();
  });

  test('thin seek track keeps its touch area and chapter-wide keyboard controls', async ({ page, isMobile }) => {
    const fixture = await installFixture(page);
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    await page.getByRole('button', { name: '暂停朗读', exact: true }).click();
    const controls = page.getByRole('group', { name: '朗读控制' });
    const slider = controls.getByRole('slider', { name: '朗读进度' });
    await expect(slider).toBeEnabled();
    await expect(controls.locator('.reader-track')).toHaveCSS('height', '3px');
    await expect(controls.getByRole('combobox', { name: '语速' })).toBeVisible();
    await expect(controls.getByRole('button', { name: '从头朗读' })).toBeVisible();
    await expect(controls.getByRole('button', { name: '朗读设置' })).toBeVisible();
    expect(await controls.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    await slider.scrollIntoViewIfNeeded();
    const box = await slider.boundingBox();
    expect(box!.height).toBeGreaterThanOrEqual(44);
    const position = { x: box!.width / 2, y: box!.height / 2 };
    if (isMobile) await slider.tap({ position });
    else await slider.click({ position });
    await expect.poll(async () => Math.abs(Number(await slider.inputValue()) - 6000)).toBeLessThan(150);
    await expect(page.getByText('第 2 段', { exact: true })).toBeVisible();
    await slider.press('ArrowLeft');
    await expect.poll(async () => Math.abs(Number(await slider.inputValue()) - 1000)).toBeLessThan(150);
    await expect(page.getByText('第 1 段', { exact: true })).toBeVisible();
    await slider.press('ArrowRight');
    await expect(page.getByText('第 2 段', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: '播放朗读', exact: true })).toBeVisible();
    expect(fixture.choiceRequests).toBe(0);
  });

  test('autoplays generated WAV audio through the Range-aware fixture', async ({ page }) => {
    const fixture = await installFixture(page);
    await page.goto(`/play?gameId=${GAME_ID}`);

    await expect(page.getByRole('heading', { name: '听故事' })).toBeVisible();
    await expectRealPlayback(page);
    await expect.poll(() => fixture.audioRequests.length).toBeGreaterThan(0);
    // A small WAV can arrive in one 200 response. Request its RIFF signature
    // explicitly so the partial-response check is independent of buffering.
    const prefix = await page.locator('audio[data-active="true"]').evaluate(async element => {
      const response = await fetch((element as HTMLAudioElement).currentSrc, {
        headers: { Range: 'bytes=0-3' },
      });
      return {
        status: response.status,
        contentRange: response.headers.get('content-range'),
        signature: await response.text(),
      };
    });
    expect(prefix).toEqual({
      status: 206,
      contentRange: `bytes 0-3/${createPlayableWav().length}`,
      signature: 'RIFF',
    });
    expect(fixture.rangeRequests).toContain('bytes=0-3');
    expect(new Set(fixture.audioRequests)).toEqual(new Set([FIXTURE_AUDIO_PATH]));

    const audio = page.locator('audio[data-active="true"]');
    await audio.evaluate((element) => {
      const media = element as HTMLAudioElement;
      media.dataset.continuityToken = 'same-chapter-node';
      media.currentTime = 4.05;
    });
    await expect(page.getByText('第 2 段', { exact: true })).toBeVisible();
    await expect(audio).toHaveAttribute('data-continuity-token', 'same-chapter-node');
    await expect(audio).toHaveAttribute('src', FIXTURE_AUDIO_PATH);
    await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
      .toBeGreaterThan(4.05);
    expect(new Set(fixture.audioRequests)).toEqual(new Set([FIXTURE_AUDIO_PATH]));
  });

  test('audio fixture serves exact byte ranges and rejects unsatisfiable ranges', async ({ page }) => {
    const fixture = await installFixture(page);
    await page.goto(`/play?gameId=${GAME_ID}`);
    // Check the browser fixture explicitly, independent of native autoplay or
    // media-loader request strategy. This is not a production endpoint test:
    // tests/test_tts_audio_transport.py owns the real HTTP Range contract.
    const result = await page.evaluate(async (path) => {
      const partial = await fetch(path, { headers: { Range: 'bytes=0-43' } });
      const bytes = Array.from(new Uint8Array(await partial.arrayBuffer()));
      const invalid = await fetch(path, { headers: { Range: 'bytes=999999-' } });
      return {
        status: partial.status,
        range: partial.headers.get('content-range'),
        accepts: partial.headers.get('accept-ranges'),
        length: partial.headers.get('content-length'),
        bytes,
        invalidStatus: invalid.status,
        invalidRange: invalid.headers.get('content-range'),
      };
    }, FIXTURE_AUDIO_PATH);
    const wav = createPlayableWav();
    expect(result).toEqual({
      status: 206, range: `bytes 0-43/${wav.length}`, accepts: 'bytes', length: '44',
      bytes: Array.from(wav.subarray(0, 44)),
      invalidStatus: 416, invalidRange: `bytes */${wav.length}`,
    });
    expect(fixture.rangeRequests).toEqual(expect.arrayContaining(['bytes=0-43', 'bytes=999999-']));
  });

  test('buffers the next distinct scene and continues on the same buffered element', async ({ page }) => {
    const fixture = await installFixture(page, { separateScenes: 'distinct' });
    observeAudioDiagnostics(page, fixture);
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const active = page.locator('audio[data-active="true"]');
    const next = page.locator('audio[src$="scene-1.wav"]');
    await expect(next).toHaveJSProperty('paused', true);
    await expect.poll(() => next.evaluate(node => (node as HTMLAudioElement).readyState)).toBeGreaterThan(2);
    expect(fixture.audioRequests.some(path => path.endsWith('scene-2.wav'))).toBe(false);
    await next.evaluate(node => {
      const audio = node as HTMLAudioElement;
      audio.dataset.warmed = 'yes';
      const play = audio.play.bind(audio);
      audio.play = () => {
        audio.dataset.plays = String(Number(audio.dataset.plays || 0) + 1);
        return play();
      };
    });
    await active.evaluate(node => { (node as HTMLAudioElement).currentTime = 11.5; });
    await expect(active).toHaveAttribute('data-warmed', 'yes');
    await expectRealPlayback(page);
    await expect(page.getByText('第 2 段', { exact: true })).toBeVisible();
    expect(await active.getAttribute('data-plays')).toBe('1');
    expect(fixture.diagnostics.some(entry => entry.mediaState === 'automatic_recovery')).toBe(false);
  });

  test('keeps word timestamps on the retained recording clock when the chapter arrives paused', async ({ page }) => {
    await installFixture(page, { firstParagraph: LONG_PARAGRAPH });
    let finishChapter!: () => void;
    const ready = new Promise<void>(resolve => { finishChapter = resolve; });
    await page.route('**/api/voice-reading/jobs/777', async route => {
      await ready;
      await route.fallback();
    });
    await page.route('**/api/voice-reading/read', route => route.fulfill({
      json: {
        job_id: 777, status: 'processing', playback_mode: 'audio', provider: 'minimax',
        segments: [{
          paragraph_index: 0, status: 'ready', audio_url: '/api/voice-reading/audio/scene-0.wav',
          start_ms: 0, end_ms: 12000, duration_ms: 12000, media_type: 'audio/wav',
          word_cues: [[100, 0], [8000, 150], [10000, LONG_PARAGRAPH.length - 2]],
        }],
      },
    }));
    await openPausedReader(page);
    const first = page.getByRole('region', { name: '故事正文' }).getByRole('button').first();
    await seekTo(page, 6);
    await expect.poll(() => characterVisible(first, 0)).toBe(true);
    finishChapter();
    // The final cue is 4s long. Keep the paused 12s scene at its 6s word
    // even as the progress bar adopts the chapter's equivalent time of 2s.
    const progress = page.getByRole('slider', { name: '朗读进度' });
    await expect(progress).toHaveValue('2000');
    await expect.poll(() => characterVisible(first, 0)).toBe(true);
    const active = page.locator('audio[data-active="true"]');
    await expect(active).toHaveAttribute('src', /scene-0\.wav$/);
    await active.evaluate(node => { (node as HTMLAudioElement).currentTime = 10.5; });
    await expect(progress).toHaveValue('3500');
    await expect.poll(() => characterVisible(first, LONG_PARAGRAPH.length - 2)).toBe(true);
  });

  test('buffers the correct chapter offset before a retained scene ends', async ({ page }) => {
    await installFixture(page);
    await page.route('**/api/voice-reading/read', route => route.fulfill({
      json: {
        job_id: 777, status: 'processing', playback_mode: 'audio', provider: 'minimax',
        segments: [0, 1, 2].map(paragraph_index => ({
          paragraph_index, status: paragraph_index === 0 ? 'ready' : 'queued',
          audio_url: paragraph_index === 0 ? '/api/voice-reading/audio/scene-0.wav' : null,
          start_ms: 0, end_ms: 12000, duration_ms: 12000, media_type: 'audio/wav',
        })),
      },
    }));
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const active = page.locator('audio[data-active="true"]');
    const chapter = page.locator(`audio[src="${FIXTURE_AUDIO_PATH}"]`);
    await expect.poll(() => chapter.evaluate(node => {
      const audio = node as HTMLAudioElement;
      return audio.paused && !audio.seeking && audio.readyState >= 3 && Math.abs(audio.currentTime - 4) < 0.1;
    })).toBe(true);
    await expect(page.getByText('第 1 段', { exact: true })).toBeVisible();
    await chapter.evaluate(node => { (node as HTMLAudioElement).dataset.warmed = 'yes'; });
    await active.evaluate(node => { (node as HTMLAudioElement).currentTime = 11.5; });
    await expect(active).toHaveAttribute('data-warmed', 'yes');
    await expectRealPlayback(page);
    await expect(page.getByText('第 2 段', { exact: true })).toBeVisible();
    expect(await active.evaluate(node => (node as HTMLAudioElement).currentTime)).toBeGreaterThan(4);
  });

  test('plays consecutive scenes sharing a URL before advancing to the third scene', async ({ page }) => {
    await installFixture(page, { separateScenes: 'repeated' });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const active = page.locator('audio[data-active="true"]');
    await active.evaluate(node => { (node as HTMLAudioElement).currentTime = 11.5; });
    await expect(page.getByText('第 2 段', { exact: true })).toBeVisible();
    await expect(active).toHaveAttribute('src', /scene-0.wav$/);
    await expectRealPlayback(page);
    expect(await active.evaluate(node => (node as HTMLAudioElement).currentTime)).toBeLessThan(5);
    await active.evaluate(node => { (node as HTMLAudioElement).currentTime = 11.5; });
    await expect(active).toHaveAttribute('src', /scene-2.wav$/);
    await expectRealPlayback(page);
  });

  test('silences a second decoder that wakes at a different offset during a stall', async ({ page }) => {
    await installFixture(page, { separateScenes: 'distinct' });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const active = page.locator('audio[data-active=true]');
    const standby = page.locator('audio[src$="scene-1.wav"]');
    await expect(standby).toHaveJSProperty('muted', true);
    await expect.poll(() => standby.evaluate(node => (node as HTMLAudioElement).readyState)).toBeGreaterThan(2);
    // The two URLs serve identical bytes. Simulate an interruption in
    // which the OS also resumes the preloaded decoder at a different cue.
    await active.evaluate(node => {
      (node as HTMLAudioElement).pause();
      node.dispatchEvent(new Event('stalled'));
    });
    await standby.evaluate(async node => {
      const audio = node as HTMLAudioElement;
      audio.currentTime = 4;
      await audio.play().catch(() => undefined);
    });
    await expect(standby).toHaveJSProperty('paused', true);
    await expect(standby).toHaveJSProperty('muted', true);
    await expectRealPlayback(page);
    await expect(page.getByText('第 1 段', { exact: true })).toBeVisible();
    await expect(active).toHaveAttribute('src', /scene-0.wav$/);
    expect(await page.locator('audio').evaluateAll(nodes =>
      nodes.filter(node => node instanceof HTMLAudioElement && !node.muted && !node.paused).length)).toBe(1);
  });

  test('a second tab takes over the same recording without the first tab restarting it', async ({ page }) => {
    await installFixture(page, { progress: { paragraphIndex: 1, positionMs: 500 } });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const old = page.locator('audio[data-active=true]');
    await old.evaluate(node => node.dispatchEvent(new Event('stalled')));
    const second = await page.context().newPage();
    try {
      await installFixture(second, { autoRead: false });
      await second.goto(`/play?gameId=${GAME_ID}`);
      await second.getByRole('button', { name: '播放朗读', exact: true }).click();
      await expectRealPlayback(second);
      await expect(old).toHaveJSProperty('paused', true);
      await expect(old).toHaveJSProperty('muted', true);
      await old.evaluate(node => {
        node.dispatchEvent(new Event('canplay'));
        node.dispatchEvent(new Event('playing'));
      });
      await expect(page.getByText('已暂停', { exact: true }).first()).toBeVisible();
      await expectRealPlayback(second);
      await expect(old).toHaveJSProperty('paused', true);
    } finally {
      await second.close();
    }
  });

  test('resumes a buffered interruption without reloading or tapping the controls', async ({ page }) => {
    const fixture = await installFixture(page);
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    const active = page.locator('audio[data-active="true"]');
    const before = await active.evaluate(node => {
      const audio = node as HTMLAudioElement;
      audio.addEventListener('loadstart', () => { audio.dataset.reloaded = 'yes'; });
      audio.pause();
      return audio.currentTime;
    });
    await expect.poll(() => active.evaluate(node => (node as HTMLAudioElement).currentTime),
      { timeout: 5000 }).toBeGreaterThan(before + 0.1);
    await expectRealPlayback(page);
    expect(await active.getAttribute('data-reloaded')).toBeNull();
    expect(new Set(fixture.audioRequests)).toEqual(new Set([FIXTURE_AUDIO_PATH]));
  });

  test('offers a retry when real playback silently stops advancing', async ({ page }) => {
    const fixture = await installFixture(page);
    observeAudioDiagnostics(page, fixture);
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);

    const activeAudio = page.locator('audio[data-active="true"]');
    const frozenAtMs = await activeAudio.evaluate((element) => {
      const audio = element as HTMLAudioElement;
      Object.defineProperty(audio, 'play', {
        configurable: true,
        value: () => new Promise<void>(() => undefined),
      });
      audio.pause();
      return Date.now();
    });

    const retryButton = page.getByRole('button', { name: '网络不稳定，继续朗读' });
    await expect(page.getByText('网络不稳定，正在重新连接朗读')).toBeVisible({ timeout: STALL_WATCHDOG_MS + 2_000 });
    await expect(retryButton).toHaveCount(0);
    await expect(page.getByRole('button', { name: '暂停朗读', exact: true })).toBeEnabled();
    const recovery = [...fixture.diagnostics]
      .reverse()
      .find((diagnostic) => diagnostic.mediaState === 'automatic_recovery');
    expect(recovery).toBeDefined();
    expect((recovery?.observedAtMs ?? 0) - frozenAtMs).toBeLessThanOrEqual(STALL_WATCHDOG_MS + 1_000);
    await expect(page.getByRole('button', { name: '拆开信封' })).toBeEnabled();

    // A second load must not compete with the first one while it is pending.
    await expect(retryButton).toBeVisible({ timeout: STALL_WATCHDOG_MS + 2_000 });
    await activeAudio.evaluate((element) => {
      Reflect.deleteProperty(element, 'play');
    });
    const resumeAt = await activeAudio.evaluate((element) => (element as HTMLAudioElement).currentTime);
    await retryButton.click();
    await expectRealPlayback(page);
    await expect.poll(() => activeAudio.evaluate((element) => (element as HTMLAudioElement).currentTime))
      .toBeGreaterThan(resumeAt + 0.05);
  });

  test('reloads and resumes after the first real audio request fails', async ({ page }) => {
    const fixture = await installFixture(page, { failFirstAudioRequest: true });
    observeAudioDiagnostics(page, fixture);
    await page.goto(`/play?gameId=${GAME_ID}`);

    await expect.poll(() => routeRequestsForPath(fixture, FIXTURE_AUDIO_PATH).length).toBe(1);
    const errorDiagnostic = await expectErrorWatchdogArmed(fixture, 0, FIXTURE_AUDIO_PATH);
    await page.waitForTimeout(STALL_WATCHDOG_MS - 500);
    expect(routeRequestsForPath(fixture, FIXTURE_AUDIO_PATH)).toHaveLength(1);
    try {
      await expect.poll(
        () => routeRequestsForPath(fixture, FIXTURE_AUDIO_PATH).length,
        { timeout: 5_000 },
      ).toBeGreaterThanOrEqual(2);
    } catch (error) {
      const state = await page.evaluate(() => {
        const audio = document.querySelector<HTMLAudioElement>('audio[data-active]');
        return {
          path: location.pathname,
          hidden: document.hidden,
          player: document.querySelector('.reader-transport')?.textContent,
          mediaError: audio?.error?.code,
          network: audio?.networkState,
          ready: audio?.readyState,
          paused: audio?.paused,
          position: audio?.currentTime,
        };
      });
      console.error('Missing audio retry', JSON.stringify({ state, events: fixture.diagnostics }));
      throw error;
    }
    const secondSourceRequest = routeRequestsForPath(fixture, FIXTURE_AUDIO_PATH)[1];
    if (!secondSourceRequest) throw new Error('Missing second chapter audio request');
    expect(secondSourceRequest.observedAtMs - errorDiagnostic.observedAtMs).toBeGreaterThanOrEqual(7_950);
    // Policy denial requires a trusted tap. Wait for an actual playback
    // outcome so the click cannot inadvertently pause an automatic restart.
    const blocked = page.getByText('语音已就绪，点播放继续朗读', { exact: true });
    const playing = page.getByRole('button', { name: '暂停朗读', exact: true });
    await expect(blocked.or(playing).first()).toBeVisible();
    if (await blocked.isVisible()) {
      await page.getByRole('button', { name: '播放朗读', exact: true }).click();
    }
    await expectRealPlayback(page);
  });

  test('keeps playback in the first viewport on refresh when audible autoplay is denied', async ({ page }) => {
    await installFixture(page, { longStory: true, progress: { paragraphIndex: 1, positionMs: 500 } });
    await installScene(page);
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    await page.addInitScript(() => {
      const play = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = function () {
        if (!this.matches('audio[data-active]')) return play.call(this);
        HTMLMediaElement.prototype.play = play;
        return Promise.reject(new DOMException('Tap to play', 'NotAllowedError'));
      };
    });
    await page.reload();
    await expect(page.locator('[data-reader-image="ready"]')).toBeVisible();
    await expect(page.getByText('语音已就绪，点播放继续朗读')).toBeInViewport({ ratio: 1 });
    const button = page.getByRole('button', { name: '播放朗读', exact: true });
    await expect(button).toBeInViewport({ ratio: 1 });
    await button.click();
    await expectRealPlayback(page);
    await expect(page.getByRole('button', { name: '暂停朗读', exact: true })).toBeInViewport({ ratio: 1 });
    expect(await page.locator('audio[data-active]').evaluate(el => (el as HTMLAudioElement).currentTime)).toBeGreaterThanOrEqual(4.5);
  });

  test('recovers a saved seek that settles at zero when autoplay is blocked', async ({ page }) => {
    const fixture = await installFixture(page, { progress: { paragraphIndex: 1, positionMs: 500 } });
    await page.addInitScript(() => {
      const play = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = function () {
        if (!this.matches('audio[data-active]')) return play.call(this);
        HTMLMediaElement.prototype.play = play;
        return Promise.reject(new DOMException('Tap to play', 'NotAllowedError'));
      };
      // Recreate one dropped first seek on a real audio element. Leave every
      // later attempt to the browser so a corrective seek must actually work.
      document.addEventListener('seeking', (event) => {
        const audio = event.target;
        if (!(audio instanceof HTMLAudioElement) || !audio.matches('audio[data-active]')) return;
        if (audio.dataset.dropped || audio.currentTime < 4) return;
        audio.dataset.dropped = 'true';
        audio.currentTime = 0;
      }, true);
    });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expect(page.getByText('语音已就绪，点播放继续朗读')).toBeVisible();
    const audio = page.locator('audio[data-active="true"]');
    await expect(audio).toHaveAttribute('data-dropped', 'true');
    await expect.poll(() => audio.evaluate(element => {
      const player = element as HTMLAudioElement;
      return player.paused && !player.seeking ? player.currentTime : -1;
    })).toBeCloseTo(4.5, 2);
    await expect(page.getByRole('slider', { name: '朗读进度' })).toHaveValue('4500');
    await page.getByRole('button', { name: '播放朗读', exact: true }).click();
    await expectRealPlayback(page);
    expect(await audio.evaluate(element => (element as HTMLAudioElement).currentTime)).toBeGreaterThan(4.5);
    expect(fixture.choiceRequests).toBe(0);
  });

  test('one tap seeks forward and back and resumes real playback from pause', async ({ page }) => {
    await installFixture(page);
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    await page.getByRole('button', { name: '暂停朗读', exact: true }).click();
    const rows = page.getByRole('region', { name: '故事正文' }).getByRole('button');
    const audio = page.locator('audio[data-active="true"]');
    for (const index of [1, 0]) {
      await rows.nth(index).click();
      await expect(rows.nth(index)).toHaveAttribute('aria-current', 'true');
      await expect.poll(() => audio.evaluate((element, start) => {
        const player = element as HTMLAudioElement;
        return !player.paused && player.currentTime > start + 0.1 && player.currentTime < start + 4;
      }, index * 4)).toBe(true);
      await expectRealPlayback(page);
    }
  });

  test('autoplays the persisted middle paragraph rather than restarting from the first', async ({ page }) => {
    const fixture = await installFixture(page, { progress: { paragraphIndex: 1, positionMs: 0 } });
    await page.goto(`/play?gameId=${GAME_ID}`);
    await expectRealPlayback(page);
    await page.reload();

    // Check the first moving clock before waiting for the label. A restart
    // at zero can reach paragraph two within the label's five-second timeout.
    await expectRealPlayback(page);
    const audio = page.locator('audio[data-active="true"]');
    const position = await audio.evaluate(element => (element as HTMLAudioElement).currentTime);
    expect(position).toBeGreaterThanOrEqual(4);
    expect(position).toBeLessThan(8);
    await expect(audio).toHaveAttribute('src', FIXTURE_AUDIO_PATH);
    await expect(page.getByText('第 2 段', { exact: true })).toBeVisible();
    expect(fixture.audioRequests[0]).toBe(FIXTURE_AUDIO_PATH);
  });

  test('a choice during recovery prevents the old failed audio from being restarted', async ({ page }) => {
    const fixture = await installFixture(page, { failFirstAudioRequest: true });
    observeAudioDiagnostics(page, fixture);
    await page.goto(`/play?gameId=${GAME_ID}`);

    await expect.poll(() => routeRequestsForPath(fixture, FIXTURE_AUDIO_PATH).length).toBe(1);
    await expectErrorWatchdogArmed(fixture, 0, FIXTURE_AUDIO_PATH);
    await page.getByRole('button', { name: '拆开信封' }).click();
    await expect.poll(() => fixture.choiceRequests).toBe(1);
    await expect(page.locator('audio')).toHaveCount(0);
    await page.waitForTimeout(STALL_WATCHDOG_MS + 500);
    expect(routeRequestsForPath(fixture, FIXTURE_AUDIO_PATH)).toHaveLength(1);
    expect(fixture.diagnostics.some((diagnostic) => diagnostic.mediaState === 'automatic_recovery')).toBe(false);
  });

  test('starts at the saved paragraph without a tap when the first play request hangs', async ({ page }) => {
    await installFixture(page, { progress: { paragraphIndex: 1, positionMs: 500 } });
    await page.addInitScript(() => {
      const play = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = function () {
        if (!this.matches('audio[data-active]')) return play.call(this);
        HTMLMediaElement.prototype.play = play;
        this.dataset.pendingStart = 'yes';
        return new Promise<void>(() => {});
      };
    });
    await page.goto(`/play?gameId=${GAME_ID}`);
    const audio = page.locator('audio[data-active="true"]');
    await expect(audio).toHaveAttribute('data-pending-start', 'yes');
    await expect.poll(() => audio.evaluate(node => (node as HTMLAudioElement).currentTime),
      { timeout: 5000 }).toBeGreaterThan(4.6);
    await expectRealPlayback(page);
    await expect(page.getByText('第 2 段', { exact: true })).toBeVisible();
  });
});

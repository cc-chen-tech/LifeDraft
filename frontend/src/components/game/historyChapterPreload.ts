import { api } from "@/lib/api";
import { pollStoryVoiceJob } from "@/lib/storyVoicePolling";
import { splitStoryVoiceParagraphs, storyVoiceTextToHash } from "@/lib/storyVoiceTextHash";
import type { ReadingContext, VoiceReadingJobResponse, VoiceReadingProgress } from "@/lib/types";
import type { StoryAudioSession } from "./StoryAudioBuffer";

export const DEFAULT_VOICE_ID = "female-shaonv";
const LEGACY_VOICE_IDS: Record<string, string> = {
  warm_female: "female-shaonv",
  calm_male: "male-qn-qingse",
  clear_neutral: "female-yujie",
};
const FALLBACK_VOICE_IDS = new Set([
  "female-shaonv", "male-qn-qingse", "female-yujie", "female-chengshu",
]);

export function loadReadingPreferences(gameId: number, signal: AbortSignal) {
  return Promise.all([api.voice_reading.getSettings(signal), api.voice_reading.getCast(gameId, signal)]);
}

// A foreground read and a speculative read must choose the same voice and
// use the same ordered-paragraph progress identity, including cast revisions.
export async function loadReadingInputs(
  gameId: number, text: string, paragraphs: string[], signal: AbortSignal,
  preferences = loadReadingPreferences(gameId, signal),
) {
  const [[settings, cast], hash, layoutHash] = await Promise.all([
    preferences, storyVoiceTextToHash(text), storyVoiceTextToHash(paragraphs),
  ]);
  const catalog = (settings.voice_catalog || []).filter(voice =>
    voice.language === "普通话" || voice.language === "粤语");
  const canonical = LEGACY_VOICE_IDS[settings.selected_voice_color || ""]
    || settings.selected_voice_color || DEFAULT_VOICE_ID;
  const available = catalog.length ? new Set(catalog.map(voice => voice.voice_id)) : FALLBACK_VOICE_IDS;
  const voice = available.has(canonical) ? canonical : DEFAULT_VOICE_ID;
  return { settings, hash, layoutHash, cast, catalog, voice, speed: settings.selected_speed || 1 };
}

export function chapterKey(context: ReadingContext, text: string) {
  return JSON.stringify([context.game_id, context.source_type, context.attempt_id, context.day_index,
    context.week, context.round_number, context.story_date, context.stage, text]);
}

interface ReadingResult {
  progress: VoiceReadingProgress | null;
  job: VoiceReadingJobResponse | null;
}

export interface PreparedReading {
  inputs: Awaited<ReturnType<typeof loadReadingInputs>>;
  reading: Promise<ReadingResult | null>;
  cancel(): void;
}

export interface HistoryChapterPreload {
  key: string;
  claim(): PreparedReading | null;
  takeAudio(src: string): HTMLAudioElement | null;
  cancel(): void;
}

export function preloadHistoryChapter(
  context: ReadingContext, session: StoryAudioSession, host: HTMLElement,
  current: { voice: string; speed: number },
): HistoryChapterPreload {
  const controller = new AbortController();
  const { signal } = controller;
  const polling = new AbortController();
  let loadedInputs: PreparedReading["inputs"] | null = null;
  let player: HTMLAudioElement | null = null;
  let latest: VoiceReadingJobResponse | null = null;
  let position = 0;
  const seek = () => {
    if (player && position > 0 && position < player.duration) player.currentTime = position;
  };

  function silence(event: Event) {
    const audio = event.currentTarget as HTMLAudioElement;
    audio.muted = true;
    audio.pause();
  }

  function detach(audio: HTMLAudioElement) {
    audio.removeEventListener("loadedmetadata", seek);
    audio.removeEventListener("play", silence);
    audio.removeEventListener("playing", silence);
  }

  function releasePlayer() {
    if (!player) return;
    detach(player);
    player.muted = true;
    if (!player.paused) player.pause();
    player.remove();
    player.removeAttribute("src");
    if (player.networkState !== HTMLMediaElement.NETWORK_EMPTY) player.load();
    player = null;
  }

  function cancel() {
    controller.abort();
    polling.abort();
    releasePlayer();
  }

  const paragraphs = splitStoryVoiceParagraphs(context.text);
  const load = async (): Promise<ReadingResult | null> => {
    const inputs = await loadReadingInputs(context.game_id, context.text, paragraphs, signal);
    if (signal.aborted || !session.autoRead || !inputs.settings.auto_read_enabled) return null;
    // Voice and speed are applied before their PATCH finishes. Don't turn an
    // older settings response into a stale recording for the next chapter.
    if (inputs.voice !== current.voice || inputs.speed !== current.speed) return null;
    loadedInputs = inputs;
    const revision = inputs.cast.enabled ? inputs.cast.revision : undefined;
    const suffix = revision == null ? "" : "-cast-" + revision;
    const voice = { voice_id: inputs.voice, speed: inputs.speed };
    let progress: VoiceReadingProgress | null = null;
    try {
      progress = await api.voice_reading.getProgress({
        ...voice, game_id: context.game_id, day_index: context.day_index ?? 0,
        text_hash: inputs.layoutHash + suffix, legacy_text_hash: inputs.hash + suffix,
      }, signal);
    } catch (error) {
      if ((error as { status?: number })?.status !== 404) return null;
    }
    if (signal.aborted || !session.autoRead) return null;
    const request = { context: { ...context, text_hash: inputs.hash },
      ...voice, cast_revision: revision, auto_play: true, force_retry: false };
    // A formal cast read can publish characters and spend a design slot.
    // A cache miss must wait for actual chapter entry before doing either.
    let job: VoiceReadingJobResponse;
    if (inputs.cast.enabled) {
      try {
        job = await api.voice_reading.lookupHistoryCast(request, signal);
      } catch (error) {
        if ((error as { status?: number })?.status === 404) return { progress, job: null };
        throw error;
      }
    } else {
      job = await api.voice_reading.requestReading(request, signal);
    }
    if (signal.aborted) return null;

    const resume = progress && !progress.completed ? progress : null;
    const paragraph = Math.min(resume?.paragraph_index ?? 0, paragraphs.length - 1);
    const update = (snapshot: VoiceReadingJobResponse) => {
      if (polling.signal.aborted) return;
      latest = snapshot;
      const segment = snapshot.segments.find(item => item.paragraph_index === paragraph);
      const src = segment?.audio_url ?? (snapshot.status === "ready" ? snapshot.audio_url : null);
      if (!segment || !src || session.singlePlayer) return;
      // A partially generated chapter may be assembled while we wait. Keep
      // only the player for the source the foreground reader will actually use.
      if (player?.getAttribute("src") === src) return;
      releasePlayer();
      player = session.availableBuffer() ?? document.createElement("audio");
      player.muted = true;
      player.addEventListener("play", silence);
      player.addEventListener("playing", silence);
      player.preload = "auto";
      player.setAttribute("aria-hidden", "true");
      position = ((segment.start_ms ?? 0) + (resume?.position_ms ?? 0)) / 1000;
      player.addEventListener("loadedmetadata", seek);
      host.appendChild(player);
      player.src = src;
    };
    update(job);
    // A request may still be synthesizing at the boundary. Transfer its last
    // snapshot and let the visible reader take over polling, without a second POST.
    void pollStoryVoiceJob(job, polling.signal, update, () => {}, () => false, { gameId: context.game_id })
      .catch(() => { /* The foreground reader can resume the same job. */ });
    return { progress, job };
  };
  const pending = load().catch(() => {
    loadedInputs = null;
    return null;
  });

  async function finishReading(): Promise<ReadingResult | null> {
    // A wedged speculative request must not block the visible player. Let a
    // recent request finish, then fall back even if the fetch ignores abort.
    const result = await new Promise<ReadingResult | null>(resolve => {
      const timer = setTimeout(() => { cancel(); resolve(null); }, 1_500);
      void pending.then(value => { clearTimeout(timer); resolve(value); });
    });
    if (!result || signal.aborted) return null;
    const job = latest ?? result.job;
    // A failed chapter assembly can still have fully playable scene files.
    // Otherwise the foreground POST requeues missing scenes.
    if (job?.status === "failed") {
      const playable = new Set(job.segments.filter(s => s.audio_url).map(s => s.paragraph_index));
      if (!paragraphs.every((_, index) => playable.has(index))) {
        releasePlayer();
        return { progress: result.progress, job: null };
      }
    }
    return { progress: result.progress, job };
  }

  return {
    key: chapterKey(context, context.text),
    claim() {
      polling.abort();
      if (!loadedInputs || signal.aborted) return null;
      return { inputs: loadedInputs, reading: finishReading(), cancel };
    },
    takeAudio(src: string) {
      if (!player || player.error || player.getAttribute("src") !== src) {
        releasePlayer();
        return null;
      }
      const prepared = player;
      detach(prepared);
      player = null;
      return prepared;
    },
    cancel,
  };
}

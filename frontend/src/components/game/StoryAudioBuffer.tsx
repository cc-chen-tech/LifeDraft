"use client";

import { useEffectEvent, useLayoutEffect, useRef, type RefObject } from "react";
import { loadReadingPreferences, type HistoryChapterPreload } from "./historyChapterPreload";

// Keep play() inside the tap. Some media implementations return nothing or
// throw synchronously, both of which must be safe for a best-effort warmup.
export function playStoryAudio(audio: HTMLAudioElement): Promise<void> {
  try {
    return Promise.resolve(audio.play());
  } catch (error) {
    return Promise.reject(error);
  }
}

// 10 ms of silence (8 kHz mono PCM). A tap on a source-less element
// cannot establish playback permission in some media implementations.
const SILENCE = "data:audio/wav;base64,UklGRnQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YVAAAACAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgA==";

function prepareBuffer() {
  const audio = document.createElement("audio");
  try {
    audio.src = SILENCE;
    void playStoryAudio(audio).catch(() => {});
    // Cancel within the gesture. Never use story audio for this step.
    audio.removeAttribute("src");
    audio.load();
  } catch {
    // A failed warm-up must never prevent a choice or chapter navigation.
  }
  return audio;
}

// WebKit can grant playback to a particular element. Keep the current and
// lookahead buffers for this game across asynchronous, keyed chapter swaps.
// Standalone buffers can be unscoped. The reader only adopts a session
// whose gameId matches the current save.
export function createStoryAudioSession(gameId?: number) {
  let buffers: HTMLAudioElement[] = [];
  let needsGesture = false;
  let lastPlaying: HTMLAudioElement | null = null;
  let singlePlayerOnly = false;
  let autoRead = true;
  let revision = 0;
  let savedRevision = 0;
  let latestSave: Promise<boolean> | null = null;
  let nextChapter: HistoryChapterPreload | null = null;

  function beginSettingsRead() {
    // An older GET may arrive even after the PATCH has completed.
    const atStart = savedRevision;
    return (saved: boolean) => {
      if (atStart === revision) autoRead = saved;
      return autoRead;
    };
  }

  function readInputs(id: number) {
    const controller = new AbortController();
    const restoreAutoRead = beginSettingsRead();
    const result = loadReadingPreferences(id, controller.signal);
    return { controller, restoreAutoRead, result };
  }
  let pending: { date: string; started: number; inputs: ReturnType<typeof readInputs> } | null = null;

  function prepareBuffers(current: HTMLAudioElement | null, lookahead: boolean) {
    needsGesture = true;
    if (current && !buffers.includes(current)) buffers = [current];
    if (!buffers.length) buffers.push(prepareBuffer());
    if (lookahead && !singlePlayerOnly && buffers.length < 2) buffers.push(prepareBuffer());
  }
  return {
    gameId,
    // Only an actual forward navigation hands the preload to the new mount.
    handOff(next: HistoryChapterPreload | null) {
      nextChapter?.cancel();
      nextChapter = next;
    },
    takeChapter(key: string) {
      const incoming = nextChapter;
      nextChapter = null;
      if (incoming?.key === key && autoRead) return incoming;
      incoming?.cancel();
      return null;
    },
    get autoRead() {
      return autoRead;
    },
    get latestSave() {
      return latestSave;
    },
    beginSettingsRead,
    warmInputs(date: string) {
      if (!gameId) return;
      const inputs = readInputs(gameId);
      pending?.inputs.controller.abort();
      pending = { date, started: Date.now(), inputs };
      // A failed speculative read should not poison the mounted reader.
      void inputs.result.catch(() => {
        if (pending?.inputs === inputs) pending = null;
      });
      return () => {
        if (pending?.inputs !== inputs) return;
        pending = null;
        inputs.controller.abort();
      };
    },
    takeInputs(date?: string | null) {
      // Only one reader can own this request. Long generations should see
      // fresh preferences, as should reloads, history and revised editions.
      if (pending && pending.date === date && Date.now() - pending.started < 10_000) {
        const { inputs } = pending;
        pending = null;
        return inputs;
      }
      return null;
    },
    saveAutoRead(enabled: boolean, save: () => Promise<unknown>) {
      autoRead = enabled;
      const version = ++revision;
      // Keep fast toggles in order, including across keyed chapter mounts.
      const write = () => save().then(
        () => { savedRevision = version; return true; },
        () => false,
      );
      latestSave = latestSave ? latestSave.then(write) : write();
      return latestSave;
    },
    prepare(
      intent: "autoplay" | "manual" = "autoplay",
      current: HTMLAudioElement | null = null,
      lookahead = true,
    ) {
      if (intent === "manual") {
        // Play may have been pressed on the original, unprepared element.
        if (current && current === lastPlaying) return;
        prepareBuffers(current, lookahead);
        return;
      }
      if (!autoRead) return;
      if (!lastPlaying || (needsGesture && buffers.length === 1)) {
        prepareBuffers(lastPlaying, true);
      }
    },
    playing(audio: HTMLAudioElement) {
      lastPlaying = audio;
    },
    retainLastPlayer() {
      // A reader who skipped a silent chapter has not granted playback to
      // its mounted element. Never prefer that element over a prepared one.
      if (!needsGesture && lastPlaying) buffers = [lastPlaying];
    },
    recoverDeniedPlay(audio: HTMLAudioElement) {
      needsGesture = true;
      // A browser may only authorize a player that had a real source during
      // the tap. Try that player once, then stay on it for subsequent scenes.
      if (lastPlaying && lastPlaying !== audio && !lastPlaying.isConnected) {
        buffers = [lastPlaying];
        singlePlayerOnly = true;
        return true;
      }
      buffers = [];
      lastPlaying = null;
      return false;
    },
    get singlePlayer() {
      return needsGesture && buffers.length < 2;
    },
    availableBuffer() {
      return buffers.find(audio => !audio.parentNode);
    },
  };
}

export type StoryAudioSession = ReturnType<typeof createStoryAudioSession>;

const events = [
  "loadedmetadata", "seeking", "seeked", "canplay", "play", "playing", "progress",
  "waiting", "stalled", "ended", "timeupdate", "error",
] as const;

type BufferProps = {
  session: StoryAudioSession;
  prepared?: HistoryChapterPreload | null;
  src: string;
  activeRef?: RefObject<HTMLAudioElement | null>;
  on: Partial<Record<typeof events[number], (audio: HTMLAudioElement) => void>>;
};

// The URL is the React key. Promoting a preloaded buffer only changes its
// handlers and active ref. It must not reload the private, no-store URL.
export function StoryAudioBuffer({ session, prepared, src, activeRef, on }: BufferProps) {
  const host = useRef<HTMLSpanElement>(null);
  const element = useRef<HTMLAudioElement | null>(null);
  const dispatch = useEffectEvent((event: Event) => {
    const audio = event.currentTarget as HTMLAudioElement;
    // A preloader can resume after a device interruption. Only a deliberate
    // play on the current element may open its audio output.
    if ((event.type === "play" || event.type === "playing") && (audio.muted || activeRef?.current !== audio)) {
      audio.muted = true;
      audio.pause();
      return;
    }
    on[event.type as typeof events[number]]?.(audio);
  });

  useLayoutEffect(() => {
    const warmed = prepared?.takeAudio(src);
    const audio = warmed ?? session.availableBuffer() ?? document.createElement("audio");
    element.current = audio;
    audio.muted = true;
    audio.preload = "auto";
    audio.setAttribute("aria-hidden", "true");
    const listen = (event: Event) => dispatch(event);
    for (const type of events) audio.addEventListener(type, listen);
    host.current!.appendChild(audio);
    if (!warmed) audio.src = src;
    return () => {
      for (const type of events) audio.removeEventListener(type, listen);
      audio.muted = true;
      if (!audio.paused) audio.pause();
      audio.remove();
      element.current = null;
      audio.removeAttribute("src");
      // Even an initially unprepared player can be retained after a tap.
      if (audio.networkState !== HTMLMediaElement.NETWORK_EMPTY) audio.load();
    };
  }, [session, src, prepared]);

  useLayoutEffect(() => {
    const audio = element.current;
    if (!activeRef || !audio) return;
    activeRef.current = audio;
    audio.dataset.active = "true";
    return () => {
      audio.muted = true;
      delete audio.dataset.active;
      if (activeRef.current === audio) activeRef.current = null;
    };
  }, [activeRef, session, src, prepared]);

  return <span hidden ref={host} />;
}

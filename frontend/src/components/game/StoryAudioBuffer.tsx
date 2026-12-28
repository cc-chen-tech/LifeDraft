"use client";

import { useEffectEvent, useLayoutEffect, useRef, type RefObject } from "react";

// Invoke play inside the original tap, even when a media implementation
// returns void or throws synchronously. Callers can handle one result shape.
export async function requestStoryPlayback(audio: HTMLAudioElement) {
  await audio.play();
}

function prepareBuffer() {
  // Start inside the tap, before a URL exists. Reset the source-less request
  // so nothing can play before preferences are known. load() normally rejects
  // the pending play() with AbortError.
  const audio = document.createElement("audio");
  void requestStoryPlayback(audio).catch(() => {});
  try {
    audio.load();
  } catch {
    // A failed warm-up must never prevent a choice or chapter navigation.
  }
  return audio;
}

// WebKit can grant playback to a particular element. Keep the current and
// lookahead buffers for this game across asynchronous, keyed chapter swaps.
export function createStoryAudioSession(gameId: number) {
  let buffers: HTMLAudioElement[] = [];
  let needsGesture = false;
  let lastPlaying: HTMLAudioElement | null = null;
  let singlePlayerOnly = false;
  let autoRead = true;
  let revision = 0;
  let savedRevision = 0;
  let latestSave: Promise<boolean> | null = null;

  function prepareBuffers(current: HTMLAudioElement | null, lookahead: boolean) {
    needsGesture = true;
    if (current && !buffers.includes(current)) buffers = [current];
    if (!buffers.length) buffers.push(prepareBuffer());
    if (lookahead && !singlePlayerOnly && buffers.length < 2) buffers.push(prepareBuffer());
  }
  return {
    gameId,
    get autoRead() {
      return autoRead;
    },
    get latestSave() {
      return latestSave;
    },
    beginSettingsRead() {
      // An older GET may arrive even after the PATCH has completed.
      const atStart = savedRevision;
      return (saved: boolean) => {
        if (atStart === revision) autoRead = saved;
        return autoRead;
      };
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
    prepare() {
      if (!autoRead) return;
      if (!lastPlaying || (needsGesture && buffers.length === 1)) {
        prepareBuffers(lastPlaying, true);
      }
    },
    prepareManualPlay(current: HTMLAudioElement | null, lookahead: boolean) {
      // The reader may have pressed Play on the original, unprepared element.
      if (current && current === lastPlaying) return;
      prepareBuffers(current, lookahead);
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
  "loadedmetadata", "seeking", "seeked", "canplay", "playing", "progress",
  "waiting", "stalled", "ended", "timeupdate", "error",
] as const;

type BufferProps = {
  session: StoryAudioSession;
  src: string;
  activeRef?: RefObject<HTMLAudioElement | null>;
  on: Partial<Record<typeof events[number], (audio: HTMLAudioElement) => void>>;
};

// The URL is the React key. Promoting a preloaded buffer only changes its
// handlers and active ref. It must not reload the private, no-store URL.
export function StoryAudioBuffer({ session, src, activeRef, on }: BufferProps) {
  const host = useRef<HTMLSpanElement>(null);
  const element = useRef<HTMLAudioElement | null>(null);
  const dispatch = useEffectEvent((event: Event) => {
    on[event.type as typeof events[number]]?.(event.currentTarget as HTMLAudioElement);
  });

  useLayoutEffect(() => {
    const audio = session.availableBuffer() ?? document.createElement("audio");
    element.current = audio;
    audio.preload = "auto";
    audio.setAttribute("aria-hidden", "true");
    const listen = (event: Event) => dispatch(event);
    for (const type of events) audio.addEventListener(type, listen);
    host.current!.appendChild(audio);
    audio.src = src;
    return () => {
      for (const type of events) audio.removeEventListener(type, listen);
      audio.remove();
      element.current = null;
      audio.removeAttribute("src");
      // Even an initially unprepared player can be retained after a tap.
      if (audio.networkState !== HTMLMediaElement.NETWORK_EMPTY) audio.load();
    };
  }, [session, src]);

  useLayoutEffect(() => {
    const audio = element.current;
    if (!activeRef || !audio) return;
    activeRef.current = audio;
    audio.dataset.active = "true";
    return () => {
      delete audio.dataset.active;
      if (activeRef.current === audio) activeRef.current = null;
    };
  }, [activeRef, session, src]);

  return <span hidden ref={host} />;
}

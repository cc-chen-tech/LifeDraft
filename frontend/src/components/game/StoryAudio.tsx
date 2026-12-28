"use client";

import { useEffectEvent, useLayoutEffect, useRef, type RefObject } from "react";
import { api } from "@/lib/api";

function preparePlayer() {
  // Ask during the click, before the new URL exists. No old source or
  // placeholder audio can play. pause() will normally reject this request
  // with AbortError. Real playback still handles a policy denial separately.
  const audio = document.createElement("audio");
  void audio.play().catch(() => {});
  audio.pause();
  return audio;
}

// The browser can grant playback to a particular element. Keep it local to
// this game page, even while the transition replaces the entire reader.
export function createStoryAudioSession(gameId: number) {
  let players: HTMLAudioElement[] = [];
  let needsGesture = false;
  let lastPlaying: HTMLAudioElement | null = null;
  let singlePlayerOnly = false;
  let autoRead = true;
  let latestSave: Promise<boolean> | null = null;
  let confirmedSave: Promise<boolean> | null = null;
  function preparePlayers(current: HTMLAudioElement | null, buffer: boolean) {
    // A user can start a single-file chapter manually without a prior denial.
    // This element may still be the only one allowed to play on the next day.
    needsGesture = true;
    if (!current || !players.includes(current)) players = [current ?? preparePlayer()];
    if (buffer && !singlePlayerOnly && players.length < 2) players.push(preparePlayer());
  }
  return {
    gameId,
    get autoRead() {
      return autoRead;
    },
    get latestSave() {
      return latestSave;
    },
    startSettingsRead() {
      // Only a read started after the latest write succeeded can supersede it.
      const savedAtStart = confirmedSave;
      return (serverValue: boolean) => {
        if (latestSave === savedAtStart) autoRead = serverValue;
        return autoRead;
      };
    },
    setAutoRead(enabled: boolean) {
      // A new chapter can read settings before this PATCH reaches the server.
      // Keep the latest choice across the transition and serialize quick taps.
      autoRead = enabled;
      const save = () => api.voice_reading.updateSettings({ auto_read_enabled: enabled })
        .then(() => true, () => false);
      const saved = latestSave ? latestSave.then(save) : save();
      latestSave = saved;
      void saved.then(success => { if (success) confirmedSave = saved; });
      return saved;
    },
    acquire() {
      return players.find(audio => !audio.isConnected) ?? document.createElement("audio");
    },
    prepareManualPlay(current: HTMLAudioElement | null, buffer: boolean) {
      // Resume an already working player without disturbing its preload.
      if (current && current === lastPlaying) return;
      preparePlayers(current, buffer);
    },
    prepareNextChapter() {
      // Called synchronously by both chapter controls and the history drawer.
      // If settings are pending this only prepares empty, silent elements.
      if (!autoRead) return;
      if (!lastPlaying || (needsGesture && players.length === 1)) preparePlayers(lastPlaying, true);
    },
    playing(audio: HTMLAudioElement) {
      lastPlaying = audio;
    },
    retain(audio: HTMLAudioElement) {
      if (!needsGesture) players = [audio];
    },
    recoverDeniedPlay(audio: HTMLAudioElement) {
      needsGesture = true;
      // Some browsers won't authorize an empty standby element. Try the one
      // that actually played, once, then keep using only that player.
      if (lastPlaying && lastPlaying !== audio && !lastPlaying.isConnected) {
        players = [lastPlaying];
        singlePlayerOnly = true;
        return true;
      }
      players = [audio];
      lastPlaying = null;
      return false;
    },
    get singlePlayer() {
      return needsGesture && players.length === 1;
    },
  };
}

export type StoryAudioSession = ReturnType<typeof createStoryAudioSession>;

const mediaEvents = [
  "loadedmetadata", "error", "seeked", "canplay", "playing",
  "progress", "waiting", "stalled", "ended", "timeupdate",
] as const;
type MediaEvent = typeof mediaEvents[number];
type MediaHandler = (audio: HTMLAudioElement, source: string) => void;

interface StoryAudioProps {
  session: StoryAudioSession;
  source: string;
  activeRef?: RefObject<HTMLAudioElement | null>;
  handlers: Partial<Record<MediaEvent, MediaHandler>>;
}

// React owns the slot. The session owns the media element so we can change
// chapters without losing a successful tap or keeping old handlers alive.
export function StoryAudio({ session, source, activeRef, handlers }: StoryAudioProps) {
  const slot = useRef<HTMLSpanElement>(null);
  const dispatch = useEffectEvent((event: Event) => {
    handlers[event.type as MediaEvent]?.(event.currentTarget as HTMLAudioElement, source);
  });
  useLayoutEffect(() => {
    const audio = session.acquire();
    slot.current!.appendChild(audio);
    for (const name of mediaEvents) audio.addEventListener(name, dispatch);
    audio.preload = "auto";
    audio.src = source;
    return () => {
      for (const name of mediaEvents) audio.removeEventListener(name, dispatch);
      audio.remove();
      audio.removeAttribute("src");
      // Release any previous fetch and queued media events before reuse.
      if (audio.networkState !== HTMLMediaElement.NETWORK_EMPTY) audio.load();
    };
  }, [session, source]);

  // A buffered scene can become active without reloading its URL.
  useLayoutEffect(() => {
    if (!activeRef) return;
    const audio = slot.current!.firstElementChild as HTMLAudioElement;
    activeRef.current = audio;
    audio.dataset.active = "true";
    return () => {
      if (activeRef.current === audio) activeRef.current = null;
      delete audio.dataset.active;
    };
  }, [session, source, activeRef]);
  return <span hidden aria-hidden="true" ref={slot} />;
}

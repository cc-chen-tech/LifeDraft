"use client";

import { useEffectEvent, useLayoutEffect, useRef, type RefObject } from "react";

// Call play *inside* the user gesture, even on players that return void
// or throw synchronously. Keep native promises and their timing intact.
export function requestAudioPlayback(audio: HTMLAudioElement): Promise<void> {
  try {
    return Promise.resolve(audio.play());
  } catch (error) {
    return Promise.reject(error);
  }
}

// WebKit can grant playback to an element, not to every future player in
// the document. Keep the two buffers (current + lookahead) on the play page,
// across asynchronous settings, saved-position reads and keyed chapter swaps.
export function createStoryAudioSession() {
  let buffers: HTMLAudioElement[] | undefined;
  let autoRead = true;
  let revision = 0;
  let savedRevision = 0;
  let writes = Promise.resolve();
  return {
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
      const request = writes.then(save).then(
        () => { savedRevision = version; },
        (error: unknown) => { if (revision === version) throw error; },
      );
      writes = request.catch(() => {});
      return request;
    },
    prepare(intent: "autoplay" | "manual" = "autoplay") {
      if (buffers || (!autoRead && intent === "autoplay")) return;
      buffers = [new Audio(), new Audio()];
      for (const audio of buffers) {
        // Start inside the chapter tap. Reset the source-less request
        // synchronously, so nothing can start before preferences are known.
        // load() normally rejects the pending play() with AbortError.
        void requestAudioPlayback(audio).catch(() => {});
        audio.load();
      }
    },
    availableBuffer() {
      return buffers?.find(audio => !audio.parentNode);
    },
  };
}

export type StoryAudioSession = ReturnType<typeof createStoryAudioSession>;

const events = [
  "loadedmetadata", "seeking", "seeked", "canplay", "playing", "progress",
  "waiting", "stalled", "ended", "timeupdate", "error",
] as const;

type BufferProps = {
  session?: StoryAudioSession;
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
    const prepared = session?.availableBuffer();
    const audio = prepared ?? document.createElement("audio");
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
      if (prepared) {
        audio.removeAttribute("src");
        audio.load();
      }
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

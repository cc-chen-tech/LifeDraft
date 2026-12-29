"use client";

import { useCallback, useEffectEvent, useLayoutEffect, useRef } from "react";

const channelName = "story2:voice-focus";
type Claim = { at: number; sender: string };

// The most recent audible player owns narration, including across tabs.
// Share only ordering information, never a save identifier or media URL.
export function useStoryAudioFocus(onYield: () => void) {
  const yieldFocus = useEffectEvent(onYield);
  const claim = useRef<(() => void) | null>(null);
  useLayoutEffect(() => {
    let channel: BroadcastChannel | undefined;
    try {
      if (typeof BroadcastChannel !== "undefined") channel = new BroadcastChannel(channelName);
    } catch { /* Some browsers disable cross-tab messaging. */ }
    const sender = Math.random().toString(36).slice(2);
    let latest: Claim | undefined;
    const receive = (next: Claim) => {
      if (!Number.isFinite(next?.at) || typeof next?.sender !== "string" || next.sender === sender) return;
      if (latest && (next.at < latest.at || (next.at === latest.at && next.sender <= latest.sender))) return;
      latest = next;
      yieldFocus();
    };
    const local = (event: Event) => receive((event as CustomEvent<Claim>).detail);
    const leave = () => yieldFocus();
    if (channel) channel.onmessage = event => receive(event.data);
    window.addEventListener(channelName, local);
    window.addEventListener("pagehide", leave);
    claim.current = () => {
      const next = { at: Math.max(Date.now(), (latest?.at ?? 0) + 1), sender };
      latest = next;
      window.dispatchEvent(new CustomEvent(channelName, { detail: next }));
      channel?.postMessage(next);
    };
    return () => {
      claim.current = null;
      channel?.close();
      window.removeEventListener(channelName, local);
      window.removeEventListener("pagehide", leave);
    };
  }, []);
  return useCallback(() => claim.current?.(), []);
}

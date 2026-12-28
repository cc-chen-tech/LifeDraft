"use client";

import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";

interface Props {
  id: string;
  paragraphs: string[];
  active: number;
  paragraphProgress: number;
  open: boolean;
  onListen: (index: number) => void;
  onReadingEnd?: () => void;
}

export function StoryReadingPane({ id, paragraphs, active, paragraphProgress, open, onListen, onReadingEnd }: Props) {
  const pane = useRef<HTMLElement>(null);
  const playing = useRef<HTMLButtonElement>(null);
  const [browsing, setBrowsing] = useState(false);
  const [atEnd, setAtEnd] = useState(false);
  const touchStartY = useRef(0);

  function checkEnd(element: HTMLElement) {
    // Touch scrolling can settle a few CSS pixels short of the exact bottom.
    const remaining = element.scrollHeight - element.clientHeight - element.scrollTop;
    setAtEnd(remaining <= 4);
  }

  const notifyEnd = useEffectEvent(() => onReadingEnd?.());
  const canReveal = open && browsing && atEnd && !!onReadingEnd;
  useEffect(() => {
    if (!canReveal) return;
    const timer = window.setTimeout(notifyEnd, 350);
    return () => window.clearTimeout(timer);
  }, [canReveal]);

  useLayoutEffect(() => {
    if (!open || browsing || !playing.current || !pane.current) return;
    const box = pane.current.getBoundingClientRect();
    // Clear the mobile dock once when entering a long paragraph. Subsequent
    // playback updates should only scroll the text, never pull the page back.
    if (playing.current.getBoundingClientRect().height > box.height && box.top >= 0 && box.top < window.innerHeight) {
      pane.current.scrollIntoView({ block: "nearest" });
    }
  }, [active, browsing, open]);

  useLayoutEffect(() => {
    if (!open || browsing || !playing.current || !pane.current) return;
    const box = pane.current.getBoundingClientRect();
    const row = playing.current.getBoundingClientRect();
    if (row.top >= box.top && row.bottom <= box.bottom) return;

    // Estimate the spoken line from the paragraph clock. Move in whole lines
    // so the text stays still between lines, and stop at the last screenful.
    let offset = 0;
    if (row.height > box.height) {
      const lineHeight = parseFloat(getComputedStyle(playing.current).lineHeight) || 1;
      const centered = row.height * paragraphProgress - box.height / 2;
      offset = Math.max(0, Math.min(row.height - box.height, Math.round(centered / lineHeight) * lineHeight));
    }
    const delta = row.top - box.top + offset;
    if (Math.abs(delta) >= 1) pane.current.scrollTo?.({ top: pane.current.scrollTop + delta });
  }, [active, browsing, open, paragraphProgress]);

  function follow(target: HTMLButtonElement | null) {
    target?.focus({ preventScroll: true });
    setBrowsing(false);
    setAtEnd(false);
  }

  return <>
    <section ref={pane} id={id} hidden={!open} aria-label="故事正文" className="reader-passages" tabIndex={0}
      onWheel={event => {
        setBrowsing(true);
        if (event.deltaY > 0) checkEnd(event.currentTarget);
      }}
      onTouchStart={event => { touchStartY.current = event.touches[0].clientY; }}
      onTouchMove={event => {
        setBrowsing(true);
        if (event.touches[0].clientY < touchStartY.current) checkEnd(event.currentTarget);
      }}
      onScroll={event => {
        if (browsing) checkEnd(event.currentTarget);
      }}
      onPointerDown={event => { if (event.target === pane.current) setBrowsing(true); }}
      onKeyDown={event => {
        if (["ArrowDown", "ArrowUp", "PageDown", "PageUp", "Home", "End", "Tab", " "].includes(event.key)) setBrowsing(true);
        if (["ArrowDown", "PageDown", "End"].includes(event.key)) checkEnd(event.currentTarget);
      }}>
      {paragraphs.map((paragraph, index) => (
        <button type="button" key={index} ref={index === active ? playing : undefined}
          aria-current={index === active ? "true" : undefined} title={`从第 ${index + 1} 段开始朗读`}
          onClick={event => {
            onListen(index);
            follow(event.currentTarget);
          }}>{paragraph}</button>
      ))}
    </section>
    {open && browsing && <div className="flex items-center justify-end gap-3">
      <Button type="button" variant="quiet" size="touch" onClick={() => follow(playing.current)}>回到正在朗读</Button>
    </div>}
  </>;
}

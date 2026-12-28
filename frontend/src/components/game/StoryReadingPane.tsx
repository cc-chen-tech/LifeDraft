"use client";

import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";

interface Props {
  id: string;
  paragraphs: string[];
  active: number;
  characterIndex: number;
  playback: "playing" | "paused" | "idle";
  open: boolean;
  onListen: (index: number) => void;
  onReadingEnd?: () => void;
}

export function StoryReadingPane({
  id, paragraphs, active, characterIndex, playback, open, onListen, onReadingEnd,
}: Props) {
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

  const followLine = useEffectEvent(() => {
    const container = pane.current;
    const row = playing.current;
    if (!open || browsing || !container || !row || container.scrollHeight <= container.clientHeight) return;

    // The audio clock gives a position within the paragraph. Locate that
    // character in the actual layout, including wraps and short dialogue lines.
    const text = row.firstChild;
    if (!(text instanceof Text) || !text.length) return;
    const index = Math.max(0, Math.min(text.length - 1, characterIndex));
    const range = document.createRange();
    range.setStart(text, index);
    range.setEnd(text, index + 1);
    const glyph = range.getBoundingClientRect();
    if (!glyph.height) return;

    // Use one grid for the whole transcript. Crossing a paragraph boundary
    // shouldn't move the next paragraph all the way to the top.
    const box = container.getBoundingClientRect();
    const lineHeight = parseFloat(getComputedStyle(row).lineHeight) || glyph.height;
    const visibleLines = box.height / lineHeight;
    const step = lineHeight * (visibleLines >= 8 ? 3 : visibleLines >= 4 ? 2 : 1);
    const center = container.scrollTop + glyph.top - box.top + glyph.height / 2;
    const target = Math.round((center - box.height / 2) / step) * step;
    const top = Math.max(0, Math.min(container.scrollHeight - container.clientHeight, target));
    const distance = top - container.scrollTop;
    if (Math.abs(distance) < 1) return;
    const smooth = playback === "playing" && distance > 0 && distance <= step + 1
      && !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    container.scrollTo({ top, behavior: smooth ? "smooth" : "instant" });
  });

  useLayoutEffect(() => {
    followLine();
  }, [active, browsing, open, characterIndex]);

  const started = playback !== "idle";
  useLayoutEffect(() => {
    const container = pane.current;
    const row = playing.current;
    if (!open || browsing || !container || !row) return;
    const cover = container.parentElement?.querySelector(".reader-cover");
    const transport = container.parentElement?.querySelector(".reader-transport");
    const viewport = window.visualViewport;
    const revealPane = () => {
      // A late illustration may push even the first line below the screen.
      // Leave the page alone before playback or while inspecting the cover.
      if (!started || cover?.querySelector("details[open]")) return;
      const box = container.getBoundingClientRect();
      const readerTop = cover?.getBoundingClientRect().top ?? box.top;
      if (box.top < 0 || readerTop >= window.innerHeight) return;
      // scrollIntoView handles the dock margin differently in Chrome and WebKit.
      const clearance = parseFloat(getComputedStyle(container).scrollMarginBottom) || 0;
      const bottom = (viewport ? viewport.offsetTop + viewport.height : window.innerHeight) - clearance;
      if (box.bottom > bottom) window.scrollBy({ top: Math.ceil(box.bottom - bottom), behavior: "instant" });
    };
    revealPane();
    const observer = new ResizeObserver(() => {
      revealPane();
      followLine();
    });
    observer.observe(container);
    observer.observe(row);
    if (cover) observer.observe(cover);
    if (transport) observer.observe(transport);
    // Returning mid-gesture can leave a native Home or momentum scroll in
    // flight. Recheck once it settles, even if the audio is still paused.
    const settle = () => followLine();
    container.addEventListener("scrollend", settle);
    // The pane can stay at its CSS minimum as the available screen shrinks.
    window.addEventListener("resize", revealPane);
    viewport?.addEventListener("resize", revealPane);
    return () => {
      observer.disconnect();
      container.removeEventListener("scrollend", settle);
      window.removeEventListener("resize", revealPane);
      viewport?.removeEventListener("resize", revealPane);
    };
  }, [active, browsing, open, started]);

  function follow(target: HTMLButtonElement | null) {
    // Only an explicit return may pull the page back up. On an automatic
    // paragraph change the reader may be about to tap a choice below the text.
    const container = pane.current;
    if (container) {
      const transport = container.parentElement?.querySelector(".reader-transport");
      const top = Math.max(window.visualViewport?.offsetTop ?? 0, transport?.getBoundingClientRect().bottom ?? 0);
      const offset = container.getBoundingClientRect().top - top;
      if (offset < 0) window.scrollBy({ top: Math.floor(offset), behavior: "instant" });
    }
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

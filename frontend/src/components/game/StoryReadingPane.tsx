"use client";

import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";

interface Props {
  id: string;
  paragraphs: string[];
  active: number;
  open: boolean;
  onListen: (index: number) => void;
  onReadingEnd?: () => void;
}

export function StoryReadingPane({ id, paragraphs, active, open, onListen, onReadingEnd }: Props) {
  const pane = useRef<HTMLElement>(null);
  const playing = useRef<HTMLButtonElement>(null);
  const selection = useRef<HTMLButtonElement>(null);
  const [browsing, setBrowsing] = useState(false);
  const [selected, setSelected] = useState<number | null>(null);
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
    const row = playing.current.getBoundingClientRect();
    if (row.top < box.top || row.bottom > box.bottom) {
      pane.current.scrollTo?.({ top: pane.current.scrollTop + row.top - box.top });
    }
  }, [active, browsing, open]);

  function follow(target: HTMLButtonElement | null) {
    target?.focus({ preventScroll: true });
    setSelected(null);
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
          aria-current={index === active ? "true" : undefined} aria-pressed={selected === index}
          onClick={event => {
            selection.current = event.currentTarget;
            setSelected(index);
            setBrowsing(true);
          }}>{paragraph}</button>
      ))}
    </section>
    {open && browsing && <div className="flex items-center justify-end gap-3">
      {selected !== null && <Button type="button" variant="quiet" size="touch" className="mr-auto"
        aria-label={`从第 ${selected + 1} 段开始朗读`}
        onClick={() => { onListen(selected); follow(selection.current); }}>从这段听</Button>}
      <Button type="button" variant="quiet" size="touch" onClick={() => follow(playing.current)}>回到正在朗读</Button>
    </div>}
  </>;
}

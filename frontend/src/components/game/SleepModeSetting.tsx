import { useLayoutEffect, useRef } from "react";
import type { SleepDays, SleepMode } from "@/hooks/game/useSleepMode";
import { BinarySettingRow } from "./BinarySettingRow";
import { openMembership } from "@/lib/membership";

const lengths: SleepDays[] = [3, 5, 10];

export function SleepModeSetting({ available, loaded, days, onChange }:
  Pick<SleepMode, "days" | "onChange"> & { available: boolean; loaded: boolean }) {
  const length = useRef<HTMLSelectElement>(null);
  const revealLength = useRef(false);
  useLayoutEffect(() => {
    if (!revealLength.current) return;
    revealLength.current = false;
    length.current?.scrollIntoView?.({ block: "nearest" });
  }, [days]);

  return (
    <>
      <BinarySettingRow
        label="睡眠模式"
        badge={<span className="ml-2 rounded border border-[var(--success-border)] px-1 text-xs text-[var(--success-foreground)]">会员</span>}
        stateLabel={!loaded ? "读取中" : !available ? "会员专享" : undefined}
        description={days || !available
          ? "听完一天，自动选推荐项并朗读下一天"
          : "自动选推荐项，连听 10 天（含今天）"}
        disabled={!loaded || !available}
        className={!available && loaded ? "cursor-default" : undefined}
        checked={days !== null}
        onChange={event => {
          revealLength.current = event.currentTarget.checked;
          onChange(event.currentTarget.checked ? 10 : null);
        }}
      />
      {loaded && !available && (
        <button type="button" className="min-h-11 text-sm text-[var(--warning-foreground)]" onClick={openMembership}>
          查看会员权益与兑换
        </button>
      )}
      {days !== null && (
        <label className="flex min-h-12 items-center justify-between text-sm">
          <span>连听天数<span className="text-xs text-[var(--text-secondary)]">（含今天）</span></span>
          <select ref={length} aria-label="连听天数" value={days} className="min-h-11 scroll-mb-3 bg-transparent"
            onChange={event => {
              const choice = lengths.find(n => n === Number(event.currentTarget.value));
              if (choice) onChange(choice);
            }}>
            {lengths.map(n => <option key={n} value={n}>{n} 天</option>)}
          </select>
        </label>
      )}
    </>
  );
}

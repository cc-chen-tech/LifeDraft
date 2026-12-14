"use client";

import { useState } from "react";
import { ChevronDown, Headphones } from "lucide-react";
import type { components } from "@/types/api-generated";
import type { MiniMaxVoiceOption } from "@/lib/types";
import { cn } from "@/lib/utils";

export type Cast = components["schemas"]["StoryCastResponse"];
export type CastChange = Omit<components["schemas"]["StoryCastUpdate"], "revision">;

interface Props {
  cast: Cast;
  voices: MiniMaxVoiceOption[];
  saving: boolean;
  previewing: string | null;
  onChange: (change: CastChange) => void;
  onPreview: (voice: string, actorId: string) => void;
}

export function StoryCastSettings({ cast, voices, saving, previewing, onChange, onPreview }: Props) {
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  return (
    <fieldset disabled={saving} className="mb-5 min-w-0">
      <legend className="text-sm font-medium text-[var(--text-supporting)]">朗读模式</legend>
      <div className="mt-2 flex rounded-xl bg-black/5 p-1 dark:bg-white/10">
        {[false, true].map(enabled => (
          <button key={String(enabled)} type="button" aria-pressed={cast.enabled === enabled}
            onClick={() => cast.enabled !== enabled && onChange({ enabled })}
            className={cn("min-h-11 flex-1 rounded-lg text-sm", cast.enabled === enabled && "bg-[var(--surface-reading)] font-medium shadow-sm")}>
            {enabled ? "多人配音" : "单人朗读"}
          </button>
        ))}
      </div>
      {cast.enabled && (
        <div className="mt-4">
          <h3 className="text-sm font-medium">人物配音</h3>
          <p className="mt-1 text-xs leading-5 text-[var(--text-secondary)]">
            新人物首次开口时自动选声。更换后，本故事的历史章节也会使用新声音。
          </p>
          {cast.actors.map(actor => {
            const selected = drafts[actor.id] ?? actor.voice_id;
            const suggested = voices.filter(v => actor.suggestions.includes(v.voice_id))
              .sort((a, b) => actor.suggestions.indexOf(a.voice_id) - actor.suggestions.indexOf(b.voice_id));
            const groups: [string, MiniMaxVoiceOption[]][] = [
              ["推荐", suggested], ["其他音色", voices.filter(v => !suggested.includes(v))],
            ];
            const label = voices.find(v => v.voice_id === actor.voice_id)?.label ?? "旁白";
            const busy = previewing === actor.id + "/" + selected;
            return (
              <details key={actor.id} className="group border-b border-current/10 py-1">
                <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2 text-sm">
                  <span className="min-w-0 flex-1 break-words">{actor.name}
                    {actor.age != null && <span className="ml-2 text-xs text-[var(--text-secondary)]">{actor.age} 岁</span>}
                  </span>
                  <span className="text-xs text-[var(--text-secondary)]">{label} · {actor.manual ? "手动" : "自动"}</span>
                  <ChevronDown aria-hidden className="size-4 group-open:rotate-180" />
                </summary>
                <p className="mb-2 break-words font-serif text-sm leading-6">{actor.sample}</p>
                <div className="flex items-center gap-3">
                  <select aria-label={actor.name + "的音色"} className="min-h-11 min-w-0 flex-1 rounded-lg border border-current/20 bg-transparent px-2 text-sm"
                    value={selected} onChange={e => setDrafts({ ...drafts, [actor.id]: e.target.value })}>
                    {groups.map(([name, items]) => (
                      <optgroup label={name} key={name}>
                        {items.map(v => <option key={v.voice_id} value={v.voice_id}>{v.label} · {v.language}</option>)}
                      </optgroup>
                    ))}
                  </select>
                  <button type="button" disabled={busy} aria-label={"试听" + actor.name}
                    className="flex min-h-11 items-center gap-1 text-sm text-[var(--success-foreground)]"
                    onClick={() => onPreview(selected, actor.id)}>
                    <Headphones className="size-4" />{busy ? "试听中" : "试听"}
                  </button>
                </div>
                <div className="flex min-h-12 justify-between text-sm">
                  <button type="button" className="disabled:opacity-40" disabled={!actor.manual}
                    onClick={() => onChange({ actor_id: actor.id, voice_id: null })}>恢复自动匹配</button>
                  <button type="button" className="font-medium disabled:opacity-40" disabled={actor.manual && selected === actor.voice_id}
                    onClick={() => onChange({ actor_id: actor.id, voice_id: selected })}>使用此声音</button>
                </div>
              </details>
            );
          })}
        </div>
      )}
    </fieldset>
  );
}

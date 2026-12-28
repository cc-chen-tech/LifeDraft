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
  onPreview: (voice: string, actorId: string, asPreset: boolean) => void;
}

function DesignBudget({ cast, onChange }: Pick<Props, "cast" | "onChange">) {
  const max = cast.design_max ?? 0;
  const limit = cast.design_limit ?? 0;
  const used = cast.design_count ?? 0;
  const minimum = Math.max(1, used);
  const [people, setPeople] = useState(Math.max(limit, minimum));
  if (!max && !limit) return null;
  const canSet = max >= minimum && people >= minimum && people <= max && people !== limit;
  return (
    <details className="group mt-2 border-y border-current/10 text-sm">
      <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2">
        <span className="flex-1 font-medium">原创音色设计</span>
        <span className="text-xs tabular-nums text-[var(--text-secondary)]">
          {limit ? `已占用 ${used} / ${limit}` : "付费 · 未启用"}
        </span>
        <ChevronDown aria-hidden className="size-4 group-open:rotate-180" />
      </summary>
      <div className="space-y-3 pb-3">
        <p className="text-xs leading-5 text-[var(--text-secondary)]">
          按台词顺序，为有名字的角色设计声音，跨章节复用。手动配音和临时路人不占名额。名额用完或设计失败时使用自动配音。
        </p>
        {max >= minimum ? (
          <>
            <label className="flex min-h-11 items-center justify-between gap-2">
              本存档设计人数上限
              <select className="min-h-11 rounded-lg border border-current/20 bg-transparent px-3"
                value={people} onChange={e => setPeople(Number(e.target.value))}>
                {Array.from({ length: max - minimum + 1 }, (_, i) => minimum + i).map(n => (
                  <option key={n} value={n}>{n} 人</option>
                ))}
              </select>
            </label>
            <p className="text-xs leading-5 text-[var(--text-secondary)]" aria-live="polite">
              按量价每个音色首次合成 ¥9.90，设计费合计上限 ¥{(people * 9.9).toFixed(2)}，试听和朗读另计。
              确认后当前章节也可能立即产生费用。已尝试的名额不会因停用而重置。
            </p>
            <button type="button" disabled={!canSet}
              className="min-h-11 w-full rounded-lg border border-current/20 font-medium disabled:opacity-40"
              onClick={() => onChange({ design_limit: people })}>
              {limit ? `确认调整，最多 ${people} 人` : `确认启用，最多 ${people} 人`}
            </button>
          </>
        ) : (
          <p className="text-xs leading-5">当前账号无法继续设计，已切回自动配音。</p>
        )}
        {Boolean(limit) && (
          <button type="button" className="min-h-11 w-full" onClick={() => onChange({ design_limit: 0 })}>
            停用原创音色
          </button>
        )}
      </div>
    </details>
  );
}

const designNotes: Record<string, string> = {
  unsupported: "当前套餐不支持音色设计，已使用自动配音。",
  unavailable: "原创音色暂不可用，已使用自动配音。",
  issued: "已生成原创音色，首次朗读成功后即可试听。",
  reserved: "设计请求尚未确认，暂用自动配音。",
};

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
            根据人物年龄、性格和声音描写自动配音。手动换声后，本故事的历史章节也会使用新声音。
          </p>
          <DesignBudget cast={cast} onChange={onChange} />
          {cast.actors.map(actor => {
            const designed = actor.design_status === "ready";
            const note = designNotes[actor.design_status ?? ""];
            const automatic = !actor.manual && Boolean(actor.tone);
            const selected = drafts[actor.id] ?? (automatic ? "" : actor.voice_id);
            const asPreset = automatic && selected === actor.voice_id;
            const primary = selected || actor.voice_id;
            const suggested = voices.filter(v => actor.suggestions.includes(v.voice_id))
              .sort((a, b) => actor.suggestions.indexOf(a.voice_id) - actor.suggestions.indexOf(b.voice_id));
            const groups: [string, MiniMaxVoiceOption[]][] = [
              ["推荐", suggested], ["其他音色", voices.filter(v => !suggested.includes(v))],
            ];
            const label = voices.find(v => v.voice_id === actor.voice_id)?.label ?? "角色音色";
            const secondary = voices.find(v => v.voice_id === actor.mix_voice_id)?.label;
            const busy = previewing === actor.id + "/" + (asPreset ? "preset/" : "") + primary;
            return (
              <details key={actor.id} className="group border-b border-current/10 py-1">
                <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2 text-sm">
                  <span className="min-w-0 flex-1 break-words">{actor.name}
                    {actor.age != null && <span className="ml-2 text-xs text-[var(--text-secondary)]">{actor.age} 岁</span>}
                  </span>
                  <span className="shrink-0 text-xs text-[var(--text-secondary)]">
                    {automatic ? actor.tone : label} · {actor.manual ? "手动" : designed ? "原创" : "自动"}
                  </span>
                  <ChevronDown aria-hidden className="size-4 group-open:rotate-180" />
                </summary>
                {automatic && (
                  <p className="mb-2 text-xs leading-5 text-[var(--text-secondary)]">
                    {designed ? "已在本故事固定原创声线" : secondary && actor.mix_percent
                      ? `${label} ${100 - actor.mix_percent}% · ${secondary} ${actor.mix_percent}%`
                      : label}
                    {actor.pitch ? ` · 音调 ${actor.pitch > 0 ? "+" : ""}${actor.pitch}` : ""}
                  </p>
                )}
                {note && <p className="mb-2 text-xs leading-5 text-[var(--text-secondary)]">{note}</p>}
                <p className="mb-2 break-words font-serif text-sm leading-6">{actor.sample}</p>
                <div className="flex items-center gap-3">
                  <select aria-label={actor.name + "的音色"} className="min-h-11 min-w-0 flex-1 rounded-lg border border-current/20 bg-transparent px-2 text-sm"
                    value={selected} onChange={e => setDrafts({ ...drafts, [actor.id]: e.target.value })}>
                    {automatic && <option value="">当前角色声线</option>}
                    {groups.map(([name, items]) => (
                      <optgroup label={name} key={name}>
                        {items.map(v => <option key={v.voice_id} value={v.voice_id}>{v.label} · {v.language}</option>)}
                      </optgroup>
                    ))}
                  </select>
                  <button type="button" disabled={busy} aria-label={"试听" + actor.name}
                    className="flex min-h-11 items-center gap-1 text-sm text-[var(--success-foreground)]"
                    onClick={() => onPreview(primary, actor.id, asPreset)}>
                    <Headphones className="size-4" />{busy ? "试听中" : "试听"}
                  </button>
                </div>
                <div className="flex min-h-12 justify-between text-sm">
                  <button type="button" className="disabled:opacity-40" disabled={!actor.manual}
                    onClick={() => onChange({ actor_id: actor.id, voice_id: null })}>恢复自动匹配</button>
                  <button type="button" className="font-medium disabled:opacity-40" disabled={!selected || (actor.manual && selected === actor.voice_id)}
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

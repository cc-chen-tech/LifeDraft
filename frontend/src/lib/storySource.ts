import { sha256 } from "@noble/hashes/sha2";
import { bytesToHex, utf8ToBytes } from "@noble/hashes/utils";
import type { EventOption, GameEvent } from "./types";

// Weekly saves can have a single option. Never drop individual invalid
// entries because the server consumes the original array index.
export function hasReadableOptions(options: unknown): options is EventOption[] {
  return Array.isArray(options) && options.length > 0 &&
    options.every(option => typeof option?.text === "string" && option.text.trim().length > 0);
}

// Omission is reserved for legacy clients. An original save and a confirmed
// rewind may have the exact same event and revision.
export function storyBranchHeaders(saveBranch?: string) {
  return { "X-Story-Source-Branch": saveBranch ?? "original" };
}

// Match story_source_digest on the server. Preserve the original line breaks
// and choice order. Maps become pairs so even numeric names stay sorted.
function pairs(fields: Record<string, unknown>): unknown[] {
  return Object.keys(fields).sort().map(name => {
    const value = fields[name];
    return [name, value && typeof value === "object" ? pairs(value as Record<string, unknown>) : value];
  });
}

export function storySourceDigest(event: GameEvent): string {
  const source = [
    event.event_id, event.revision, event.story_date ?? "", event.story,
    event.options.map(option => [
      option.text, option.likely_choice ?? false, option.transition_text ?? null, pairs(option.effects ?? {}),
    ]),
  ];
  if (event.save_branch) source.push(event.save_branch);
  return bytesToHex(sha256(utf8ToBytes(JSON.stringify(source))));
}

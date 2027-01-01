import { checkWeeklyReceipt } from "@/hooks/game/weeklyChoiceReceipt";

const target = {
  eventId: "tower", revision: 3, choiceText: "沿城巡查",
  operation: { kind: "normal" as const, optionIndex: 1 },
};
const entry = {
  event_id: "tower", revision: 3, choice: "沿城巡查", choice_option_index: 1,
  event_description: "起雾了。", story_continuation: "城下无人。", summary: "一无所获。",
  week: 2, round: 4, choice_result: { story_continuation: "城下无人。", summary: "一无所获。" },
};
const resume = {
  phase: "result", completed_week: 2, completed_round: 4, story_text: "起雾了。\n\n城下无人。",
};

describe("weekly recovery after a lost acknowledgement", () => {
  it.each(["result", "summary", "ending"])("recovers the matching %s only", (phase) => {
    expect(checkWeeklyReceipt(target, null, entry, { ...resume, phase })).toBe("complete");
  });
  it.each([
    { event_id: "other" }, { revision: 4 }, { choice: "守在城楼" }, { choice_option_index: 0 },
    { is_custom: true }, { week: 3 }, { round: 1 }, { choice_result: null },
    { story_continuation: "另一章。" }, { summary: "另一份摘要。" },
  ])("refuses stale saved fields %p", (change) => {
    expect(checkWeeklyReceipt(target, null, { ...entry, ...change }, resume)).toBe("failed");
  });
  it("requires the actual source and continuation of the saved result", () => {
    expect(checkWeeklyReceipt(target, null, entry, { ...resume, story_text: "另一篇故事。" })).toBe("failed");
  });
  it("never presents an old result while a chapter with the same options is active", () => {
    expect(checkWeeklyReceipt(target, entry, entry, resume)).toBe("pending");
    expect(checkWeeklyReceipt(target, { ...entry, revision: 4 }, entry, resume)).toBe("failed");
  });
  it("never borrows a receipt digest for a click without one or compares an earlier round while pending", () => {
    const last = { ...entry, choice_source_digest: "a".repeat(64) };
    expect(checkWeeklyReceipt(target, null, last, resume)).toBe("conflict");
    const active = { ...target, sourceDigest: "b".repeat(64) };
    expect(checkWeeklyReceipt(active, entry, last, resume)).toBe("pending");
  });
  it("distinguishes custom text from a preset with identical text", () => {
    const custom = { ...target, operation: { kind: "custom" as const } };
    expect(checkWeeklyReceipt(custom, null, entry, resume)).toBe("failed");
    const record = { ...entry, is_custom: true, choice_option_index: null };
    expect(checkWeeklyReceipt(custom, null, record, resume)).toBe("complete");
    expect(checkWeeklyReceipt(custom, null, { ...record, choice_option_index: 1 }, resume)).toBe("failed");
  });
  it("requires version evidence for versioned requests even on a legacy response", () => {
    const legacy = { choice: entry.choice, story_continuation: "旧版。" };
    expect(checkWeeklyReceipt(target, null, legacy, resume)).toBe("failed");
    const unversioned = { operation: target.operation, choiceText: target.choiceText };
    expect(checkWeeklyReceipt(unversioned, null, legacy, resume)).toBe("complete");
    expect(checkWeeklyReceipt(unversioned, null, { ...legacy, choice: "别处" }, resume)).toBe("failed");
  });
});

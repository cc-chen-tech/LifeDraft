import {
  normalizeStoryVoiceTextForHash,
  splitStoryVoiceParagraphs,
  storyVoiceTextToHash,
} from "@/lib/storyVoiceTextHash";
import { webcrypto } from "node:crypto";

describe("storyVoiceTextHash", () => {
  beforeEach(() => {
    Object.defineProperty(globalThis, "crypto", {
      value: webcrypto,
      configurable: true,
    });
  });

  it("keeps the public text checksum while binding the listening position to paragraph boundaries", async () => {
    const first = "城门开了。\n\n守卫递来一封写给他的信。 他收下信。";
    const revised = "城门开了。 守卫递来一封写给他的信。\n\n他收下信。";
    expect(await storyVoiceTextToHash(first)).toBe(await storyVoiceTextToHash(revised));
    expect(splitStoryVoiceParagraphs(first.replace("\n\n", "\r\n \r\n"))).toEqual(
      splitStoryVoiceParagraphs(first)
    );
    expect(await storyVoiceTextToHash(splitStoryVoiceParagraphs(first))).toBe(
      "p1-516c6b9fc7a2619e8ad71a9079a53f2e0e2b11e1e29f8e652ed25e99290c375e"
    );
    expect(await storyVoiceTextToHash(splitStoryVoiceParagraphs(revised))).toBe(
      "p1-2dca0bc3cc1d92dde82daf5928aacb247958e6d65a32153b3f2ab37cb886a12f"
    );
  });

  it("keeps a literal JSON passage separate from the paragraphs it describes", async () => {
    const paragraphs = ["One.", "Two."];
    expect(await storyVoiceTextToHash(paragraphs)).not.toBe(
      await storyVoiceTextToHash(JSON.stringify(paragraphs))
    );
  });

  it("matches the backend voice-reading SHA-256 hash normalization", async () => {
    expect(normalizeStoryVoiceTextForHash("一段\n 当前   故事。")).toBe("一段 当前 故事。");

    await expect(storyVoiceTextToHash("一段当前故事。")).resolves.toBe(
      "95813215c6b945ae5e1746a1219579a9884fd99997cf398d046f071a819c149e"
    );
  });
});

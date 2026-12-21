export function splitStoryVoiceParagraphs(text: string): string[] {
  return text
    .replace(/\r\n?/g, "\n")
    .trim()
    .split(/\n\s*\n+/)
    .map((paragraph) => paragraph.trim())
    .filter(Boolean);
}

export function normalizeStoryVoiceTextForHash(text: string): string {
  return text.split(/\s+/).filter(Boolean).join(" ");
}

// Whole text preserves the public checksum. Ordered paragraphs identify the audio timeline.
export async function storyVoiceTextToHash(text: string | readonly string[]): Promise<string> {
  const normalized = typeof text === "string"
    ? normalizeStoryVoiceTextForHash(text)
    : JSON.stringify(text.map(normalizeStoryVoiceTextForHash));
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(normalized));
  const hex = Array.from(new Uint8Array(digest))
    .map((value) => value.toString(16).padStart(2, "0"))
    .join("");
  // A literal JSON passage also has a valid legacy checksum.
  return typeof text === "string" ? hex : "p1-" + hex;
}

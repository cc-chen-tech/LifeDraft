export const OPEN_MEMBERSHIP = "story101:open-membership";
export const MEMBERSHIP_CHANGED = "story101:membership-changed";
export const QUOTA_EXHAUSTED = "CHAPTER_QUOTA_EXHAUSTED";

export function openMembership() {
  if (typeof window !== "undefined") window.dispatchEvent(new Event(OPEN_MEMBERSHIP));
}

export function quotaExhausted(error: unknown): boolean {
  return Boolean(error && typeof error === "object" && "code" in error && error.code === QUOTA_EXHAUSTED);
}

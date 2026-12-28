import { shouldRetryApiError, shouldRetryApiResponse } from "@/lib/api";

describe("saving an owned story", () => {
  it.each([
    "/games/42/save",
    "/games/42/save-point",
    "/games/42/confirm-save-point",
    "/games/42/save?from=reader",
  ])(
    "never replays %s after a lost response or gateway error",
    (path) => {
      expect(shouldRetryApiResponse(503, path, 0)).toBe(false);
      expect(shouldRetryApiError(path, 0, 3)).toBe(false);
    }
  );

  it("can still retry the read-only list of save points", () => {
    expect(shouldRetryApiResponse(503, "/games/42/save-points", 0)).toBe(true);
    expect(shouldRetryApiError("/games/42/save-points", 0, 3)).toBe(true);
  });
});

describe("api retry policy", () => {
  it("does not retry voice reading 401 responses so browser speech fallback starts immediately", () => {
    expect(shouldRetryApiResponse(401, "/voice-reading/read", 0)).toBe(false);
  });

  it("keeps one auth retry for non-voice endpoints that may hit cookie forwarding races", () => {
    expect(shouldRetryApiResponse(401, "/games", 0)).toBe(true);
    expect(shouldRetryApiResponse(401, "/games", 1)).toBe(false);
    expect(shouldRetryApiResponse(401, "/auth/me", 0)).toBe(true);
    expect(shouldRetryApiResponse(401, "/auth/me", 1)).toBe(false);
  });

  it("does not retry voice reading server errors so browser speech fallback starts immediately", () => {
    expect(shouldRetryApiResponse(503, "/voice-reading/read", 0)).toBe(false);
    expect(shouldRetryApiResponse(404, "/voice-reading/read", 0)).toBe(false);
  });

  it("does not retry voice reading network errors so fallback can start immediately", () => {
    expect(shouldRetryApiError("/voice-reading/read", 0, 3)).toBe(false);
  });

  it("still retries transient server errors for non-voice endpoints", () => {
    expect(shouldRetryApiResponse(503, "/games/1/event", 0)).toBe(true);
  });

  it("still retries network errors for non-voice endpoints until the last attempt", () => {
    expect(shouldRetryApiError("/games/1/event", 0, 3)).toBe(true);
    expect(shouldRetryApiError("/games/1/event", 2, 3)).toBe(false);
  });

  it("does not retry image generation mutations", () => {
    expect(shouldRetryApiResponse(503, "/images/generate", 0)).toBe(false);
    expect(
      shouldRetryApiResponse(503, "/collection/1/characters/A/generate-image", 0)
    ).toBe(false);
    expect(shouldRetryApiError("/images/generate", 0, 3)).toBe(false);
    expect(
      shouldRetryApiError("/images/opening-illustration/regenerate", 0, 3)
    ).toBe(false);
    expect(
      shouldRetryApiError("/images/character/regenerate-async", 0, 3)
    ).toBe(false);
    expect(
      shouldRetryApiError("/images/character/regenerate-fresh-async", 0, 3)
    ).toBe(false);
  });
});

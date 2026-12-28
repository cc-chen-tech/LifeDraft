import { createStoryAudioSession, requestAudioPlayback } from "@/components/game/StoryAudioBuffer";

// Keep the native jsdom media API here. Its unimplemented play() returns void.
// Replacing it with an already resolved promise hides the chapter-tap failure.
it("prepares both chapter buffers even when play returns no promise", () => {
  const session = createStoryAudioSession();
  session.beginSettingsRead()(false);
  session.prepare();
  expect(session.availableBuffer()).toBeUndefined();

  session.prepare("manual");
  const host = document.createElement("span");
  const first = session.availableBuffer()!;
  expect(first).toBeInstanceOf(HTMLAudioElement);
  host.appendChild(first);
  const second = session.availableBuffer()!;
  expect(second).toBeInstanceOf(HTMLAudioElement);
  expect(second).not.toBe(first);
  expect([first, second].every(audio => !audio.hasAttribute("src"))).toBe(true);
});

it("gives the active player a promise even when the media API returns void", async () => {
  await expect(requestAudioPlayback(new Audio())).resolves.toBeUndefined();
});

it("routes synchronous media errors to the same rejection handler", async () => {
  // The real DOM brand check throws before play can return a promise.
  await expect(requestAudioPlayback(HTMLAudioElement.prototype)).rejects.toBeInstanceOf(TypeError);
});

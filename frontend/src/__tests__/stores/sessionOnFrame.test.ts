import { checkSessionOnNextFrame, useUserStore } from "@/stores/useUserStore";

function paint() {
  return new Promise<void>((resolve) => window.requestAnimationFrame(() => resolve()));
}

describe("session checks during document transitions", () => {
  it("lets the departure cancel the check before it starts", async () => {
    const events: string[] = [];
    const cancel = checkSessionOnNextFrame(
      async () => { events.push("start"); },
      () => events.push("done"),
    );
    cancel();
    await paint();
    expect(events).toEqual([]);
  });

  it("settles without probing the previous session after a local sign-out", async () => {
    const events: string[] = [];
    checkSessionOnNextFrame(
      async () => { events.push("stale"); },
      () => events.push("settled"),
    );
    useUserStore.getState().clearAuth();
    await paint();
    expect(events).toEqual(["settled"]);
  });

  it("ignores completion after cleanup even if the check already started", async () => {
    const events: string[] = [];
    const cancel = checkSessionOnNextFrame(
      async () => {
        events.push("start");
        await paint();
      },
      () => events.push("late"),
    );
    await paint();
    cancel();
    await paint();
    await paint();
    expect(events).toEqual(["start"]);
  });

  it("finishes once when the page stays open", async () => {
    const events: string[] = [];
    checkSessionOnNextFrame(
      async () => { events.push("start"); },
      () => events.push("done"),
    );
    expect(events).toEqual([]);
    await paint();
    await paint();
    expect(events).toEqual(["start", "done"]);
  });
});

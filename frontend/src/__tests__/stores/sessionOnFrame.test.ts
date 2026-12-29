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

  it.each(["beforeunload", "pagehide"])("holds discovery after %s until the document returns", async (type) => {
    const events: string[] = [];
    const cancel = checkSessionOnNextFrame(
      async () => { events.push("start"); },
      () => events.push("done"),
    );
    try {
      window.dispatchEvent(new Event(type));
      await paint();
      await paint();
      expect(events).toEqual([]);
      window.dispatchEvent(new Event("pageshow"));
      window.dispatchEvent(new Event("pageshow"));
      await paint();
      await paint();
      expect(events).toEqual(["start", "done"]);
    } finally {
      cancel();
    }
  });

  it("allows a cancelled departure to finish discovery once", async () => {
    const events: string[] = [];
    const cancel = checkSessionOnNextFrame(
      async () => { events.push("start"); },
      () => events.push("done"),
    );
    const stay = (event: Event) => event.preventDefault();
    window.addEventListener("beforeunload", stay, { once: true });
    try {
      window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
      await paint();
      await paint();
      await paint();
      expect(events).toEqual(["start", "done"]);
    } finally {
      window.removeEventListener("beforeunload", stay);
      cancel();
    }
  });

  it("keeps the frame paused if the page is hidden after a navigation prompt", async () => {
    const events: string[] = [];
    const cancel = checkSessionOnNextFrame(
      async () => { events.push("start"); },
      () => events.push("done"),
    );
    const leave = new Event("beforeunload", { cancelable: true });
    leave.preventDefault();
    window.dispatchEvent(leave);
    window.dispatchEvent(new Event("pagehide"));
    await paint();
    await paint();
    cancel();
    window.dispatchEvent(new Event("pageshow"));
    await paint();
    expect(events).toEqual([]);
  });

  it("checks the revision again after a page cache restore", async () => {
    const events: string[] = [];
    const cancel = checkSessionOnNextFrame(
      async () => { events.push("start"); },
      () => events.push("done"),
    );
    window.dispatchEvent(new Event("pagehide"));
    await paint();
    useUserStore.getState().clearAuth();
    window.dispatchEvent(new Event("pageshow"));
    await paint();
    await paint();
    cancel();
    expect(events).toEqual(["done"]);
  });
});

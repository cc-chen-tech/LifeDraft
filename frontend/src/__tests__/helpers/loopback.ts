import { once } from "node:events";
import type { Server } from "node:http";
import { runInThisContext } from "node:vm";

/** Send jsdom requests over real HTTP without leaving the current machine. */
export async function startLoopback(
  server: Server, { drainOnClose = false } = {},
): Promise<() => Promise<void>> {
  // The jsdom global uses the suite's fetch stub. Node fetch also requires
  // AbortSignals created by its own realm, so bridge cancellation explicitly.
  const host: Pick<typeof globalThis, "fetch" | "AbortController"> = runInThisContext(
    "({ fetch, AbortController })",
  );
  const previousFetch = globalThis.fetch;
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("No loopback listener");
  const origin = `http://127.0.0.1:${address.port}`;
  const pending = new Set<Promise<Response>>();
  globalThis.fetch = async (input, init) => {
    const raw = typeof input === "object" && "url" in input ? input.url : String(input);
    const url = new URL(raw, origin);
    const controller = new host.AbortController();
    if (init?.signal?.aborted) controller.abort();
    else init?.signal?.addEventListener("abort", () => controller.abort(), { once: true });
    const response = host.fetch(origin + url.pathname + url.search, {
      ...init, signal: controller.signal, redirect: "error",
    });
    if (!drainOnClose) return response;
    pending.add(response);
    try {
      return await response;
    } finally {
      pending.delete(response);
    }
  };
  return async () => {
    // The full reading page also loads images and audio settings. Let real
    // requests it already sent finish before retiring this listener.
    while (pending.size) await Promise.allSettled([...pending]);
    globalThis.fetch = previousFetch;
    const closed = once(server, "close");
    server.close();
    server.closeAllConnections();
    await closed;
  };
}

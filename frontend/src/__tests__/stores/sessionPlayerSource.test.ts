import { createServer } from "node:http";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { useGameStore as game, useSessionStore as session } from "@/stores/useGameStore";
import type { PlayerState } from "@/lib/types";

it.each([
  { label: "same-game rewind", next: 17, delay: 1, missing: false, eventOnly: false },
  { label: "another game", next: 18, delay: 1, missing: false, eventOnly: false },
  { label: "obsolete 404", next: 17, delay: 1, missing: true, eventOnly: false },
  { label: "obsolete 404 recovery", next: 17, delay: 2, missing: true, eventOnly: false },
  { label: "newer event during recovery", next: 17, delay: 2, missing: true, eventOnly: true },
])("does not let a player refresh overwrite a newer save after $label", async ({ next, delay, missing, eventOnly }) => {
  let entered!: () => void;
  let release!: () => void;
  const started = new Promise<void>(resolve => { entered = resolve; });
  const wait = new Promise<void>(resolve => { release = resolve; });
  let calls = 0;
  const stop = await startLoopback(createServer(async (req, res) => {
    req.resume();
    if (!req.url?.endsWith("/games/17")) { res.end("{}"); return; }
    const call = ++calls;
    if (call === delay) { entered(); await wait; }
    const expired = missing && call === 1;
    res.writeHead(expired ? 404 : 200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(expired ? { detail: "expired" } : {
      game_id: 17, player_state: { week: 8, day_history: [] }, current_event: null,
      progress: { week: 8 }, round_info: { week: 8 },
    }));
  }), { drainOnClose: true });
  try {
    session.setState({ gameId: 17, playerState: { week: 7 } as PlayerState });
    const refresh = game.getState().syncPlayerState();
    await started;
    const restored = { week: 1, save_branch: "b".repeat(32) } as PlayerState;
    if (!eventOnly) session.setState({ gameId: next, playerState: restored });
    game.getState().setCurrentEvent({ story: "恢复正文", event_id: "restored", options: [] });
    release();
    await refresh;
    expect(calls).toBe(delay);
    expect(game.getState().gameId).toBe(next);
    if (eventOnly) expect(game.getState().playerState?.week).toBe(7);
    else expect(game.getState().playerState).toBe(restored);
    expect(game.getState().storyText).toBe("恢复正文");
  } finally {
    release();
    game.getState().resetGame();
    await stop();
  }
});

it.each([0, 1])("keeps the latest player refresh when response %i arrives first", async first => {
  const signals = () => {
    let open!: () => void;
    const wait = new Promise<void>(resolve => { open = resolve; });
    return { open, wait };
  };
  const received = [signals(), signals()];
  const release = [signals(), signals()];
  let calls = 0;
  const stop = await startLoopback(createServer(async (req, res) => {
    req.resume();
    const index = calls++;
    received[index].open();
    await release[index].wait;
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ game_id: 17, player_state: { week: 8 + index } }));
  }), { drainOnClose: true });
  try {
    session.setState({ gameId: 17, playerState: { week: 7 } as PlayerState });
    const older = game.getState().syncPlayerState();
    await received[0].wait;
    const newer = game.getState().syncPlayerState();
    await received[1].wait;
    release[first].open();
    await [older, newer][first];
    release[1 - first].open();
    await Promise.all([older, newer]);
    expect(game.getState().playerState?.week).toBe(9);
    expect(calls).toBe(2);
  } finally {
    release.forEach(signal => signal.open());
    game.getState().resetGame();
    await stop();
  }
});

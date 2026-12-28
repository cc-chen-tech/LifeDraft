import { createServer } from "node:http";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { CollectionPanel } from "@/components/game/CollectionPanel";
import { useSessionStore as session } from "@/stores/useSessionStore";
import type { PlayerState } from "@/lib/types";

it("closes a stale confirmation and waits for a new session load before allowing changes", async () => {
  const game = 17;
  const source = "a".repeat(32);
  const calls: string[] = [];
  const stop = await startLoopback(createServer((req, res) => {
    req.resume();
    const url = req.url ?? "";
    const conflict = req.method === "DELETE";
    if (url.includes("/collection/")) {
      calls.push(req.method + ":" + req.headers["x-story-source-branch"]);
    }
    res.writeHead(conflict ? 409 : 200, { "Content-Type": "application/json" });
    if (conflict) {
      res.end(JSON.stringify({ detail: { code: "stale_collection_source", message: "存档已更新" } }));
    } else if (url.endsWith("/games/17")) {
      res.end(JSON.stringify({ game_id: game, player_state: { save_branch: source } }));
    } else {
      res.end(JSON.stringify({
        game_id: game,
        characters: [{ name: "甲", can_delete: true }, { name: "乙" }],
        items: [{ name: "木盒" }],
        landmarks: [],
      }));
    }
  }), { drainOnClose: true });
  const user = userEvent.setup();
  session.setState({ gameId: game, playerState: { save_branch: source } as PlayerState });
  let panel = render(<CollectionPanel gameId={game} />);
  try {
    await user.click(await screen.findByRole("button", { name: "删除人物甲" }));
    await user.click(screen.getByRole("button", { name: "删除" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("存档已更新"));
    expect(screen.queryByRole("dialog")).toBeNull();

    panel.unmount();
    panel = render(<CollectionPanel gameId={game} />);
    expect(screen.getByRole("alert")).toHaveTextContent("存档已更新");
    expect(screen.queryByRole("button", { name: "添加人物" })).toBeNull();
    expect(calls).toEqual(["GET:" + source, "DELETE:" + source]);

    await act(async () => { await session.getState().loadGameState(game); });
    expect(await screen.findByRole("button", { name: "删除人物甲" })).toBeEnabled();
    expect(calls).toEqual(["GET:" + source, "DELETE:" + source, "GET:" + source]);
  } finally {
    panel.unmount();
    session.setState(session.getInitialState(), true);
    await stop();
  }
});

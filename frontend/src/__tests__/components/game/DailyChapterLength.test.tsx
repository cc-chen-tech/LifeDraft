import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { PlayTools } from "@/components/game/PlayTools";
import { useSessionStore } from "@/stores/useSessionStore";
import { useUIStore } from "@/stores/useUIStore";

const name = "长篇 · 约 10 分钟";

function unexpectedAction(): never {
  throw new Error("Changing chapter length must not trigger other game actions");
}

async function openTools(isDailyTimeline = true) {
  const user = userEvent.setup();
  render(
    <PlayTools
      isDailyTimeline={isDailyTimeline}
      isSaving={false}
      isStoryBusy={false}
      isViewingHistory={false}
      constraintLevel="expert"
      narrativeStyleId="literary"
      narrativeStyles={[]}
      enableSceneImage
      onSave={unexpectedAction}
      onOpenHistory={unexpectedAction}
      onOpenCollection={unexpectedAction}
      onOpenChat={unexpectedAction}
      onOpenRewrite={unexpectedAction}
      onOpenSummary={unexpectedAction}
      onRegenerate={unexpectedAction}
      onHome={unexpectedAction}
      onConstraintLevelChange={unexpectedAction}
      onNarrativeStyleChange={unexpectedAction}
      onSceneImageChange={unexpectedAction}
    />,
  );
  await user.click(screen.getByRole("button", { name: "打开工具" }));
}

afterEach(() => {
  useSessionStore.getState().resetSession();
  useUIStore.getState().setLanguage("zh");
});

it("shows the saved length beside the unchanged quality choices for an eligible day", async () => {
  useSessionStore.setState({ gameId: 71, dailyChapterLength: { value: "listen", status: "idle" } });
  await openTools();
  const toggle = screen.getByRole("checkbox", { name });
  expect(toggle).toBeChecked();
  expect(toggle).toHaveAccessibleDescription(/1 倍速.*下次生成新章节.*时间和消耗/);
  expect(screen.getAllByRole("radio")).toHaveLength(3);
  expect(screen.getByRole("radio", { name: /专家/ })).toBeChecked();
});

it("keeps the saved value while saving, rejects duplicate writes and allows retry", async () => {
  useSessionStore.setState({ gameId: 71, dailyChapterLength: { value: "standard", status: "idle" } });
  await openTools();
  const toggle = screen.getByRole("checkbox", { name });
  const begin = useSessionStore.getState().beginDailyChapterLengthChange;
  let write: ReturnType<typeof begin>;
  act(() => { write = begin("listen"); });
  expect(write?.gameId).toBe(71);
  expect(toggle).not.toBeChecked();
  expect(toggle).toBeDisabled();
  expect(begin("listen")).toBeUndefined();
  act(() => write?.finish(false));
  expect(toggle).not.toBeChecked();
  expect(toggle).toBeEnabled();
  expect(screen.getByRole("alert")).toHaveTextContent(/重试/);
  act(() => begin("listen")?.finish(true));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(toggle).toBeChecked();
  act(() => begin("standard")?.finish(true));
  expect(toggle).not.toBeChecked();
});

it("ignores a late write after switching away and back to the same save", () => {
  const session = useSessionStore.getState();
  const initial = { gameId: 71, dailyChapterLength: { value: "standard", status: "idle" } } as const;
  useSessionStore.setState(initial);
  const oldWrite = session.beginDailyChapterLengthChange("listen");
  session.setGameSession(72, "next");
  expect(useSessionStore.getState().dailyChapterLength).toBeNull();
  expect(session.beginDailyChapterLengthChange("listen")).toBeUndefined();
  session.setGameId(71);
  useSessionStore.setState(initial);
  oldWrite?.finish(true);
  expect(useSessionStore.getState().dailyChapterLength).toEqual(initial.dailyChapterLength);
});

it("does not offer the setting on weekly games even with a previous saved value", async () => {
  useSessionStore.setState({ gameId: 71, dailyChapterLength: { value: "listen", status: "idle" } });
  await openTools(false);
  expect(screen.queryByRole("checkbox", { name })).not.toBeInTheDocument();
});

it("hides unsupported saves and translates the control for English UI", async () => {
  useSessionStore.getState().setGameId(71);
  await openTools();
  expect(screen.queryByRole("checkbox", { name })).not.toBeInTheDocument();
  act(() => {
    useUIStore.getState().setLanguage("en");
    useSessionStore.setState({ dailyChapterLength: { value: "standard", status: "idle" } });
  });
  const toggle = screen.getByRole("checkbox", { name: /10 min/ });
  expect(toggle).toHaveAccessibleDescription(/Off.*1×.*next/i);
  act(() => useSessionStore.getState().resetSession());
  expect(toggle).not.toBeInTheDocument();
});

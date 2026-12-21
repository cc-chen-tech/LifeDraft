import { createServer, type ServerResponse } from "node:http";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ChatBar } from "@/components/game/ChatBar";
import { useGameStore } from "@/stores/useGameStore";
import { INPUT_LIMITS } from "@/types/input-limits.generated";

const original = "  Mara 🪶 waited.\r\nThe bell rang.\r\nThen she left.  ";
const updated = "  Mara 🪶 waited.\r\nThe clock chimed.\r\nThen she left.  ";
const options = [{ text: "Wait." }, { text: "Leave." }];
const event = { event_id: "chapter", revision: 3, story_date: "2030-02-13", story: original, options };
const payload = { new_story: updated, event: { ...event, event_description: updated, revision: 4 } };
const received: Record<string, unknown>[] = [];
const completed: string[] = [];
const branches: Array<string | string[] | undefined> = [];
let respond: (response: ServerResponse) => void;
let conflict = false;
const server = createServer(async (request, response) => {
  if (request.url !== "/api/games/99/rewrite-stream") {
    response.writeHead(204).end();
    return;
  }
  let body = "";
  for await (const chunk of request) body += chunk;
  received.push(JSON.parse(body));
  branches.push(request.headers["x-story-source-branch"]);
  if (conflict) return void response.writeHead(409).end();
  response.writeHead(200, { "Content-Type": "text/event-stream" });
  respond(response);
});

let stop: () => Promise<void>;
beforeAll(async () => { stop = await startLoopback(server); });
afterAll(async () => { await stop(); });

beforeEach(() => {
  received.length = 0;
  branches.length = 0;
  conflict = false;
  completed.length = 0;
  useGameStore.setState({
    gameId: 99,
    storyText: original,
    currentEvent: event,
    playerState: { ...useGameStore.getState().playerState!, language: "en" },
  });
  respond = response => response.end(`event: complete\ndata: ${JSON.stringify(payload)}\n\n`);
});

function open(story = original) {
  render(
    <ChatBar
      gameId={99}
      storyText={story}
      command={{ action: "rewrite", id: 1 }}
      showLauncher={false}
      isDailyTimeline
      onRewriteComplete={text => completed.push(text)}
    />,
  );
  fireEvent.change(screen.getByRole("textbox", { name: "改写要求" }), {
    target: { value: "Change the sound." },
  });
  return screen.getByRole("button", { name: "改写故事" });
}

function select(text: string) {
  fireEvent.click(screen.getByRole("button", { name: "选中片段" }));
  const source = screen.getByRole("textbox", { name: "原文" }) as HTMLTextAreaElement;
  expect(source.readOnly).toBe(true);
  const start = source.value.indexOf(text);
  source.focus();
  source.setSelectionRange(start, start + text.length);
  fireEvent.select(source);
}

test("submits a real text selection with its original newlines, language and version", async () => {
  const button = open();
  select("🪶 waited.\nThe bell rang.");
  fireEvent.click(button);
  await waitFor(() => expect(completed).toEqual([updated]));
  expect(branches).toEqual(["original"]);
  expect(received).toEqual([expect.objectContaining({
    full_story: original,
    segment_to_replace: "🪶 waited.\r\nThe bell rang.",
    event_id: "chapter",
    revision: 3,
    language: "en",
    request_id: expect.any(String),
  })]);
});

test("requires a unique non-empty selection and counts Unicode code points", () => {
  const story = "aaa" + "🪶".repeat(INPUT_LIMITS.replacementSegment) + "Z";
  const button = open(story);
  select("aa");
  expect(button).toBeDisabled();
  const source = screen.getByRole("textbox", { name: "原文" }) as HTMLTextAreaElement;
  source.setSelectionRange(3, story.length);
  fireEvent.select(source);
  expect(button).toBeDisabled();
  source.setSelectionRange(3, story.length - 1);
  fireEvent.select(source);
  expect(button).toBeEnabled();
  source.setSelectionRange(3, 3);
  fireEvent.select(source);
  expect(button).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "整篇" }));
  expect(button).toBeEnabled();
});

test.each([
  'event: error\ndata: {"error":"版本已过期"}\n\n',
  "data: [DONE]\n\n",
  'event: story\ndata: "partial"\n\n',
  'event: complete\ndata: {"new_story":"wrong","event":{"event_id":"other","revision":4}}\n\n',
])("never reports or applies an uncommitted result (%s)", async (wire) => {
  respond = response => response.end(wire);
  fireEvent.click(open());
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(completed).toEqual([]);
  expect(screen.queryByText("故事已改写")).not.toBeInTheDocument();
});

test.each([
  { story_date: "2030-02-14" },
  { options: options.slice(0, 1) },
  { options: "not an array" },
])("rejects an incomplete or different daily event (%j)", async (change) => {
  const invalid = { ...payload, event: { ...payload.event, ...change } };
  respond = response => response.end(`event: complete\ndata: ${JSON.stringify(invalid)}\n\n`);
  fireEvent.click(open());
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(completed).toEqual([]);
});

test("retries a broken connection with the same id, ignoring interim chunks", async () => {
  respond = response => response.end('event: story\ndata: "partial"\n\n');
  const button = open();
  fireEvent.click(button);
  expect(await screen.findByRole("alert")).toBeVisible();
  respond = response => response.end(`event: complete\ndata: ${JSON.stringify(payload)}\n\n`);
  fireEvent.click(button);
  await waitFor(() => expect(completed).toEqual([updated]));
  expect(received[0].request_id).toEqual(expect.any(String));
  expect(received[1]).toEqual(received[0]);
});

test("ignores a response arriving after the reader has moved to another chapter", async () => {
  let pending: ServerResponse | undefined;
  respond = response => { pending = response; };
  const button = open();
  fireEvent.click(button);
  await waitFor(() => expect(pending).toBeDefined());
  act(() => {
    useGameStore.setState({ currentEvent: { ...event, event_id: "later" } });
    pending!.end(`event: complete\ndata: ${JSON.stringify(payload)}\n\n`);
  });
  await waitFor(() => expect(button).not.toBeDisabled());
  expect(completed).toEqual([]);
});

test("a second edit in the same open sheet targets the newly committed revision", async () => {
  function Reader() {
    const story = useGameStore(state => state.storyText);
    return (
      <ChatBar
        gameId={99}
        storyText={story}
        command={{ action: "rewrite", id: 2 }}
        showLauncher={false}
        isDailyTimeline
        onRewriteComplete={(text, next) => {
          completed.push(text);
          useGameStore.setState({
            storyText: text,
            currentEvent: { ...event, story: text, revision: next?.revision },
          });
        }}
      />
    );
  }
  render(<Reader />);
  const instruction = screen.getByRole("textbox", { name: "改写要求" });
  const submit = screen.getByRole("button", { name: "改写故事" });
  fireEvent.change(instruction, { target: { value: "Change the sound." } });
  fireEvent.click(submit);
  await waitFor(() => expect(completed).toEqual([updated]));
  const second = { new_story: original, event: { ...event, event_description: original, revision: 5 } };
  respond = response => response.end(`event: complete\ndata: ${JSON.stringify(second)}\n\n`);
  fireEvent.change(instruction, { target: { value: "Change it back." } });
  fireEvent.click(submit);
  await waitFor(() => expect(completed).toEqual([updated, original]));
  expect(received[1]).toMatchObject({ revision: 4, full_story: updated });
  expect(received[1].request_id).not.toBe(received[0].request_id);
});


test("a different revision with identical prose cannot inherit a partial edit instruction", () => {
  const sheet = (id: number, action: "rewrite" | "close") => (
    <ChatBar gameId={99} storyText={original} command={{ action, id }} showLauncher={false} />
  );
  const ui = render(sheet(1, "rewrite"));
  fireEvent.change(screen.getByRole("textbox", { name: "改写要求" }), {
    target: { value: "Change only the selected sound." },
  });
  select("The bell rang.");
  ui.rerender(sheet(2, "close"));
  act(() => useGameStore.setState({ currentEvent: { ...event, revision: 4 } }));
  ui.rerender(sheet(3, "rewrite"));
  expect(screen.getByRole("textbox", { name: "改写要求" })).toHaveValue("");
  expect(screen.getByRole("button", { name: "改写故事" })).toBeDisabled();
});

test("a weekly preview without a committed event must never replace the saved story", async () => {
  useGameStore.setState({ currentEvent: null });
  respond = response => response.end('event: complete\ndata: {"new_story":"Preview only","event":null}\n\n');
  render(
    <ChatBar gameId={99} storyText={original} command={{ id: 1, action: "rewrite" }}
      showLauncher={false} onRewriteComplete={text => completed.push(text)} />
  );
  fireEvent.change(screen.getByRole("textbox", { name: "改写要求" }), {
    target: { value: "Change the sound." },
  });
  fireEvent.click(screen.getByRole("button", { name: "改写故事" }));
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(completed).toEqual([]);
  expect(screen.queryByText("故事已改写")).not.toBeInTheDocument();
});

test("a whole edit uses the branch of the visible event rather than a newer progress response", async () => {
  const branch = "a".repeat(32);
  useGameStore.setState({
    currentEvent: { ...event, save_branch: branch },
    playerState: { ...useGameStore.getState().playerState!, save_branch: "b".repeat(32) },
  });
  fireEvent.click(open());
  await waitFor(() => expect(completed).toEqual([updated]));
  expect(branches).toEqual([branch]);
});

test("an open selection cannot move to an identical revision on a different branch", async () => {
  const button = open();
  select("The bell rang.");
  act(() => useGameStore.setState({ currentEvent: { ...event, save_branch: "c".repeat(32) } }));
  fireEvent.click(button);
  expect(await screen.findByRole("alert")).toHaveTextContent("故事版本已更新");
  expect(received).toHaveLength(0);
});

test("a branch conflict only prompts a refresh without replaying the edit", async () => {
  conflict = true;
  fireEvent.click(open());
  expect(await screen.findByRole("alert")).toHaveTextContent("故事版本已更新");
  expect(received).toHaveLength(1);
  expect(completed).toHaveLength(0);
});

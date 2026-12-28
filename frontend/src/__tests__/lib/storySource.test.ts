import { createServer } from "node:http";
import { startLoopback } from "@/__tests__/helpers/loopback";
import api from "@/lib/api";
import { streamRegenerate } from "@/lib/sse";
import { storySourceDigest } from "@/lib/storySource";
import type { GameEvent } from "@/lib/types";

const event: GameEvent = {
  event_id: "b🦊", revision: 3, story_date: "1421-04-11",
  story: "  书信\r\n\n🌫️ The key.  ",
  options: [
    { text: "留守", likely_choice: true, effects: {
      relationships: { "\ue000": 4, "🔑": 3, "2": -1, "1": 1, "12": 2 }, mood: 1,
    } },
    { text: "Go.", transition_text: "" },
  ],
};
const digest = "5e520761407f3ebb8a6b7ed609e552a68b1b150145d9430e8137e21b1a8d5840";

it("matches the server's playable source, including UTF-16 key order and exact whitespace", () => {
  expect(storySourceDigest(event)).toBe(digest);
  const restored = { ...event, save_branch: "abcd".repeat(8) };
  expect(storySourceDigest(restored)).toBe("ee59caca3edc373941375b929dbba31c18fe7a35a88c41ad189ffe652e4252e1");
  const reordered = { ...event.options[0], effects: {
    mood: 1, relationships: { "12": 2, "1": 1, "2": -1, "🔑": 3, "\ue000": 4 },
  } };
  expect(storySourceDigest({ ...event, options: [reordered, event.options[1]] })).toBe(digest);
  for (const variation of [
    { story: event.story.trim() },
    { story: event.story.replace("\r\n", "\n") },
    { story_date: "1421-04-12" },
    { revision: 4 },
    { event_id: "b" },
    { options: [...event.options].reverse() },
    { options: [event.options[0], { text: "Go." }] },
    { options: [event.options[0], { ...event.options[1], effects: { energy: 1.5 } }] },
  ]) {
    expect(storySourceDigest({ ...event, ...variation })).not.toBe(digest);
  }
});

it.each([
  ["1421-04-11", "0be3e366584dc78e63df1a551524ef11edec1243b3b7cb69125d3f6037bb3222"],
  ["", "f210a51804a4215263a83228c5f4f630504d8d182bf85bc2b907b6d19e43fb5d"],
])("matches the backend English replacement source on date %s", (date, expected) => {
  const source = {
    event_id: "tower", revision: 3, story_date: date || undefined,
    story: "Mara reached the tower.\r\n\r\nA bell rang below.",
    options: [
      { text: "Visit the guard", effects: { mood: 1 }, likely_choice: true },
      { text: "Examine the coast", effects: { energy: -1 } },
      { text: "Read the letter", effects: { knowledge: 1 } },
    ],
  };
  expect(storySourceDigest(source)).toBe(expected);
});

it("sends only the source digest and operation ID on the two replacement transports", async () => {
  const requests: Array<{ url?: string; id?: string | string[]; source?: string | string[]; body: string }> = [];
  const server = createServer(async (req, res) => {
    let body = "";
    for await (const chunk of req) body += chunk;
    requests.push({ url: req.url, id: req.headers["x-operation-id"], source: req.headers["x-story-source-sha256"], body });
    if (req.method === "GET") {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end("event: complete\ndata: {}\n\n");
    } else {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end("{}");
    }
  });
  const stop = await startLoopback(server);
  try {
    await streamRegenerate(17, {}, { sourceDigest: storySourceDigest(event) });
    await api.story.regenerate(17, {}, event);
    expect(requests).toEqual([
      { url: "/api/games/17/regenerate-stream", id: expect.any(String), source: digest, body: "" },
      { url: "/api/games/17/regenerate", id: expect.any(String), source: digest, body: "{}" },
    ]);
    expect(requests[0].id).not.toEqual(requests[1].id);
  } finally {
    await stop();
  }
});

import { createParagraphLocator } from "@/lib/storyVoicePosition";

test("holds a word during pauses and follows the audio on seeks in either direction", () => {
  const text = "雨🌧， \n  终于停了。";
  const locate = createParagraphLocator(text, 3000, [[30, 0], [1500, 3], [1720, 5]]);
  expect(locate(0)).toBe(0);
  expect(locate(1499)).toBe(0);
  expect(locate(1500)).toBe(text.indexOf("终"));
  expect(locate(2999)).toBe(text.indexOf("停"));
  expect(locate(200)).toBe(0);
});

test("old recordings and invalid timestamps keep proportional scrolling", () => {
  const bad: [number, number][][] = [
    [[0, 0], [0, 5]],
    [], [[0, 1], [10, 0]], [[0, 0], [200, 12]], [[0, 0], [1100, 2]],
    [[0, 0], [Number.NaN, 1]], [[900, 1], [100, 2]], [[0, -1]], [[0, 0.5]],
  ];
  for (const cues of [undefined, ...bad]) {
    expect(createParagraphLocator("窗外下着雨。", 1000, cues)(500)).toBe(3);
  }
  expect(createParagraphLocator("雨", 0)(0)).toBe(0);
});

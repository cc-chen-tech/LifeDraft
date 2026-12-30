import { expect, type BrowserContext } from '@playwright/test';
import { API_URL } from './auth';

/** Settle the actual first option and read the recorded decision back from the game. */
export async function chooseSavedDay(context: BrowserContext, gameId: number, dayIndex: number) {
  const path = `${API_URL}/api/games/${gameId}`;
  const generation = await context.request.post(`${path}/event-sync`, { data: {} });
  expect(generation.status()).toBe(200);
  const event = await generation.json();
  expect(event.event_id).toEqual(expect.any(String));
  expect(event.event_id.length).toBeGreaterThan(0);
  expect(Number.isInteger(event.revision)).toBe(true);
  expect(event.revision).toBeGreaterThan(0);
  expect(event.options.length).toBeGreaterThanOrEqual(2);
  expect(event.event_description.trim().length).toBeGreaterThan(0);
  const action = { option_index: 0, event_id: event.event_id, revision: event.revision };
  const choice = await context.request.post(`${path}/choice-sync`, { data: action });
  expect(choice.status()).toBe(200);
  const result = await choice.json();
  expect(result.next_timeline.day_index).toBe(dayIndex + 1);

  const reloaded = await context.request.get(path);
  expect(reloaded.status()).toBe(200);
  const saved = await reloaded.json();
  expect(saved.game_id).toBe(gameId);
  expect(saved.player_state.timeline.day_index).toBe(dayIndex + 1);
  const history = saved.player_state.day_history;
  expect(history).toHaveLength(dayIndex + 1);
  expect(history[dayIndex]).toMatchObject({
    event_id: event.event_id,
    revision: event.revision,
    event_description: event.event_description,
    choice_option_index: action.option_index,
    choice: event.options[0].text,
  });
  return { result, history };
}

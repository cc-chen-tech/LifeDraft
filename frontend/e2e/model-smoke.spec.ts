import { test, expect } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

test.describe('protected real-provider release smoke evidence', () => {
  test('delivers the persisted daily opening through authenticated play and reload', async ({ page, context }, testInfo) => {
    const reportPath = process.env.MODEL_SMOKE_REPORT;
    const screenshotPath = process.env.MODEL_SMOKE_SCREENSHOT;
    test.skip(!reportPath, 'MODEL_SMOKE_REPORT is only set by the protected model-smoke flow');
    expect(reportPath, 'MODEL_SMOKE_REPORT must be provided').toBeTruthy();


    const report = JSON.parse(fs.readFileSync(reportPath as string, 'utf8')) as {
      schema_version: number;
      status: string;
      checks: Array<{ name: string; outcome: string; error_kind?: string; details?: { persisted?: boolean; delivery_mode?: string; option_source?: string; event_id?: string } }>;
      model_events: { count: number; fallback_count: number; unknown_error_count: number };
    };
    expect(report.schema_version).toBe(1);
    const delivery = report.checks.find((check) => check.name === 'daily_opening_delivery');
    // Verify the actual save in both cases. Only the separate quality gate
    // below can accept a model delivery for release.
    expect(delivery?.details?.persisted).toBe(true);
    if (delivery?.details?.delivery_mode === 'safe_first_day') {
      expect(report.status).toBe('failed');
      expect(delivery.outcome).toBe('failed');
      expect(delivery.error_kind).toBe('daily_opening_used_safe_fallback');
    } else {
      expect(delivery?.details?.delivery_mode).toBe('model');
      if (delivery?.details?.option_source === 'model') {
        expect(delivery.outcome).toBe('passed');
      } else {
        expect(report.status).toBe('failed');
        expect(delivery?.outcome).toBe('failed');
        expect(delivery?.error_kind).toBe(delivery?.details?.option_source === 'includes_local'
          ? 'daily_opening_used_local_options' : 'daily_opening_option_source_unknown');
      }
    }
    const sessionPath = path.join(path.dirname(reportPath as string), 'data/model-smoke/smoke-browser-session.json');
    const session = JSON.parse(fs.readFileSync(sessionPath, 'utf8')) as { game_id: number; auth_token: string };
    const origin = `http://localhost:${process.env.E2E_FRONTEND_PORT ?? '3000'}`;
    await context.addCookies([{ name: 'auth_token', value: session.auth_token, url: origin, httpOnly: true, sameSite: 'Lax' }]);
    // Use normal owned API and production UI, with no intercepted success payloads.
    const settings = await context.request.patch(`${origin}/api/voice-reading/settings`, { data: { auto_read_enabled: false } });
    expect(settings.ok()).toBeTruthy();
    const saved = await context.request.get(`${origin}/api/games/${session.game_id}`);
    expect(saved.ok()).toBeTruthy();
    const body = await saved.json();
    const event = body.current_event as { event_id: string; revision: number; delivery_notice?: { code: string }; story_date: string; event_description: string; options: Array<{ text: string }> };
    // A prior attempt reaches settlement only after the owned UI/reload checks.
    // If its POST committed but readback failed, validate that exact receipt
    // instead of trying to render an already-cleared first-day event.
    if (!event && testInfo.retry > 0) {
      expect(delivery?.details?.event_id).toBeTruthy();
      expect(body.constraint_level).toBe('master');
      expect(body.player_state.timeline.day_index).toBe(1);
      const settled = body.player_state.day_history.at(-1);
      expect(settled).toEqual(expect.objectContaining({
        event_id: delivery?.details?.event_id, day_index: 0,
        story_date: '1421-04-15', choice_option_index: 0,
      }));
      expect(settled.options).toHaveLength(3);
      expect(settled.event_description).toContain('于谦');
      return;
    }
    if (delivery?.details?.delivery_mode === 'safe_first_day') {
      expect(event.delivery_notice?.code).toBe('SAFE_FIRST_DAY_FALLBACK');
    } else {
      expect(event.delivery_notice).toBeFalsy();
    }
    expect(event.options).toHaveLength(3);
    expect(event.story_date).toBe("1421-04-15");
    expect(event.event_description).toContain("于谦");
    expect(body.constraint_level).toBe("master");
    const paragraphs = event.event_description.split(/\n\s*\n/).filter(Boolean);
    expect(paragraphs.length).toBeGreaterThanOrEqual(2);
    for (let visit = 0; visit < 2; visit += 1) {
      if (visit === 0) await page.goto(`/play?gameId=${session.game_id}`);
      else await page.reload();
      const storyRegion = page.getByRole('region', { name: '故事正文' });
      await expect(storyRegion).toContainText(paragraphs[0]);
      await page.getByRole('button', { name: '收起故事正文' }).click();
      await expect(storyRegion).toBeHidden();
      const expand = page.getByRole('button', { name: '查看故事正文' });
      await expect(expand).toBeVisible();
      await expand.click();
      await expect(storyRegion).toContainText(paragraphs[0]);
      for (const [index, option] of event.options.entries()) {
        const choice = page.getByRole('button', { name: `选择 ${index + 1}：${option.text}` });
        await expect(choice).toBeVisible();
        await expect(choice).toBeEnabled();
      }
      if (event.delivery_notice?.code === 'SAFE_FIRST_DAY_FALLBACK') {
        await expect(page.getByText('已使用简短开场继续游戏', { exact: true })).toBeVisible();
      }
    }
    if (screenshotPath) await page.screenshot({ path: screenshotPath, fullPage: true });
    // Choice settlement is model-free for daily games. Verify it after both
    // browser visits, without starting an unbounded next-story provider call.
    const choice = await context.request.post(`${origin}/api/games/${session.game_id}/choice-sync`, {
      data: { option_index: 0, event_id: event.event_id, revision: event.revision },
    });
    expect(choice.ok()).toBeTruthy();
    expect((await choice.json()).next_timeline.day_index).toBe(1);
    const resumed = await context.request.get(`${origin}/api/games/${session.game_id}`);
    expect(resumed.ok()).toBeTruthy();
    const resumedBody = await resumed.json();
    expect(resumedBody.player_state.timeline.day_index).toBe(1);
    expect(resumedBody.player_state.day_history.at(-1).event_id).toBe(event.event_id);
  });

  test('requires model quality acceptance before release', async () => {
    const reportPath = process.env.MODEL_SMOKE_REPORT;
    test.skip(!reportPath, 'MODEL_SMOKE_REPORT is only set by the protected model-smoke flow');
    const report = JSON.parse(fs.readFileSync(reportPath as string, 'utf8'));
    expect(report.status).toBe('passed');
    expect(report.checks).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ name: 'text_generation_and_constraints', outcome: 'passed' }),
        expect.objectContaining({
          name: 'daily_opening_delivery', outcome: 'passed',
          details: expect.objectContaining({ delivery_mode: 'model', option_source: 'model', persisted: true }),
        }),
        expect.objectContaining({ name: 'story_origin_generation', outcome: 'passed' }),
        expect.objectContaining({
          name: 'story_import_continuation', outcome: 'passed',
          details: expect.objectContaining({ chapters: 2, continuity_matched: true }),
        }),
        expect.objectContaining({ name: 'image_generation_persistence_and_resource', outcome: 'passed' }),
        expect.objectContaining({ name: 'tts_generation_persistence_and_playability', outcome: 'passed' }),
        expect.objectContaining({ name: 'daily_world_projection_persistence', outcome: 'passed' }),
      ]),
    );
    expect(report.model_events.count).toBeGreaterThan(0);
    expect(report.model_events.fallback_count).toBe(0);
    expect(report.model_events.unknown_error_count).toBe(0);
  });
});

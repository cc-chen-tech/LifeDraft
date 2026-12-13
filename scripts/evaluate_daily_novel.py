"""Paired daily-novel evaluation. Run with python -m scripts.evaluate_daily_novel."""

import argparse
import json
import os
import secrets
from pathlib import Path

from config.prompts.story_prompts import (
    build_daily_story_mode_constraint,
    get_options_only_prompt,
    get_round_event_prompt,
)
from src.ai.models import EventOption, GameEvent
from src.game.daily_timeline import build_daily_timeline
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.state import PlayerState

VISION = "开一家旧钟表修理铺"
DAYS = 30


def initial_state() -> PlayerState:
    return PlayerState(
        timeline=build_daily_timeline(start_date="2026-01-01", day_index=0),
        player_name="陈澄",
        life_vision=VISION,
        age=28,
        narrative_style_id="chinese_domestic_realism",
        character_settings={
            "name": "陈澄",
            "era": {"year": 2026, "era_description": "当代中国"},
            "world": {"world_description": "江南小镇，临街的老钟表铺即将歇业"},
            "traits": {"traits_description": "自尊心强，很少向家人求助"},
            "core_conflict": "想独立又怕母亲孤单",
            "relationships": {"key_people": [{"name": "周芸", "role": "母亲"}]},
        },
    )


def fixture() -> list[GameEvent]:
    events = []
    for day in range(1, DAYS + 1):
        if day == 1:
            story = "陈澄买好了回乡的车票。母亲周芸打来电话，问他什么时候回来。"
            texts = ["告诉母亲我已买好车票", "瞒着母亲我买票的事", "退掉车票"]
        else:
            story = f"陈澄拿起第{day}号修理单，表主想知道什么时候能来取。"
            texts = [f"先修第{day}号表", "向表主说明情况", "请母亲帮忙"]
        events.append(
            GameEvent(
                event_id=f"fixture-{day}",
                event_description=story,
                options=[EventOption(text=t, effects={}) for t in texts],
            )
        )
    return events


def fork_texts(opening: GameEvent) -> tuple[str, str]:
    left, right = (option.text.strip() for option in opening.options[:2])
    if not left or not right or left in right or right in left:
        raise ValueError("Opening needs two distinct, independently recognizable actions")
    return left, right


def replay(events: list[GameEvent]) -> dict:
    """Hold later scenes, choice indices and resources constant in the built-in pair."""
    if len(events) != DAYS or len({e.event_id for e in events}) != DAYS:
        raise ValueError("Replay needs 30 distinct events")
    forks = fork_texts(events[0])
    vision, memory, leaks = [0, 0], [0, 0], [0, 0]
    for branch in (0, 1):
        state = initial_state()
        for index, event in enumerate(events):
            context = state.to_prompt_context()
            settings = state.character_settings
            prose = get_round_event_prompt(context, "zh", 0, "", settings)
            prose += build_daily_story_mode_constraint(context, settings, "zh")
            options = get_options_only_prompt(event.event_description, context, settings, "zh")
            vision[branch] += int(VISION in prose and VISION in options)
            if index:
                memory[branch] += int(forks[branch] in prose)
                leaks[branch] += int(forks[1 - branch] in prose)
            state = project_daily_choice(
                state, event, option_index=branch if index == 0 else 0
            ).state
    return {
        "mode": "offline",
        "days": DAYS,
        "vision_in_both": vision,
        "branch_memory": memory,
        "crossovers": leaks,
    }


RUBRIC = """# 双线盲读记录
先分别读完两份正文。第 3、10、20、30 天各记一次判断，并摘录最能支持判断的一处动作或一句话。
每项 1–5 分，1 表示缺失或矛盾，3 表示可以辨认，5 表示自然且持续影响后文。

- 主角的欲望与行为变化是否可信？
- 配角有没有为了自己的目的采取行动？
- 早期决定是否通过后果改变了后来可选的路？
- 伏笔有没有得到回应，或者改变你对前文的理解？
- 紧张、安静、余波是否有节奏变化？
- 对话有没有潜台词？人物视角是否稳定？

最后反推两篇各自的首次选择，写下最想继续读哪篇及原因。提交后再核对选择记录。
"""


def export_pair(output: Path, stories: list[list[dict]]) -> None:
    first = secrets.randbelow(2)
    key = {"A": first, "B": 1 - first}
    blind = output / "blind"
    blind.mkdir()
    for label, branch in key.items():
        text = "\n\n".join(
            f"第{day}天\n\n{record['event_description']}"
            for day, record in enumerate(stories[branch], 1)
        )
        (blind / f"{label}.txt").write_text(text, encoding="utf-8")
    (blind / "rubric.md").write_text(RUBRIC, encoding="utf-8")
    (output / "key.json").write_text(json.dumps(key), encoding="utf-8")


def generate_pair(output: Path) -> None:
    """Run the production prose and memory paths with isolated on-disk checkpoints."""
    if not os.getenv("OPENAI_API_KEY", "").strip() or os.getenv(
        "E2E_DETERMINISTIC_STORY", ""
    ).lower() in {"true", "yes", "on", "1"}:
        raise RuntimeError("Live mode requires OPENAI_API_KEY and no deterministic provider")
    from src.ai.generator import EventGenerator
    from src.game.game_loop import GameLoop

    output.mkdir(mode=0o700, parents=True)
    loop = GameLoop(language="zh", ai_generator=EventGenerator(use_cache=False))
    try:
        state = loop.start_new_game(initial_state().to_dict())
        opening = loop.generate_round_event()
        if not opening or opening.delivery_notice:
            raise RuntimeError("Missing or degraded opening")
        fork_texts(opening)
        histories = []
        for branch in (0, 1):
            loop.player_state = state.model_copy(deep=True)
            checkpoint = output / f"branch-{branch}.json"

            def save() -> bool:
                temporary = checkpoint.with_suffix(".tmp")
                temporary.write_text(loop.player_state.model_dump_json(), encoding="utf-8")
                temporary.replace(checkpoint)
                return True

            loop._daily_postprocess_persist_callback = save
            for index in range(DAYS):
                event = opening if index == 0 else loop.generate_round_event()
                if not event or event.delivery_notice:
                    raise RuntimeError(f"Missing or degraded story on day {index + 1}")
                selected = (
                    branch
                    if index == 0
                    else next((i for i, opt in enumerate(event.options) if opt.likely_choice), 0)
                )
                loop.player_state = project_daily_choice(
                    loop.player_state, event, option_index=selected
                ).state
                loop.current_event = None
                # Finish extraction before the next day so readers compare settled stories.
                loop._process_daily_record(event.event_id)
                if loop.player_state.day_history[-1]["postprocessing_status"] != "complete":
                    raise RuntimeError(f"Postprocessing failed on day {index + 1}")
            histories.append(loop.player_state.day_history)
        export_pair(output, histories)
    finally:
        loop._daily_postprocessor.shutdown(wait=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--live", type=Path, help="Spend provider tokens and write a new directory")
    modes.add_argument("--replay", type=Path, help="JSON array of 30 fictional GameEvents")
    args = parser.parse_args()
    if args.live:
        generate_pair(args.live)
        return
    events = (
        [GameEvent.model_validate(item) for item in json.loads(args.replay.read_text("utf-8"))]
        if args.replay
        else fixture()
    )
    report = replay(events)
    print(json.dumps(report))
    if (
        report["vision_in_both"] != [DAYS] * 2
        or report["branch_memory"] != [DAYS - 1] * 2
        or any(report["crossovers"])
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

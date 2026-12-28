"""No-mock contracts for evidence-grounded life summaries."""

import pytest

from src.services.life_summary_grounding import (
    build_grounded_fallback,
    build_life_summary_prompt,
    evidence_prompt,
    validate_or_fallback_life_summary,
)

from src.services.life_summary_parts import split_history

pytestmark = [pytest.mark.unit]


STORY_HISTORY = [
    {
        "week": 0,
        "round": 0,
        "story_text": "林晓开始调查教育产品的隐私风险。",
        "choice_text": "先核对用户授权记录",
    },
    {
        "week": 1,
        "round": 1,
        "story_text": "团队讨论是否以母亲名义注册公司来规避竞业限制，法律风险尚未确认。",
        "choice_text": "暂停注册并咨询专业人士",
    },
    {
        "week": 2,
        "round": 2,
        "story_text": "一份记录称陆一鸣是顾问，另一份记录仍把他的身份列为待核实。",
        "choice_text": "保留冲突记录",
    },
    {
        "week": 3,
        "round": 2,
        "story_text": "林晓决定暂缓招标，继续核对注册材料和父亲的诊疗信息。",
        "choice_text": "继续查证",
    },
]


def test_prompt_uses_exact_range_evidence_rules_and_no_resource_metrics() -> None:
    prompt = build_life_summary_prompt(STORY_HISTORY, start_week=1, end_week=4)

    assert "第1-4周" in prompt
    assert "只使用下方故事证据" in prompt
    assert "冲突" in prompt and "未决" in prompt
    assert "规避竞业" in prompt and "合规" in prompt
    for removed_metric in ("当前精力", "当前情绪", "当前学识", "当前财富"):
        assert removed_metric not in prompt


def test_prompt_bounds_long_history_while_retaining_every_chapter() -> None:
    long_history = [
        {
            "week": week,
            "round": 0,
            "story_text": f"第{week + 1}周故事证据 " + "细节" * 1_000,
            "choice_text": f"第{week + 1}周选择",
        }
        for week in range(100)
    ]

    prompts = [evidence_prompt(part, final=False) for part in split_history(long_history)]
    assert len(prompts) > 1
    assert all(len(p) <= 25_000 for p in prompts)
    prompt = "".join(prompts)
    assert prompt.count("细节") == 100_000
    assert "第1周" in prompt
    assert "第100周选择" in prompt
    for week in range(1, 101):
        assert f"第{week}周故事证据" in prompt
        assert f"第{week}周选择" in prompt
    assert "完整事件正文保存在原始记录中" not in prompt
    assert "..." not in prompt


def test_unsafe_provider_summary_falls_back_to_grounded_exact_range() -> None:
    unsafe = (
        "半年不到，林晓通过母亲名义注册找到了合规路径。"
        "陆一鸣确定是导师，财富达到19.9万元，学识95。"
    )

    result = validate_or_fallback_life_summary(
        unsafe,
        STORY_HISTORY,
        start_week=1,
        end_week=4,
    )

    assert result.startswith("第1-4周：")
    assert "半年" not in result
    assert "合规路径" not in result
    assert "19.9" not in result
    assert "学识95" not in result
    assert "身份列为待核实" in result
    assert result.endswith(("。", "！", "？"))
    assert "..." not in result


def test_provider_history_dump_falls_back_to_a_compact_summary() -> None:
    """A life summary must aggregate history instead of replaying every round."""
    history = [
        {
            "week": week,
            "round": week % 3,
            "story_text": f"第{week + 1}周影院改造事件：" + ("现场细节" * 200),
            "choice_text": f"第{week + 1}周选择：确认本周安排",
        }
        for week in range(9)
    ]
    provider_dump = "\n".join(f"{entry['story_text']}\n{entry['choice_text']}" for entry in history)

    result = validate_or_fallback_life_summary(
        provider_dump,
        history,
        start_week=1,
        end_week=9,
    )

    assert result.startswith("第1-9周：")
    assert result != provider_dump
    assert len(result) <= len(provider_dump) // 4
    assert result.endswith(("。", "！", "？"))
    assert "..." not in result


def test_safe_grounded_provider_summary_is_preserved() -> None:
    safe = (
        "第1-4周，林晓围绕隐私风险、注册材料和招标安排持续查证。"
        "陆一鸣的身份记录仍有冲突，团队没有把相关法律风险视为已经解决。"
    )

    assert (
        validate_or_fallback_life_summary(
            safe,
            STORY_HISTORY,
            start_week=1,
            end_week=4,
        )
        == safe
    )


def test_tracked_wealth_or_exact_balance_summary_falls_back_even_when_evidenced() -> None:
    history = [
        {
            "week": 0,
            "round": 0,
            "story_text": "林晓的账户余额达到50000元。",
            "choice_text": "继续储蓄",
        }
    ]

    for tracked_summary in (
        "第1周，林晓的财富达到50000元。",
        "第1周，林晓的账户余额达到50000元。",
        "第1周，林晓的当前财富值有所提升。",
        "第1周，林晓的财富不再增长。",
        "第1周，Lin's wealth did not increase.",
        "第1周，林晓的月薪八千元。",
        "第1周，林晓获得奖金三万元。",
        "第1周，林晓的余额五万元。",
        "第1周，林晓的月薪八千美元。",
        "第1周，林晓获得奖金三万人民币。",
        "第1周，林晓的余额五千欧元。",
    ):
        result = validate_or_fallback_life_summary(
            tracked_summary,
            history,
            start_week=1,
            end_week=1,
        )
        assert result != tracked_summary


def test_qualitative_economic_summary_is_preserved() -> None:
    history = [
        {
            "week": 0,
            "round": 0,
            "story_text": "项目收入有所改善，但家庭仍面临经济压力，消费也更加谨慎。",
            "choice_text": "暂缓非必要开支",
        }
    ]
    summary = "第1周，项目收入有所改善，但家庭仍面临经济压力，消费更加谨慎。"

    assert validate_or_fallback_life_summary(summary, history, start_week=1, end_week=1) == summary


@pytest.mark.parametrize(
    "value_statement",
    (
        "财富不代表幸福",
        "财富不能定义成功",
        "wealth does not define success",
        "wealth cannot measure happiness",
    ),
)
def test_non_metric_wealth_value_summary_is_preserved(value_statement: str) -> None:
    history = [
        {
            "week": 0,
            "round": 0,
            "story_text": value_statement,
            "choice_text": "陪伴家人",
        }
    ]
    summary = f"第1周，{value_statement}。"

    assert validate_or_fallback_life_summary(summary, history, start_week=1, end_week=1) == summary


@pytest.mark.parametrize("lookalike", ("他们讨论二元关系", "他们走过三元桥"))
def test_currency_lookalike_summary_is_preserved(lookalike: str) -> None:
    history = [
        {
            "week": 0,
            "round": 0,
            "story_text": lookalike,
            "choice_text": "继续讨论",
        }
    ]
    summary = f"第1周，{lookalike}。"

    assert validate_or_fallback_life_summary(summary, history, start_week=1, end_week=1) == summary


def test_deterministic_fallback_uses_source_excerpts_without_metrics_or_legal_endorsement() -> None:
    result = build_grounded_fallback(STORY_HISTORY, start_week=1, end_week=4)

    assert result.startswith("第1-4周：")
    assert "林晓开始调查教育产品的隐私风险" in result
    assert "相关做法存在争议与风险" in result
    assert "合规路径" not in result
    for removed_metric in ("精力", "情绪", "学识", "财富"):
        assert removed_metric not in result


def test_long_chapters_keep_the_turning_point_and_the_choice() -> None:
    history = [
        {
            "week": i,
            "story_text": "清晨，他打开了窗户。" * 100
            + "他终于收到录取通知。"
            + "夜幕降临。" * 100,
            "choice_text": "带上录取通知前往学校",
        }
        for i in range(60)
    ]
    prompt = "".join(p.text for p in split_history(history))
    assert prompt.count("他终于收到录取通知。") == 60
    assert prompt.count("带上录取通知前往学校") == 60


def test_partial_fallback_is_identified_as_excerpts() -> None:
    history = [{"week": i, "story_text": f"他去第{i + 1}家学校报名。"} for i in range(20)]
    result = build_grounded_fallback(history, 1, 20)
    assert "历史摘录" in result
    assert "经济处境" not in result
    assert "第1家学校" in result and "第20家学校" in result


def test_short_event_leaves_room_for_the_complete_choice_in_a_long_history() -> None:
    history = [
        {
            "week": i // 7,
            "story_text": "他等了很久，终于等到这一天。她离开了。",
            "choice_text": "告别同伴，去外地和张萍会合",
        }
        for i in range(672)
    ]
    prompt = "".join(p.text for p in split_history(history))
    assert prompt.count("告别同伴，去外地和张萍会合") == 672


def test_fallback_keeps_choice_only_history_without_inventing_an_event() -> None:
    history = [{"week": 0, "choice_text": "搬去学校附近"}]
    result = build_grounded_fallback(history, 1, 1)
    assert "搬去学校附近" in result
    assert "经济处境" not in result


@pytest.mark.parametrize(
    "claim", ("历时三年", "历时数月", "历时十周", "整理了1份资料", "第8周才启程")
)
def test_range_labels_do_not_authorize_invented_durations_or_numbers(claim):
    history = [{"week": 0, "story_text": "她核实了档案。"}]
    assert claim not in validate_or_fallback_life_summary(claim, history, 1, 1)


def test_fallback_does_not_publish_unsafe_original_clauses():
    history = [
        {
            "week": 0,
            "story_text": "当前精力80，学识75。她选择了完全合法的合规路径。她回家陪伴父亲。",
            "choice_text": "情绪+10",
        }
    ]
    result = build_grounded_fallback(history, 1, 1)
    assert "陪伴父亲" in result
    assert all(word not in result for word in ("精力", "学识", "情绪", "完全合法", "合规路径"))


def test_life_summary_allows_narrative_mentions_of_emotion():
    history = [{"week": 0, "story_text": "看到朋友，她的情绪平复了许多。"}]
    text = "在朋友的陪伴下，她的情绪平复了许多。"
    assert validate_or_fallback_life_summary(text, history, 1, 1) == text


def test_absolute_week_is_not_a_duration_and_dates_are_not_quantities():
    history = [{"week": 8, "day_index": 56, "story_date": "2026-11-03", "story_text": "恢复上课。"}]
    for value in ("第九周，恢复上课。", "2026年11月3日，恢复上课。", "第57天，恢复上课。"):
        assert validate_or_fallback_life_summary(value, history, 9, 9) == value
    for value in (
        "共用了九周才恢复上课。",
        "第九十周才恢复上课。",
        "整理了57份资料。",
        "借来2026本书。",
    ):
        assert validate_or_fallback_life_summary(value, history, 9, 9) != value


@pytest.mark.parametrize(
    "value",
    (
        "资料不足，无法生成总结。",
        "请提供完整的故事内容。",
        "...",
        "历时一百天。",
        "这4周平静地度过了。",
    ),
)
def test_refusals_and_other_invalid_completions_are_not_valid_summaries(value):
    history = [{"week": 0, "story_text": "她恢复上课。"}]
    assert validate_or_fallback_life_summary(value, history, 1, 1) != value


def test_migration_preserves_non_mirrored_chapters_and_missing_continuations():
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    legacy = {
        "week": 2,
        "round_history": [{"week": 1, "round": 0, "event_description": "重逢。"}],
        "story_history": [
            {"week": 0, "round": 2, "story": "旧城告别。", "choice": "寄信"},
            {"week": 1, "round": 0, "story": "重逢。", "continuation": "去公园散步。"},
        ],
        "decision_history": [{"week": 1, "round": 0, "event": "重逢...", "choice": "拥抱"}],
    }
    state = migrate_legacy_state(legacy)
    state["day_history"].append({"day_index": 8, "event_description": "共同回家。"})
    state["timeline"]["day_index"] = 9
    entries = life_history(state)
    assert [e["story_text"] for e in entries] == [
        "旧城告别。",
        "重逢。\n去公园散步。",
        "共同回家。",
    ]
    assert [e["choice_text"] for e in entries] == ["寄信", "拥抱", ""]
    assert life_history(state, 1) == entries[1:]


def test_first_new_daily_choice_keeps_old_unmirrored_story_only_save():
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    state = migrate_legacy_state(
        {
            "week": 2,
            "story_history": [{"week": 0, "round": 0, "story": "她结识了李红。"}],
        }
    )
    state["day_history"].append({"day_index": 14, "event_description": "李红离开了。"})
    state["timeline"]["day_index"] = 15
    assert [e["story_text"] for e in life_history(state)] == ["她结识了李红。", "李红离开了。"]


@pytest.mark.parametrize("quantity", (1, 2026, 9, 18))
def test_parent_does_not_turn_calendar_labels_or_transitions_into_facts(quantity):
    from src.services.life_summary_grounding import validated_summary
    from src.services.life_summary_parts import Evidence

    child = Evidence(
        1, 1, "第1周：第1周，2026年9月1日，她收到了来信。；转场：18点，夜幕降临。", ("child",)
    )
    assert validated_summary(f"她收到了{quantity}封信。", child) is None


def test_common_chinese_day_expressions_do_not_inflate_the_range():
    history = [
        {
            "week": 0,
            "day_index": 0,
            "story_date": "2026-09-01",
            "story_text": "她在车站与李明告别。",
        }
    ]
    for time in ("这一天", "第一天", "九月一日", "2026年", "9月1日"):
        text = f"{time}，她在车站与李明告别。"
        assert validate_or_fallback_life_summary(text, history, 1, 1) == text
    for text in ("**抱歉，我无法总结。**", "历时一百天。", "第八天，李明离开。"):
        assert validate_or_fallback_life_summary(text, history, 1, 1) != text


def test_migrated_continuation_only_record_recovers_the_original_unless_edited():
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    state = migrate_legacy_state(
        {
            "round_history": [
                {"week": 0, "round": 1, "story_continuation": "后来她走了。", "choice": "离开"}
            ],
            "story_history": [{"week": 0, "round": 1, "story": "她到达了车站。"}],
        }
    )
    (entry,) = life_history(state)
    assert entry["story_text"] == "她到达了车站。\n后来她走了。"
    state["day_history"][0]["event_description"] = "她改乘了渡轮。"
    assert life_history(state)[0]["story_text"] == "她改乘了渡轮。"


def test_calendar_date_components_from_different_years_cannot_be_recombined():
    history = [
        {"week": 0, "day_index": 0, "story_date": "2026-12-31", "story_text": "抵达车站。"},
        {"week": 0, "day_index": 1, "story_date": "2027-01-01", "story_text": "离开车站。"},
    ]
    text = "2027年12月31日，她离开了车站。"
    assert validate_or_fallback_life_summary(text, history, 1, 1) != text


def test_overflow_does_not_leave_the_model_a_single_punctuation_mark():
    from src.services.life_summary_parts import EVIDENCE_MAX_CHARS, Evidence, pack

    original = "书" * EVIDENCE_MAX_CHARS + "。"
    parts = pack([Evidence(1, 1, original)])
    assert "".join(p.text for p in parts) == original
    assert all("书" in p.text and len(p.text) <= EVIDENCE_MAX_CHARS for p in parts)


def test_short_daily_window_cannot_be_extended_to_a_full_week_even_after_reduction():
    from dataclasses import replace
    from src.services.life_summary_grounding import validated_summary

    history = [
        {"week": 0, "day_index": 0, "story_date": "2026-12-31", "story_text": "抵达车站。"},
        {"week": 0, "day_index": 1, "story_date": "2027-01-01", "story_text": "离开车站。"},
    ]
    (window,) = split_history(history)
    parent = replace(
        window, text="第1周：2026年12月31日抵达，2027年1月1日离开。", sources=("first",)
    )
    for item in (window, parent):
        for claim in ("她整整等了七天。", "她等了一周。", "2027年十二月三十一日，她离开车站。"):
            assert validated_summary(claim, item) is None
        assert validated_summary("2027年一月一日，她离开车站。", item)


@pytest.mark.parametrize("month", ("九月", "9月", "2026年九月", "2026年9月"))
def test_a_supported_calendar_month_can_survive_reduction_without_becoming_a_quantity(month):
    from src.services.life_summary_grounding import validated_summary
    from src.services.life_summary_parts import Evidence

    (window,) = split_history([
        {"week": 0, "day_index": 0, "story_date": "2026-09-15", "story_text": "小云修好水泵。"}
    ])
    text = f"{month}，小云修好水泵。"
    assert validated_summary(text, window) == text
    parent = Evidence(1, 1, f"第1周：{text}", sources=("child",))
    assert validated_summary(text, parent) == text
    for claim in ("她修了9台水泵。", "修了9个月。", "历时九月。", "她在十月修好了水泵。"):
        assert validated_summary(claim, parent) is None
        assert validated_summary(claim, window) is None


def test_calendar_month_cannot_be_moved_to_another_source_year():
    from src.services.life_summary_grounding import validated_summary
    from src.services.life_summary_parts import Evidence

    parent = Evidence(1, 1, "2026年12月抵达，2027年1月离开。", sources=("child",))
    assert validated_summary("2027年一月，她离开车站。", parent)
    assert validated_summary("2027年12月，她离开车站。", parent) is None
    assert validated_summary("2026年1月，她抵达车站。", parent) is None


def test_partial_dates_use_calendar_pairs_instead_of_substrings():
    from src.services.life_summary_grounding import validated_summary
    from src.services.life_summary_parts import Evidence

    parent = Evidence(1, 1, "11月2日她离开车站。", sources=("child",))
    assert validated_summary("十一月二日，她离开车站。", parent)
    assert validated_summary("1月2日，她离开车站。", parent) is None


def test_narrative_energy_and_knowledge_are_not_scores_in_either_language():
    from src.services.life_summary_grounding import validated_summary
    from src.services.life_summary_parts import Evidence

    for language, text in (
        ("zh", "她把精力放在修理水泵上，学识日渐丰富。"),
        ("zh", "她把精力放在修好80号水泵上。"),
        ("zh", "她把精力都投入到一个项目中。"),
        ("en", "She put her energy into repairing pumps and shared her knowledge."),
        ("en", "She used her energy to repair 80 pumps."),
    ):
        assert validated_summary(text, Evidence(1, 1, text), language=language) == text


@pytest.mark.parametrize("metric", (
    "她的精力恢复到了80。", "他的学识为80分。", "情绪+80。", "当前精力很低。",
    "精力下降至80。", "精力只剩下80点。", "精力达80。", "学识从80降到了零。",
    "学识增加了五点。", "精力值较低。", "Energy +80.", "Her knowledge rose to 80.",
    "Mood: 80.", "She has 80 energy points.",
))
def test_metric_values_remain_forbidden_even_when_the_number_is_in_the_story(metric):
    from src.services.life_summary_grounding import validated_summary
    from src.services.life_summary_parts import Evidence

    assert validated_summary(metric, Evidence(1, 1, "他在80号门牌前停下。")) is None


def test_invalidated_day_cannot_reappear_through_a_weekly_mirror():
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    state = migrate_legacy_state({
        "round_history": [{"week": 0, "round": 0, "event_description": "旧城相会。", "choice": "留下"}],
    })
    state["day_history"][0]["status"] = "superseded"
    assert life_history(state) == life_history(state, for_review=True) == []


def test_native_import_and_weekly_mirrors_prefer_full_prose_over_an_event_excerpt():
    from src.services.life_history import life_history

    story = "她带上旧琴，踏上渡船。"
    player = {
        "round_history": [{"week": 0, "event": "她带上旧琴"}],
        "story_history": [{"week": 0, "story_text": story, "choice_text": "走水路"}],
        "day_history": [{"day_index": 9, "story_text": "她在船头弹琴。", "choice_text": "再弹一曲"}],
    }
    assert [(row["story_text"], row["choice_text"]) for row in life_history(player)] == [
        (story, "走水路"), ("她在船头弹琴。", "再弹一曲"),
    ]


@pytest.mark.parametrize("alias", [False, True])
def test_migrated_choice_is_not_lost_when_the_legacy_screen_still_shows_that_round(alias):
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    record = {"week": 1, "round": 0, "transition_text": "她走向车站。"}
    record["story_text" if alias else "event_description"] = "小云收到家书。"
    record["choice_text" if alias else "choice"] = "寄回信。"
    original = {
        "week": 1, "current_round": 0, "round_history": [record],
        "current_event_data": {"event_description": "新的选择还未提交。"},
    }
    for player in (original, migrate_legacy_state(original)):
        rows = life_history(player)
        assert len(rows) == 1
        assert rows[0]["story_text"] == "小云收到家书。"
        assert rows[0]["choice_text"] == "寄回信。"
        assert rows[0].get("transition_text") == "她走向车站。"


def test_migrated_day_keeps_original_spacing_and_ignores_a_retracted_turn_at_the_same_position():
    from copy import deepcopy
    from src.game.daily_timeline import migrate_legacy_state
    from src.game.state import PlayerState
    from src.game.daily_enrichment import summary_window
    from src.services.life_history import life_history

    event, sequel = "\t她看到母亲的信。\n", "\n她坐下来。\n"
    state = PlayerState.from_dict(migrate_legacy_state({"round_history": [
        {"week": 0, "event_description": "撤回的旧信。", "choice": "扔掉", "status": "superseded"},
        {"week": 0, "event_description": event, "story_continuation": sequel, "choice": "打开"},
    ]}))
    before = deepcopy(state.day_history)
    (row,) = life_history(state)
    assert event in row["story_text"] and sequel in row["story_text"] and row["choice_text"] == "打开"
    (day,), _ = summary_window(state, 0, 27, False)
    assert day["event_description"] == row["story_text"]
    assert state.day_history == before
    state.day_history[-1]["event_description"] = "她改乘渡轮。"
    assert life_history(state)[0]["story_text"] == "她改乘渡轮。"


def test_retracted_first_projection_does_not_duplicate_the_next_same_day_choice():
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    player = migrate_legacy_state({"round_history": [
        {"week": 0, "event_description": "她拿出画笔。", "choice": "画画"},
        {"week": 0, "event_description": "她取出信纸。", "choice": "写信"},
    ]})
    player["day_history"][0]["status"] = "superseded"
    assert [(row["story_text"], row["choice_text"]) for row in life_history(player)] == [
        ("她取出信纸。", "写信")
    ]

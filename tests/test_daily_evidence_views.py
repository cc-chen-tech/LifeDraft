"""Cross-day references must agree with the edition the reader actually played."""

from copy import deepcopy

import pytest

from config.feature_flags import set_feature
from config.prompts.story_prompts import get_options_only_prompt
from src.ai.daily_opening import validate_daily_first_opening
from src.game.narrative_manager import NarrativeManager
from src.game.world_projection_resolver import resolve_world_context
from tests.story_round_transport import round_settings
from tests.test_daily_original_stakes import _ISSUE, _plan, _shop
from tests.test_daily_writer_ledger import _settled

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def daily_writer():
    with round_settings():
        set_feature("daily_choice_payoff", True)
        set_feature("daily_world_projection_v1", True)
        yield


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("history,expected", [
    ("spoken", False), ("silent", True), ("ambiguous", False), ("missing", False),
])
def test_recollection_uses_the_same_yesterday_as_the_author(lang, history, expected):
    p = _shop()
    latest = p.day_history[-1]
    spoken, silent, callback = (
        ("她说：“我答应了。”", "夜里小店一片漆黑。", "他把茶推回去，低声说：“昨天你答应我了。”")
        if lang == "zh" else
        ('She promised to stay.', "The shop was dark.", 'He pushed the tea away. "You promised yesterday."')
    )
    latest.update(event_description=spoken if history == "spoken" else silent)
    sibling = dict(latest, event_id="other", status="retracted",
                   event_description=silent if history == "spoken" else spoken)
    if history == "ambiguous":
        sibling.update(status="committed", event_description=silent)
    if history == "missing":
        latest["status"] = "superseded"
        sibling["event_description"] = silent
    p.day_history.append(sibling)
    state = p.to_prompt_context()
    before = deepcopy(state)
    found = validate_daily_first_opening(callback, state, {}, lang)
    assert bool(found) == expected
    assert state == before


@pytest.mark.parametrize("case", [
    "withdrawn", "reissued", "moved", "kept", "lag", "off", "wrong_type", "adjacent", "shifted",
])
def test_retracted_projected_deadline_cannot_become_a_world_fact_again(case):
    p = _settled()
    record = p.day_history[0]
    src = {k: record[k] for k in ("day_index", "revision", "event_id")}
    layer = p.world_projection_state
    layer.update(applied_through_day_index=0, pending_from_day_index=None)
    layer["world"]["commitment_updates"] = [
        dict(description="把仓门钥匙交给租户", deadline_week=0, parties=["夏淮"], source=src),
        dict(description="保管原来的借据", parties=["夏淮"]),
    ]
    layer["world"]["location_updates"] = [
        dict(character="夏淮", location="岚溪", source=src)
    ]
    if case in ("withdrawn", "lag", "off"):
        record["status"] = "retracted"
    if case == "reissued":
        record.update(revision=record["revision"] + 1, world_projection_identity=None)
    if case == "moved":
        record.update(event_id="renamed", world_projection_identity=None)
    if case == "wrong_type":
        src["revision"] = True
    if case == "adjacent":
        p.day_history.append(dict(record, status="superseded", revision=99))
    if case == "shifted":
        record["day_index"] = 4
    if case == "lag":
        layer.update(applied_through_day_index=-1, pending_from_day_index=0)
    if case == "off":
        set_feature("daily_choice_payoff", False)
    before = deepcopy(p.to_dict())
    view = resolve_world_context(p)
    model = view.hard_world_model
    text = model.build_constraints_text("zh") + view.soft_context
    for fact in ("把仓门钥匙交给租户", "岚溪"):
        assert (fact in text) == (case in ("off", "kept", "adjacent"))
    assert "保管原来的借据" in text
    assert p.to_dict() == before


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("mode", ["missing_id", "medium", "retired", "secondary", "no_choice"])
def test_any_quoted_terms_include_the_later_amendment(lang, mode):
    p = _shop()
    original = "一人签字即可交付。" if lang == "zh" else "One signature is enough."
    amendment = "即日起改为两人都要签字。" if lang == "zh" else "Both must now sign."
    p.day_history[0]["event_description"] = original
    changed = p.day_history[5]
    changed["event_description"] = "\n\n".join(["风从窗口吹进来。" * 40, amendment, "木桌上满是墨迹。" * 40])
    target = p.pending_storylines[0]
    update = {"action": "continues", "description": _ISSUE}
    if mode != "missing_id":
        update["storyline_id"] = target["storyline_id"]
    else:
        earlier = _shop()
        earlier.pending_storylines = []
        NarrativeManager.process_storyline_updates(earlier, [{"action": "new", "description": _ISSUE}], day_index=0)
        NarrativeManager.process_storyline_updates(earlier, [deepcopy(update)], day_index=5)
        assert earlier.pending_storylines[0]["last_mentioned_day"] == 5
    changed["postprocessing"]["narrative"]["storyline_updates"] = [update]
    if mode == "medium":
        target.update(importance="medium", last_mentioned_day=5, description=_ISSUE)
        for item in p.day_history[6:]:
            item["postprocessing"]["narrative"]["storyline_updates"] = []
    if mode == "secondary":
        p.pending_storylines.insert(0, dict(description="急需付清房租", importance="high", overdue=True))
    if mode == "retired":
        target["status"] = "resolved"
    if mode == "no_choice":
        p.day_history[-1]["choice"] = ""
    state = p.to_prompt_context()
    for out in (str(_plan(p, lang)), get_options_only_prompt("钟声停了。", state, {}, lang)):
        assert original not in out or amendment in out
        if mode in ("medium", "missing_id"):
            assert amendment in out


def test_a_shared_word_does_not_move_an_unidentified_update_to_a_specific_thread():
    p = _shop()
    first = p.day_history[0]["postprocessing"]["narrative"]["storyline_updates"]
    first.append(dict(action="new", description="修理铺与客人的收据纷争"))
    other = p.day_history[4]
    other["event_description"] = "没有说明是哪桩纠纷，账房退回了收据。"
    other["postprocessing"]["narrative"]["storyline_updates"] = [
        dict(action="continues", description="修理铺")
    ]
    before = deepcopy(p.to_dict())
    assert other["event_description"] not in str(_plan(p))
    assert p.to_dict() == before


@pytest.mark.parametrize("mode", ["duplicate_new", "withdrawn_copy", "abbreviated"])
def test_missing_thread_id_resolves_once_against_the_accepted_sequence(mode):
    p = _shop()
    p.pending_storylines = []
    for i, day in enumerate(p.day_history):
        changes = []
        if i == 0 or (mode == "duplicate_new" and i == 2):
            changes = [dict(action="new", description=_ISSUE, importance="high")]
        if i == 5:
            changes = [dict(action="continues", description="修理铺" if mode == "abbreviated" else _ISSUE)]
            day["event_description"] = "改由师徒两人签收。"
        day["postprocessing"]["narrative"]["storyline_updates"] = deepcopy(changes)
        NarrativeManager.process_storyline_updates(p, changes, day_index=i)
    assert len(p.pending_storylines) == 1
    assert p.pending_storylines[0]["last_mentioned_day"] == 5
    if mode != "duplicate_new":
        p.day_history.append(dict(p.day_history[5], event_id="old", status="retracted"))
    before = deepcopy(p.to_dict())
    assert "改由师徒两人签收" in str(_plan(p))
    assert "改由师徒两人签收" in get_options_only_prompt("铺子开了门。", p.to_prompt_context(), {}, "zh")
    assert before == p.to_dict()


def test_a_reopened_question_cannot_inherit_the_expired_threads_name():
    from src.game.daily_timeline import build_daily_timeline
    from src.game.state import PlayerState

    p = PlayerState(player_name="林岚")
    for i in range(96):
        p.timeline = build_daily_timeline(start_date="2026-01-01", day_index=i + 1)
        updates = []
        if i in (0, 92):
            updates.append(dict(action="new", description=_ISSUE, importance="medium"))
        if i == 94:
            updates.append(dict(action="continues", description=_ISSUE))
        NarrativeManager.process_storyline_updates(p, updates, day_index=i)
        p.day_history.append(dict(
            day_index=i, event_id=f"shop-{i}", choice="回店",
            event_description={0: "旧店原来只准师父签收。", 92: "凭一人签名。", 94: "改为双签。"}.get(i, "雨停了。"),
            postprocessing={"narrative": {"storyline_updates": updates}}, postprocessing_status="complete",
        ))
    assert [t["last_mentioned_day"] for t in p.pending_storylines] == [94]
    for output in (str(_plan(p)), get_options_only_prompt("天色转晴。", p.to_prompt_context(), {}, "zh")):
        assert "改为双签" in output
        assert "旧店原来" not in output

"""Listening edits must keep the action on the page and consume the same budget."""
from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest

from config.feature_flags import set_feature
from src.ai.budgets import GenerationCallTracker, resolve_daily_round_budget
from src.ai.story_exceptions import StoryGenerationFailure
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit
_REVIEW = json.dumps({"issues": [], "should_retry": False})
_CONFIRMED = json.dumps({"issues": [], "should_retry": False, "revision_preserved": True})
_OPTIONS = json.dumps({"options": [
    {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
    for i, text in enumerate(("请父亲认领旧物", "把船租给邻村", "留下修好旧船"))
]}, ensure_ascii=False)
_TRANSFER = "母亲签过字，当面把船契交到林岚手上。林岚在船主一栏看到了自己的名字。"
_FINAL = "渡口上的人都下了船。母亲空着两只手，站在堤岸上。"
_BEFORE = "母亲没有在船契上签字，也没有把船契交给林岚。"
_AFTER = "母亲在船契上签字，也把船契交给林岚。"


def shorter(index):
    return f"第{index - 1}声钟响，桨叶拍打河水，船头的人跟着船身轻轻地摇，说话声传到岸边。"


def manuscript(length, transfer=_TRANSFER, final=_FINAL):
    first = "林岚依约到了渡口。"
    filler = "船上的桨叶拍打河水，立在船头的人也跟着船身轻轻地摇，说话声沿着水面一直传到岸边。"
    width, extra = divmod(length - len(first + transfer + final), 30)
    sections = [first]
    for i in range(30):
        phrase = f"第{i + 1}声钟响过，"
        source = (filler * 5)[i:i + width + int(i < extra) - len(phrase) - 1]
        sections.append(phrase + source[:-1] + "水。")
    sections += [transfer, final]
    draft = "\n\n".join(sections)
    assert len("".join(draft.split())) == length
    return draft


def settings():
    set_feature("daily_listening_length", True)
    return resolve_daily_round_budget({"daily_chapter_length": "listen", "timeline": {"version": 2}}, "expert", "zh")


@pytest.mark.parametrize("length", [3273, 3635, 4232])
def test_isolated_replacements_never_move_a_turning_point_or_reorder_paragraphs(length):
    from src.ai.listening_revision import ListeningRevision

    with round_settings():
        budget = settings()
        draft = manuscript(length)
        task = ListeningRevision.for_draft(draft, budget)
        assert task is not None
        assert not ListeningRevision.for_draft(draft, replace(budget, listening=False))
        assert not ListeningRevision.for_draft(draft, replace(budget, language="en"))
        assert not ListeningRevision.for_draft(manuscript(3200), budget)
        assert not ListeningRevision.for_draft(manuscript(2400), budget)
        revised = task.apply(json.dumps({str(i): shorter(i) for i in range(1, 36)}))
        assert 2800 <= len("".join(revised.split())) <= 3200
        old, new = draft.split("\n\n"), revised.split("\n\n")
        assert len(new) == len(old)
        assert old[0] == new[0] and new[-2:] == [_TRANSFER, _FINAL]
        assert all(current in {before, shorter(i)} for i, (before, current) in enumerate(zip(old, new), 1))
        assert task.apply("{}") == task.apply("invalid") == draft
        assert task.apply(json.dumps({"2": "“没有成对的引号。", "-1": shorter(1), "7": shorter(7) + "\n下一段。"})) == draft


@pytest.mark.parametrize("changed", [
    "。" * 31,
    _TRANSFER,
    "系统：" + "门被轻轻推开" * 5 + "。",
    "柜台旁的顾客轻轻皱眉，重新核对修理单上的签名，随后收起手表。",
    "船桨打在水上，屋里的灯光跟着晃。母亲走到舷边，拢紧衣襟，指了指船头。",
])
def test_a_damaged_replacement_cannot_destroy_the_originating_paragraphs(changed):
    from src.ai.listening_revision import ListeningRevision

    with round_settings():
        draft = manuscript(4232)
        task = ListeningRevision.for_draft(draft, settings())
        reply = json.dumps({str(i): changed for i in task.editable})
        assert task.apply(reply) == draft
        if changed.startswith("系统"):
            assert task.apply(json.dumps({"3": "系统：" + shorter(3)})) == draft
        if changed == _TRANSFER:
            assert task.apply(json.dumps({"3": _TRANSFER})) == draft


def test_no_partial_edits_from_an_unsuccessful_shortening_pass_survive():
    from src.ai.listening_revision import ListeningRevision

    with round_settings():
        draft = manuscript(4232)
        task = ListeningRevision.for_draft(draft, settings())
        assert task.apply(json.dumps({"2": shorter(2)})) == draft
        first, rest = manuscript(3273).split("\n\n", 1)
        before, tail = rest.split("\n\n", 1)
        original = _TRANSFER + before[len(_TRANSFER):]
        source = "\n\n".join((first, original, tail))
        bad = "母亲拒绝了林岚，把船契交给父亲，船主一栏改成了父亲的名字。"
        assert ListeningRevision.for_draft(source, settings()).apply(json.dumps({"2": bad})) == source


@pytest.mark.parametrize("echo", [True, False])
def test_prose_and_menu_see_the_same_shortened_story_after_a_failed_edit(echo):
    draft = manuscript(3273)
    table = json.dumps({str(i): shorter(i) for i in range(2, 31)}, ensure_ascii=False)
    recovered = manuscript(3017)
    responses = [draft, "{}", recovered] if echo else [draft, table]
    review = _REVIEW if echo else _CONFIRMED
    with round_settings(), round_transport(*responses, review, _OPTIONS) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        story = generate(**args).event_description
    assert len(requests) == len(responses) + 2
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (len(responses), 1, 1)
    assert chunks == [story] and _TRANSFER in story and story.endswith(_FINAL)
    assert 2800 <= len("".join(story.split())) <= 3200
    assert requests[1].get("response_format") == {"type": "json_object"}
    assert "精编" in requests[1]["messages"][1]["content"]
    if echo:
        assert requests[2].get("response_format") is None
        assert "2026年上海" in requests[2]["messages"][1]["content"]
        assert _TRANSFER in requests[2]["messages"][1]["content"]
        assert story == recovered
    assert _TRANSFER in requests[-1]["messages"][1]["content"]


@pytest.mark.parametrize("decision", [
    _REVIEW, "{}", '{"issues": [], "revision_preserved": false}',
    '{"issues": [], "revision_preserved": "true"}',
    '{"issues": [], "revision_preserved": false, "revision_preserved": true}',
    '{"issues": [], "revision_preserved": true, "should_retry": true}',
    '{"issues": [{"dimension": "causal", "severity": "CRITICAL"}], "revision_preserved": true}',
    '{"issues": [{"dimension": "causal", "severity": "CRITICAL", "description": "交接相反"}],'
    ' "revision_preserved": true, "should_retry": false}',
])
def test_an_edit_needs_explicit_uncontradicted_confirmation(decision):
    from src.ai.consistency_validator import ConsistencyValidator

    validator = ConsistencyValidator(None)
    result = validator._parse_validation_response(decision, "zh", compare_revision=True)
    assert not result.passed and result.has_critical_issues
    assert all(issue.dimension != "safety" for issue in result.issues)


def test_confirmed_edit_tolerates_an_independent_warning_and_ordinary_reviews_stay_compatible():
    from src.ai.consistency_validator import ConsistencyValidator

    validator = ConsistencyValidator(None)
    decision = json.dumps({
        "issues": [{"dimension": "career", "severity": "WARNING", "description": "称谓可斟酌"}],
        "revision_preserved": True,
    })
    assert validator._parse_validation_response(decision, "zh", compare_revision=True).passed
    assert validator._parse_validation_response(_REVIEW, "zh").passed


@pytest.mark.parametrize("value,explicit", [(False, False), (True, True), ("false", None), (0, None)])
def test_only_a_boolean_revision_decision_can_be_remembered(value, explicit):
    from src.ai.consistency_validator import ConsistencyValidator

    validator = ConsistencyValidator(None)
    reply = json.dumps({"issues": [], "revision_preserved": value})
    assert validator._parse_validation_response(reply, "zh", compare_revision=True).revision_preserved is explicit
    assert validator._parse_validation_response(reply, "zh").revision_preserved is None


def unsigned_manuscript():
    final = "码头响起一阵汽笛。"
    parts = manuscript(3250, "船上的人陆续上了岸。", final).split("\n\n")
    parts[1] = _BEFORE + parts[1][len(_BEFORE):]
    return "\n\n".join(parts), manuscript(3017, _BEFORE, final)


@pytest.mark.parametrize("reply", [('{"2":', "length"), ("", "stop"), ("  ", "length"), ('{"2":', "stop")])
def test_unusable_edit_keeps_the_entire_source_for_the_next_request(reply):
    draft, recovered = unsigned_manuscript()
    with round_settings(), round_transport(draft, reply, recovered, _REVIEW, _OPTIONS) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        story = generate(**args).event_description
    assert requests[1]["response_format"] == {"type": "json_object"}
    retry = requests[2]["messages"][1]["content"]
    assert draft in retry and "2026年上海" in retry and _AFTER not in retry
    assert requests[2].get("response_format") is None
    assert chunks == [story] == [recovered] and _BEFORE in story
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (3, 1, 1)
    assert len(requests) == 5


def test_provider_refusal_is_not_an_empty_listening_edit():
    draft, recovered = unsigned_manuscript()
    with round_settings(), round_transport(draft, 403, recovered, _REVIEW, _OPTIONS) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        with pytest.raises(StoryGenerationFailure) as failure:
            generate(**args)
    assert failure.value.attempts_used == len(requests) == 2
    assert not chunks and tracker.validation_calls == tracker.option_calls == 0


@pytest.mark.parametrize("reply,stopped", [
    (httpx.Response(200, json={"choices": []}), False),
    (httpx.Response(200, json={"choices": [{"finish_reason": "stop"}]}), False),
    (httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]}), False),
    (("", "content_filter"), True),
    (httpx.Response(200, json={"choices": [{"finish_reason": "content_filter"}]}), True),
    (httpx.Response(200, json={"choices": [
        {"finish_reason": "stop", "message": {"content": None, "refusal": "declined"}},
    ]}), True),
])
def test_sdk_edit_distinguishes_malformed_replies_from_refusals(reply, stopped):
    from src.game.daily_timeline import build_daily_timeline
    from src.game.world_model import WorldModel
    from tests.story_provider import provider

    draft, recovered = unsigned_manuscript()
    chunks = []
    with round_settings(), provider(
        (draft, "stop"), reply, (recovered, "stop"), (_CONFIRMED, "stop"), (_OPTIONS, "stop"),
    ) as (generator, calls, events):
        tracker = GenerationCallTracker(settings())
        args = dict(
            player_state={
                "timeline": build_daily_timeline(start_date="2026-08-12", day_index=1),
                "daily_chapter_length": "listen", "player_name": "林岚", "age": 28,
            },
            language="zh", round_number=0, round_context="", world_model=WorldModel(),
            generation_tracker=tracker, stream_callback=chunks.append,
            character_settings={"era": {"year": 2026, "era_description": "2026年上海"}},
        )
        if stopped:
            with pytest.raises(StoryGenerationFailure):
                generator.generate_round_event(**args)
            assert not chunks and len(calls) == 2
            assert tracker.validation_calls == tracker.option_calls == 0
        else:
            story = generator.generate_round_event(**args).event_description
            assert draft in calls[2][0]["messages"][1]["content"]
            assert chunks == [story] == [recovered] and len(calls) == 5
    assert calls[1][0]["response_format"] == {"type": "json_object"}
    assert len(calls) == tracker.total_calls == len(events)
    assert events[1]["error_kind"] == "invalid_output"


@pytest.mark.parametrize("entry", ["prose", "retry", "legacy", "custom"])
@pytest.mark.parametrize("continuation", [False, True])
@pytest.mark.parametrize("reply", [
    ("", "content_filter"),
    httpx.Response(200, json={"choices": [
        {"finish_reason": "stop", "message": {"content": None, "refusal": "declined"}},
    ]}),
])
def test_sdk_refusal_cannot_be_retried_as_an_empty_response(entry, reply, continuation):
    from src.ai.client import AIResponseRefusedError
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.story_service import StoryService
    from src.game.world_model import WorldModel
    from tests.story_provider import provider

    prefix = [("林岚依约到了渡口，还没看见来人", "length")] if continuation else []
    review = [(_REVIEW, "stop")] if entry == "prose" else []
    recovered = "林岚没有签字。"
    if entry == "custom":
        recovered = json.dumps({"story_continuation": recovered, "effects": {}})
    state = {"player_name": "林岚", "age": 28}
    shown = []
    with round_settings(), provider(
        *prefix, reply, (recovered, "stop"), *review, (_OPTIONS, "stop")
    ) as (gen, calls, events):
        set_feature("truncation_recovery", True)
        if entry == "prose":
            with pytest.raises(StoryGenerationFailure) as failure:
                gen.generate_round_event(state, "zh", 0, "", world_model=WorldModel(), stream_callback=shown.append)
            assert isinstance(failure.value.__cause__, AIResponseRefusedError)
        elif entry == "legacy":
            with pytest.raises(ValueError, match="Event provider request failed") as failure:
                gen.generate_event(state, "zh", stream_callback=shown.append)
            assert isinstance(failure.value.__cause__, AIResponseRefusedError)
        elif entry == "custom":
            with pytest.raises(StoryContinuationFailure, match="Custom choice provider request failed") as failure:
                StoryService(gen, "zh").generate_custom_choice_result("林岚到渡口。", "查看船契。")
            assert isinstance(failure.value.__cause__, AIResponseRefusedError)
        else:
            with pytest.raises(AIResponseRefusedError):
                gen.ai_client.call_with_retry("system", "story", retry_count=4)
    assert not shown and len(calls) == len(events) == len(prefix) + 1
    assert events[-1]["continuation_index"] == int(continuation)


@pytest.mark.parametrize("day", [0, 1])
@pytest.mark.parametrize("reply", [
    ("", "content_filter"),
    httpx.Response(200, json={"choices": [
        {"finish_reason": "stop", "message": {"content": None, "refusal": "declined"}},
    ]}),
])
def test_sdk_refusal_uses_an_approved_story_without_reopening_generation(day, reply):
    from src.game.daily_timeline import build_daily_timeline
    from src.game.world_model import WorldModel
    from tests.story_provider import provider
    from tests.test_safety_delivery import _DRAFT, _REVISED, _OPTIONS as menu

    invalid = json.loads(menu)
    invalid["options"][0]["effects"]["mood"] = 50
    shown = []
    with round_settings(), provider(
        (_DRAFT, "stop"), (_REVIEW, "stop"), (json.dumps(invalid), "stop"), reply,
        (_REVISED, "stop"), (_REVIEW, "stop"), (menu, "stop"),
    ) as (gen, calls, _):
        set_feature("protect_narrative_candidates", False)
        state = {
            "timeline": build_daily_timeline(start_date="2026-08-12", day_index=day),
            "player_name": "林岚", "age": 28,
        }
        event = gen.generate_round_event(state, "zh", 0, "", world_model=WorldModel(), stream_callback=shown.append)
    assert len(calls) == 4 and shown == [event.event_description] == [_DRAFT]


@pytest.mark.parametrize("choices,expected", [
    ([{"delta": {"refusal": "declined"}, "finish_reason": "stop"}], "refused"),
    ([{"finish_reason": "content_filter"}], "finish reason"),
    ([{"finish_reason": "content_filter"}, {"finish_reason": "stop"}], "Invalid response after finish"),
    ([{"finish_reason": "content_filter", "delta": {"content": ["incomplete"]}}], "Invalid response delta"),
    ([{"delta": {"refusal": "declined", "content": ["incomplete"]}}], "Invalid response delta"),
])
def test_sdk_streamed_refusal_is_not_an_empty_answer_to_retry(choices, expected):
    from src.ai.client import AIResponseRefusedError
    from tests.story_provider import provider

    frames = [{"choices": [choice]} for choice in choices]
    frames.append({"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}})
    reply = httpx.Response(
        200, headers={"content-type": "text/event-stream"},
        text="".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n",
    )
    shown = []
    with provider(reply, ("林岚没有签字。", "stop")) as (gen, calls, events):
        with pytest.raises(AIResponseRefusedError, match=expected):
            gen.ai_client.call_with_retry("system", "story", stream_callback=shown.append)
    assert len(calls) == 1 and not shown
    if not expected.startswith("Invalid"):
        assert events[0]["total_tokens"] == 11


@pytest.mark.parametrize("stop", [
    {"delta": {"refusal": "declined"}},
    {"finish_reason": "content_filter"},
    {"delta": {"content": "未通过的片段"}, "finish_reason": "content_filter"},
])
@pytest.mark.parametrize("end", ["disconnect", "error", "done"])
def test_sdk_refusal_survives_error_frames_or_a_lost_connection(stop, end):
    from src.ai.client import AIResponseRefusedError
    from tests.story_provider import provider

    class ResponseStream(httpx.SyncByteStream):
        def __iter__(self):
            message = json.dumps({"choices": [{"index": 0, **stop}]})
            yield f"data: {message}\n\n".encode()
            if end == "disconnect":
                raise httpx.RemoteProtocolError("upstream-detail")
            if end == "error":
                yield b'data: {"error":{"message":"upstream-detail"}}\n\n'
            yield b"data: [DONE]\n\n"

    reply = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=ResponseStream())
    shown = []
    with provider(reply, ("林岚没有签字。", "stop")) as (gen, calls, _):
        with pytest.raises(AIResponseRefusedError) as exc:
            gen.ai_client.call_with_retry("system", "story", stream_callback=shown.append)
    assert len(calls) == 1 and not shown
    assert "upstream-detail" not in str(exc.value)


def ownership_edits(draft):
    # Offer no alternative that can bypass the semantic comparison.
    # This cut is locally plausible, but changes whether the deed was signed.
    source = draft.split("\n\n")[1]
    assert source.startswith(_BEFORE)
    return json.dumps({"2": _AFTER + source[-27:]}, ensure_ascii=False)


@pytest.mark.parametrize("decision", [_REVIEW, '{"issues": [], "revision_preserved": false}'])
@pytest.mark.parametrize("recheck_reply", [_CONFIRMED, _REVIEW])
def test_changed_ownership_is_discarded_before_full_shortening_and_recheck(decision, recheck_reply):
    draft, recovered = unsigned_manuscript()
    table = ownership_edits(draft)
    with round_settings(), round_transport(draft, table, decision, recovered, recheck_reply, _OPTIONS) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        story = generate(**args).event_description
    assert chunks == [story] == [recovered]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (3, 2, 1)
    review, retry, recheck, menu = [request["messages"][1]["content"] for request in requests[2:]]
    assert draft in review and _AFTER in review and "revision_preserved" in review
    assert draft in retry and "2026年上海" in retry and _AFTER not in retry
    assert draft in recheck and recovered in recheck and _AFTER not in recheck
    assert _BEFORE in menu and _AFTER not in menu


@pytest.mark.parametrize("reflow", [False, True])
def test_explicitly_rejected_edit_cannot_be_resubmitted_for_another_vote(reflow):
    from src.ai.listening_revision import ListeningRevision

    draft, _ = unsigned_manuscript()
    table = ownership_edits(draft)
    decision = '{"issues": [], "revision_preserved": false, "should_retry": false}'
    with round_settings():
        tracker = GenerationCallTracker(settings())
        rejected = ListeningRevision.for_draft(draft, tracker.budget).apply(table)
        assert _AFTER in rejected
        retry = rejected.replace("签字", "签 字") if reflow else rejected
        with round_transport(draft, table, decision, retry, _CONFIRMED, _OPTIONS) as session:
            generate, args, _, requests, chunks = session
            args["player_state"]["daily_chapter_length"] = "listen"
            args["generation_tracker"] = tracker
            with pytest.raises(StoryGenerationFailure) as error:
                generate(**args)
    assert error.value.circuit_break and not chunks
    assert len(requests) == 4 and draft in requests[3]["messages"][1]["content"]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (3, 1, 0)


@pytest.mark.parametrize("omitted", [False, True])
def test_corrected_edit_or_missing_first_decision_can_still_be_confirmed(omitted):
    from src.ai.listening_revision import ListeningRevision

    draft, _ = unsigned_manuscript()
    table = ownership_edits(draft)
    decision = _REVIEW if omitted else '{"issues": [], "revision_preserved": false}'
    if omitted:
        table = table.replace(_AFTER, _BEFORE)
    with round_settings():
        tracker = GenerationCallTracker(settings())
        proposal = ListeningRevision.for_draft(draft, tracker.budget).apply(table)
        retry = proposal.replace(_AFTER, _BEFORE)
        assert (proposal == retry) == omitted
        with round_transport(draft, table, decision, retry, _CONFIRMED, _OPTIONS) as session:
            generate, args, _, requests, chunks = session
            args["player_state"]["daily_chapter_length"] = "listen"
            args["generation_tracker"] = tracker
            story = generate(**args).event_description
    assert chunks == [story] == [retry] and _BEFORE in story
    assert len(requests) == 6 and (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (3, 2, 1)


@pytest.mark.parametrize("safety_stop", [True, False])
def test_repeated_safety_stop_or_unconfirmed_repair_never_reaches_options(safety_stop):
    from src.ai.listening_revision import ListeningRevision

    draft = manuscript(3273)
    edits = json.dumps({str(i): shorter(i) for i in range(2, 31)}, ensure_ascii=False)
    with round_settings():
        tracker = GenerationCallTracker(settings())
        retry = ListeningRevision.for_draft(draft, tracker.budget).apply(edits)
        if safety_stop:
            decision = json.dumps({
                "issues": [{"dimension": "safety", "severity": "CRITICAL", "description": "停止"}],
                "revision_preserved": True, "should_retry": False,
            })
        else:
            decision = _REVIEW
            retry = retry.replace("声钟响", "声 钟响")
        with round_transport(draft, edits, decision, retry, _REVIEW, _OPTIONS) as session:
            generate, args, _, requests, chunks = session
            args["player_state"]["daily_chapter_length"] = "listen"
            args["generation_tracker"] = tracker
            with pytest.raises(StoryGenerationFailure) as error:
                generate(**args)
    assert error.value.circuit_break and not chunks
    assert tracker.option_calls == 0 and tracker.prose_calls == 3
    assert tracker.validation_calls == (1 if safety_stop else 2)
    assert len(requests) == 3 + tracker.validation_calls


@pytest.mark.parametrize("confirmed", [True, None])
def test_whole_revision_cannot_override_a_critical_contradiction_with_retry_advice(confirmed):
    from src.ai.consistency_validator import ConsistencyValidator

    decision = json.dumps({
        "issues": [{"dimension": "causal", "severity": "CRITICAL", "description": "交接的方向相反"}],
        "revision_preserved": confirmed, "should_retry": False,
    })
    result = ConsistencyValidator(None)._parse_validation_response(
        decision, "zh", compare_revision=True, require_edit_confirmation=False,
    )
    assert result.has_critical_issues and not result.passed


@pytest.mark.parametrize("quality,world,judges", [
    ("fast", True, 0), ("expert", False, 0), ("expert", True, 1),
])
def test_unreviewable_edit_goes_directly_to_full_shortening(quality, world, judges):
    draft, recovered = manuscript(3250), manuscript(3017)
    with round_settings(), round_transport(draft, recovered, *[_REVIEW] * judges, _OPTIONS, quality=quality) as session:
        generate, args, _, requests, chunks = session
        args["player_state"]["daily_chapter_length"] = "listen"
        set_feature("daily_listening_length", True)
        budget = resolve_daily_round_budget(args["player_state"], quality, "zh")
        if not world:
            args["world_model"] = None
        elif judges == 1:
            budget = replace(budget, validation_call_limit=1)
        args["generation_tracker"] = GenerationCallTracker(budget)
        story = generate(**args).event_description
    assert chunks == [story] == [recovered]
    assert requests[1].get("response_format") is None
    assert draft in requests[1]["messages"][1]["content"]
    assert len(requests) == 3 + judges


@pytest.mark.parametrize("reply", [_REVIEW, _CONFIRMED, '{"issues":[],"revision_preserved":null}'])
def test_full_shortening_can_deliver_with_an_uncertain_comparison_but_must_show_the_original(reply):
    draft, recovered = unsigned_manuscript()
    with round_settings(), round_transport(draft, "{}", recovered, reply, _OPTIONS) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        assert generate(**args).event_description == recovered
    comparison = requests[-2]["messages"][1]["content"]
    assert "revision_preserved" in comparison and draft in comparison and recovered in comparison
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (3, 1, 1)
    assert len(requests) == 5 and chunks == [recovered]


def test_full_shortening_after_empty_table_cannot_reverse_an_action_already_marked_false():
    draft, recovered = unsigned_manuscript()
    wrong = manuscript(3017, _AFTER, "码头响起一阵汽笛。")
    changed = '{"issues":[],"revision_preserved":false,"should_retry":false}'
    with round_settings(), round_transport(draft, "{}", wrong, changed, recovered, _CONFIRMED, _OPTIONS) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        story = generate(**args).event_description
    assert story == recovered and _BEFORE in story and _AFTER not in story
    assert draft in requests[3]["messages"][1]["content"]
    assert draft in requests[4]["messages"][1]["content"] and _AFTER not in requests[4]["messages"][1]["content"]
    assert draft in requests[5]["messages"][1]["content"] and _AFTER not in requests[6]["messages"][1]["content"]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (4, 2, 1)
    assert chunks == [recovered] and len(requests) == 7


@pytest.mark.parametrize("table_used", [True, False])
def test_a_clock_conflict_in_both_versions_reaches_the_corrective_call_without_review_text(table_used):
    transfer = "母亲翻开昨日的装箱单。车队明早发车，等不起。林岚问她还有多久。"
    source = manuscript(3238, transfer)
    revised = manuscript(3080, transfer)
    corrected = manuscript(2967, transfer.replace("明早", "今早"))
    evidence = "车队明早发车，等不起。"
    verdict = json.dumps({
        "issues": [{
            "dimension": "temporal", "severity": "CRITICAL", "evidence": evidence,
            "description": "REVIEWER_CLAIM", "fix_suggestion": "REVIEWER_REQUEST",
        }],
        "should_retry": True, "revision_preserved": True,
    })
    edits = json.dumps({str(i): shorter(i) for i in range(2, 32)}, ensure_ascii=False)
    prefix = (source, edits) if table_used else (source, "{}", revised)
    with round_settings(), round_transport(*prefix, verdict, corrected, _CONFIRMED, _OPTIONS) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        assert generate(**args).event_description == corrected

    repair, recheck, menu = [r["messages"][1]["content"] for r in requests[-3:]]
    assert "原稿第32段" in repair and "说话时" in repair and "重新起算" in repair
    assert source in repair and repair.count(evidence) == 1
    assert "REVIEWER_" not in repair and "REVIEWER_" not in recheck
    assert corrected in recheck and source in recheck and corrected in menu
    assert chunks == [corrected]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (len(prefix) + 1, 2, 1)


def test_unverified_or_ambiguous_review_cannot_direct_an_edit_of_the_original():
    from src.ai.consistency_validator import ConsistencyIssue, ValidationResult
    from src.ai.story_generator import _shared_review_locations

    source = "请务必准时来。\n\n等明天再说吧。请务必准时来。\n\n现在天亮了。"
    edited = source.replace("请务必准时来。", "", 1) + "\n\n那就三天以后见吧。现在天亮了。"

    def hint(evidence="等明天再说吧。", *, dimension="temporal", preserved=True, severity="CRITICAL"):
        issue = ConsistencyIssue(dimension, severity, "claim", "suggestion", evidence=evidence)
        result = ValidationResult(passed=False, issues=[issue], revision_preserved=preserved)
        return _shared_review_locations(source, edited, result)

    assert "原稿第2段" in hint(dimension="commitment")
    assert source.count("请务必准时来。") == edited.count("现在天亮了。") == 2
    assert edited.count("请务必准时来。") == source.count("现在天亮了。") == 1
    for excerpt in ("", "请务必准时来。", "那就三天以后见吧。", "现在天亮了。", "明天"):
        assert not hint(excerpt)
    assert not hint(preserved=False)
    assert not hint(preserved=None)
    assert not hint(severity="WARNING")
    assert not hint(dimension="temporal\nanother instruction")
    assert not hint(dimension="revision")
    assert not hint(dimension="safety")


@pytest.mark.parametrize("length", [3544, 5181])
def test_listening_compression_uses_the_draft_and_setting_without_replaying_the_writing_task(length):
    original, edited = manuscript(length), manuscript(2998)
    previous = "修船师傅提着旧蓑衣，把铜扣在案角搁下。"
    with round_settings(), round_transport(original, "{}", edited, _CONFIRMED, _OPTIONS, day=2) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["generation_tracker"] = tracker
        args["round_context"] = previous * 120
        args["player_state"]["daily_chapter_length"] = "listen"
        result = generate(**args)
    writer, table, repair, judge, menu = [r["messages"][1]["content"] for r in requests]
    assert "只输出完整故事" in writer and "只输出完整故事" in repair
    assert "只输出完整故事" not in table and "原名" in table and "JSON" in table
    assert previous in writer and previous not in repair
    assert repair.count(original) == 1 and "2026年上海" in repair
    assert "聚焦一个场景" not in repair and "写作前的场景规划" not in repair
    assert f"上一稿实测{length}字" in repair and "3200" in repair
    assert "原定结尾" in repair and "后果" in repair
    assert original in judge and edited in judge and edited in menu and original not in menu
    assert result.event_description == edited and chunks == [edited]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (3, 1, 1)


def test_paragraph_editor_receives_only_editable_text_and_checks_a_sizeable_cut():
    from src.ai.listening_revision import ListeningRevision

    draft = manuscript(5181)
    with round_settings():
        task = ListeningRevision.for_draft(draft, settings())
    assert task is not None
    prompt = task.prompt()
    assert _FINAL not in prompt and _TRANSFER not in prompt
    rows = [s.split("　", 1) for s in prompt.splitlines() if s.startswith("原段号 ")]
    assert "JSON 对象" in prompt.splitlines()[-1]
    lines = {label.split()[1]: json.loads(p) for label, p in rows}
    assert lines == {
        str(index): paragraph
        for index, paragraph in enumerate(draft.split("\n\n"), 1)
        if index in task.editable
    }
    assert "30至45字" in prompt and "否定" in prompt
    # Keep the clock and one whole repetition of the action, omitting
    # variable-length fragments on either side.
    replacements = {
        key: value.partition("，")[0] + "，" + value.split("。")[1] + "。"
        for key, value in lines.items()
    }
    result = task.apply(json.dumps(replacements))
    assert 2800 <= len("".join(result.split())) <= 3200
    assert _TRANSFER in result and result.endswith(_FINAL)


def test_editor_uses_the_same_protagonist_as_the_writer():
    from src.ai.listening_revision import listening_editor_context

    context = listening_editor_context({"player_name": "测试123"}, {"identity": {"name": "林岚"}})
    assert "林岚" in context and "测试123" not in context


def test_long_passages_can_meet_the_cut_instructions_without_losing_most_of_their_action():
    from src.ai.listening_revision import ListeningRevision

    action = "沿岸的村民望着船上那几张陌生的面孔，交头接耳地议论开了。"
    lines = ["今天是最后一班渡船。"]
    lines.extend(f"在第{i}处渡口，" + action * 12 for i in range(10))
    lines.append(_FINAL)
    draft = "\n\n".join(lines)
    with round_settings():
        task = ListeningRevision.for_draft(draft, settings())
    assert task is not None and "三分之一" in task.prompt()
    edits = {str(i): lines[i - 1].split("，", 1)[0] + "，" + action * 4 for i in task.editable}
    actual = task.apply(json.dumps(edits, ensure_ascii=False))
    assert task.minimum <= len("".join(actual.split())) <= task.maximum
    assert actual.endswith(_FINAL)


def test_a_sufficient_first_cut_leaves_other_accepted_paragraphs_intact():
    from src.ai.listening_revision import ListeningRevision

    draft = manuscript(3210)
    with round_settings():
        task = ListeningRevision.for_draft(draft, settings())
    assert task is not None
    indexes = sorted(task.editable)
    edited = task.apply(json.dumps({str(i): shorter(i) for i in indexes}))
    expected = draft.split("\n\n")
    expected[indexes[0] - 1] = shorter(indexes[0])
    assert edited == "\n\n".join(expected)


@pytest.mark.parametrize("accepted", [True, False])
def test_final_small_overrun_only_edits_the_new_draft_and_still_needs_review(accepted):
    from src.ai.listening_revision import ListeningRevision

    first, failed, new = manuscript(4863), manuscript(4287), manuscript(3393)
    table = json.dumps({str(i): shorter(i) for i in range(2, 31)}, ensure_ascii=False)
    check = _CONFIRMED if accepted else _REVIEW
    replies = [first, "{}", failed, new, table, check]
    if accepted:
        replies.append(_OPTIONS)
    with round_settings(), round_transport(*replies) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        task = ListeningRevision.for_draft(new, tracker.budget)
        edited = task.apply(table)
        assert edited != new
        if accepted:
            story = generate(**args).event_description
            assert chunks == [story] == [edited]
        else:
            with pytest.raises(StoryGenerationFailure):
                generate(**args)
            assert not chunks
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (5, 1, int(accepted))
    assert len(requests) == len(replies)
    prompts = [r["messages"][1]["content"] for r in requests]
    assert prompts[4].startswith(task.prompt()) and first not in prompts[4]
    assert new in prompts[5] and edited in prompts[5]
    if accepted:
        assert edited in prompts[6] and new not in prompts[6]


@pytest.mark.parametrize("overrun", [70, 1200])
def test_only_a_small_repairable_gap_spends_a_last_prose_call_on_a_table(overrun):
    original, missed = manuscript(4900), manuscript(4100)
    next_draft, compact = manuscript(3200 + overrun), manuscript(2964)
    last = ["{}"] if overrun == 70 else [compact, _CONFIRMED, _OPTIONS]
    with round_settings(), round_transport(original, "{}", missed, next_draft, *last) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        args["player_state"]["daily_chapter_length"] = "listen"
        args["generation_tracker"] = tracker
        if overrun == 70:
            with pytest.raises(StoryGenerationFailure):
                generate(**args)
            assert not chunks and len(requests) == 5 and tracker.validation_calls == tracker.option_calls == 0
            assert "原段号" in requests[4]["messages"][1]["content"]
        else:
            assert generate(**args).event_description == compact
            assert next_draft in requests[4]["messages"][1]["content"]
            assert len(requests) == 7 and chunks == [compact]
        assert tracker.prose_calls == tracker.budget.prose_call_limit == 5


@pytest.mark.parametrize("keys", [("2", "3"), ("3", "2"), ("99999", "3"), ("2", "99999", "3")])
def test_last_edit_can_skip_a_small_cut_or_an_invalid_duplicate(keys):
    from src.ai.listening_revision import ListeningRevision

    def passage(prefix, size):
        return (prefix * size)[:size - 1] + "。"

    short = "母亲在船头叫住了过路的人"
    long = "林岚拿出压在箱底的船契"
    lines = ["天亮了。", passage(short, 100), passage(long, 600)]
    lines += [passage(f"邻村第{i}个人跑向渡口", 79) for i in range(32)]
    lines.append(passage("船上的人不再作声", 3261 - sum(map(len, lines))))
    with round_settings():
        task = ListeningRevision.for_draft("\n\n".join(lines), settings())
    assert task and task.small_overrun and {2, 3} <= task.editable
    # Saving 60 leaves 3,201. Saving another 402 would leave 2,799.
    # Applying the larger edit alone fits the band, irrespective of key order.
    edits = {"2": passage(short, 40), "3": passage(long, 198), "99999": passage(long, 198)}
    lines[2] = edits["3"]
    assert task.apply(json.dumps({k: edits[k] for k in keys})) == "\n\n".join(lines)


def test_repeated_paragraph_number_cannot_silently_replace_an_instruction():
    from src.ai.listening_revision import ListeningRevision

    draft = manuscript(3210)
    with round_settings():
        task = ListeningRevision.for_draft(draft, settings())
    assert task and 2 in task.editable
    value = json.dumps(shorter(2))
    assert task.apply('{"2": null, "2": ' + value + '}') == draft


@pytest.mark.parametrize("other_option", [True, False])
def test_trim_preserves_a_whole_exchange_when_dropping_a_voice_would_fit(other_option):
    from src.ai.listening_revision import ListeningRevision

    parts = manuscript(3210).split("\n\n")
    first = "“钟声响了，先到岸边把人接过来。”"
    second = "“只有你们两个人可以上船。其他人留下，不要开船。”"
    size = len(parts[1])
    parts[1] = first + parts[1][:size - len(first + second) - 1] + "。" + second
    draft = "\n\n".join(parts)
    with round_settings():
        task = ListeningRevision.for_draft(draft, settings())
    assert task and {2, 3} <= task.editable
    edits = {"2": parts[1][len(first):]}
    if other_option:
        edits["3"] = shorter(3)
        parts[2] = edits["3"]
    assert task.apply(json.dumps(edits)) == "\n\n".join(parts)


def test_trim_prefers_a_narration_cut_over_shortening_a_spoken_condition():
    from src.ai.listening_revision import ListeningRevision

    parts = manuscript(3210).split("\n\n")
    quote = "“你带船夫去码头。见着林岚之后，先问清来意，别擅自开船。”"
    parts[1] = parts[1][:-len(quote)] + quote
    draft = "\n\n".join(parts)
    with round_settings():
        task = ListeningRevision.for_draft(draft, settings())
    assert task and {2, 3} <= task.editable
    edits = {"2": parts[1].replace(quote, "“你带船夫去码头。”"), "3": shorter(3)}
    parts[2] = edits["3"]
    assert task.apply(json.dumps(edits)) == "\n\n".join(parts)


@pytest.mark.parametrize("check", [_CONFIRMED, _REVIEW, json.dumps({"revision_preserved": False, "issues": []})])
def test_last_prose_slot_finishes_a_close_compression_and_compares_with_the_first_draft(check):
    from src.ai.listening_revision import ListeningRevision

    # One earlier writing call has already been charged. A new chapter will
    # not fit in the final slot if it needs another length repair.
    first = manuscript(3404)
    almost = manuscript(3285, final="母亲站在堤岸上，渡口只剩下林岚。")
    table = json.dumps({str(i): shorter(i) for i in range(2, 31)}, ensure_ascii=False)
    approved = check == _CONFIRMED
    replies = [first, "{}", almost, table, check] + ([_OPTIONS] if approved else [])
    with round_settings(), round_transport(*replies) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        tracker.consume("prose")
        args["generation_tracker"] = tracker
        args["player_state"]["daily_chapter_length"] = "listen"
        task = ListeningRevision.for_draft(almost, tracker.budget)
        assert task is not None and task.small_overrun
        expected = task.apply(table)
        assert expected != almost
        if approved:
            assert generate(**args).event_description == expected
            assert chunks == [expected]
        else:
            with pytest.raises(StoryGenerationFailure):
                generate(**args)
            assert not chunks
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (5, 1, int(approved))
    assert len(requests) == len(replies)
    prompts = [request["messages"][1]["content"] for request in requests]
    assert prompts[3].startswith(task.prompt()) and first not in prompts[3]
    assert first in prompts[4] and expected in prompts[4] and almost not in prompts[4]
    assert "revision_preserved" in prompts[4]
    if approved:
        assert expected in prompts[5] and first not in prompts[5]


@pytest.mark.parametrize("failed", ["{}", 403, (_OPTIONS, "content_filter"), (_OPTIONS, "length")])
def test_failed_final_cut_does_not_publish_the_intermediate_text_or_spend_a_sixth_call(failed):
    with round_settings(), round_transport(manuscript(3404), "{}", manuscript(3285), failed) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        tracker.consume("prose")
        args["generation_tracker"] = tracker
        args["player_state"]["daily_chapter_length"] = "listen"
        with pytest.raises(StoryGenerationFailure):
            generate(**args)
    assert not chunks and len(requests) == 4
    assert "原段号" in requests[-1]["messages"][1]["content"]
    assert tracker.prose_calls == 5 and tracker.validation_calls == tracker.option_calls == 0


@pytest.mark.parametrize("initial,second", [(3300, 3300), (3300, 3302), (4720, 3701)])
def test_a_stalled_or_large_compression_does_not_repeat_the_same_edit(initial, second):
    draft = manuscript(initial)
    recovered = manuscript(2911)
    replies = [draft, "{}", manuscript(second), recovered, _REVIEW, _OPTIONS]
    with round_settings(), round_transport(*replies) as session:
        generate, args, _, requests, chunks = session
        tracker = GenerationCallTracker(settings())
        tracker.consume("prose")
        args["generation_tracker"] = tracker
        args["player_state"]["daily_chapter_length"] = "listen"
        assert generate(**args).event_description == recovered
    assert len(requests) == len(replies)
    assert "原段号" in requests[1]["messages"][1]["content"]
    assert "原段号" not in requests[3]["messages"][1]["content"]
    assert recovered in requests[-1]["messages"][1]["content"]
    assert chunks == [recovered]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (5, 1, 1)

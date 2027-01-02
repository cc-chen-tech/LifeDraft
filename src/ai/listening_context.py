"""Short writing references for long-running Chinese audio chapters.

Keep yesterday's complete story for both writing and review. Use source-bound
notes to avoid sending many other chapters as prose examples.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from config.feature_flags import use_listening_guide
from src.ai.daily_scene import daily_records, writing_choice_outcome
from src.ai.long_story_context import DeepSeekTokenCounter
from src.ai.prompt_sanitizer import PromptInputTooLongError, sanitize_user_choice, saved_story_ending
from src.game.world_constraint_freshness import author_context
from src.game.world_projection_resolver import _tail_record


@dataclass(frozen=True)
class ListeningContext:
    background: str
    references: str
    yesterday: str
    quote_in_review: bool = True

    def review_context(self, choice: str) -> str:
        if not self.quote_in_review:
            return choice
        return (
            "\n\n【前一日原文，核对时间和事实用】以下内容均为昨日所写，只供取证。引文中的今天是昨日，不是待检查的这"
            "一天。引文里的明天才是本章当天。不能把另一次见面、别人的约定或尚未决定的打算移给主角。\n"
            + self.yesterday + choice + "\n"
            "【核对范围】只判断待检查的故事。若主张它违反了上面的约定，先逐字找出原文中关于同一个人、同一件事"
            "的原约，分开标出两天。若原约与行动不能同时为真，才在 description 写出原约的短引文和冲突原"
            "因。未说明具体时辰、还没办、没有复述旧事，均不足以判错。\n"
            "从待检查的正文里找出仍有效的最后约定。原来参与约定的人后来商量好换时间或同意变更，新约从同意时生效。按"
            "新约去做就是履约，不要求另写受罚、补偿或失约的代价。只有一方提出、尚未得到许可，不代表约定已经改成。"
        )

    def fits(self, original: str, proposed: str) -> bool:
        """Local comparison of the complete writer prompt plus the first review delta."""
        extra = self.review_context("")
        if len(proposed) + len(extra) >= len(original):
            return False
        counter = DeepSeekTokenCounter()
        return counter.count(proposed) + counter.count(extra) < counter.count(original)


def _note(day: dict[str, Any]) -> str:
    """Only called for rows that passed receipt_sources, which verifies the digest."""
    stamp = day.get("world_projection_identity")
    story = day.get("event_description")
    post = day.get("postprocessing")
    if (
        not isinstance(stamp, dict) or not {"event_id", "day_index", "revision", "source_hash"} <= stamp.keys()
        or not isinstance(story, str) or not story.strip()
        or not isinstance(post, dict) or day.get("postprocessing_status") != "complete"
    ):
        return ""
    narrative = post.get("narrative")
    value = narrative.get("summary") if isinstance(narrative, dict) else None
    if not isinstance(value, str) or not 15 <= len(value) <= 380 or value != day.get("summary"):
        return ""
    cleaned = saved_story_ending(value, len(value))
    return cleaned if cleaned == " ".join(value.split()) else ""


def _tail_start(tail: str, days: list[dict[str, Any]]) -> Optional[int]:
    """Verify a complete suffix, including every selected action, in linear time."""
    end = len(tail)
    for pos in reversed(range(len(days))):
        # Match daily_writer_days. The source index is still needed for
        # receipt verification but never recovers a deliberately cleared answer.
        row = dict(days[pos])
        row.pop("choice_option_index", None)
        block = "[RECENT_EVENT]\n" + _tail_record(row)
        if not tail.endswith(block, 0, end):
            return None
        end -= len(block)
        if not end:
            return pos
        if tail[end - 1] != "\n":
            return None
        end -= 1
    return None


_GUIDE = (
    "【前情札记】摘记只供理解人物的处境，可能有遗漏或错误。正文优先，不编造往日对白。"
    "所选行动是意图，不能证明已经做成。从说话当天换算相对时间，判断、传闻和计划不能当作事实，人物不会自动知道别人的秘密。\n"
)


def listening_context(
    state: dict[str, Any], context: str, world: Any,
) -> Optional[ListeningContext]:
    """Replace only complete, accepted chapters from this branch."""
    if not use_listening_guide():
        return None
    tail = getattr(world, "canonical_tail", None)
    if not isinstance(tail, str) or len(tail) < 3000:
        return None
    rendered = author_context(world).rstrip()
    if not rendered.startswith(tail) or (context != rendered and not context.endswith("\n" + rendered)):
        return None
    days = daily_records(state)
    if len(days) < 4 or not writing_choice_outcome(state, days):
        return None
    if len({day["day_index"] for day in days}) != len(days):
        return None
    start = _tail_start(tail, days)
    if start is None or len(days) - start < 3:
        return None

    latest = days[-1]
    story = latest.get("event_description")
    if (
        latest.get("legacy_story_continuation")
        or not isinstance(story, str) or not 600 <= len(story) <= 5000
    ):
        return None

    from src.game.daily_enrichment import receipt_sources

    rejected, _ = receipt_sources(state.get("world_projection_state"), days)
    quote_in_review = saved_story_ending(story, len(story)) == " ".join(story.split())
    # The full last story is already in the verified writer suffix. A restriction
    # on copying it to another prompt need not reinstate all the older chapters.
    # Do not add excerpts or derived obligations to the independent review.
    if not quote_in_review and (
        len(days) - 1 in rejected or not _note(latest)
        or story != story.strip() or "已接受故事：" + story not in tail
    ):
        return None
    notes = []
    for pos, day in enumerate(days[:-1]):
        required = pos >= start
        if not required and pos > 0 and pos < len(days) - 5:
            continue
        summary = "" if pos in rejected else _note(day)
        record: dict[str, Any] = {"第几天": day["day_index"] + 1}
        if summary:
            record["摘记"] = summary
        elif required:
            source = day.get("event_description")
            if not isinstance(source, str) or not source.strip():
                return None
            record["原文"] = source
        else:
            continue
        choice = day.get("choice")
        if isinstance(choice, str) and choice:
            try:
                clean = sanitize_user_choice(choice)
            except PromptInputTooLongError:
                clean = ""
            if clean != choice:
                if required:
                    return None
                continue
            record["当时的选择"] = choice
        notes.append(record)

    prefix = context[:-len(rendered)].rstrip()
    return ListeningContext(
        background="\n\n".join(filter(None, (prefix, rendered[len(tail):].strip()))),
        references=_GUIDE + json.dumps(notes, ensure_ascii=False, separators=(",", ":")),
        yesterday=json.dumps(story, ensure_ascii=False),
        quote_in_review=quote_in_review,
    )

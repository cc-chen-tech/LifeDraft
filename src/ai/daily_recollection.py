"""Check explicit callbacks against the immediately preceding played scene."""

from __future__ import annotations

import re
from typing import Any

from config.feature_flags import get_feature
from src.game.daily_writing_history import writing_days

_CALLBACK = re.compile(
    r"(?:^|[“「『\"\s，,。！？；：:你我他她])(?:昨天|昨日|昨晚|昨儿)(?:早上|上午|下午|晚上)?(?:你|我|他|她)?"
    r"(?:明明|还|才|就)?(?:跟我|对我|跟你|对你)?(?:说(?!话|书|明|不|什么|([\u4e00-\u9fff]{1,3})就\1)|提过|答应|承诺|约好|告诉我)"
    r"|\b(?:you|we|I) (?:said|told me|promised|agreed) yesterday\b"
    r"|\byesterday,? (?:you|we|I) (?:said|told me|promised|agreed)\b",
    re.I,
)
_EXCHANGE = re.compile(
    r'[“「『"]|说|聊|谈|问(?!题)|告诉|提过|提起|开口|回应|回答|回话|约好|约定|答应|承诺|交谈|对话|嘱咐|'
    r"电话|消息|短信|微信|来信|通知|相商|交代|招呼|叮嘱|联络|联系|通话|商量|争吵|"
    r"\b(?:said|asked|talked|spoke|told|agreed|promised|called|replied|wrote|messaged)\b",
    re.I,
)
_HYPOTHETICAL = re.compile(
    r"如果|要是|假如|倘若|假设|故意骗|撒谎|谎称|假装|编造|没说|没听|不记得|说没说|说了(?:吗|什么)|"
    r"\b(?:if|lied|pretended|wish|imagine)\b",
    re.I,
)


def unsupported_yesterday_dialogue(story: str, state: dict[str, Any]) -> bool:
    """Flag only explicit callbacks to a conversation after a silent scene.

    A choice, a profile or a proposed outcome is not a prior exchange. If
    communication was possible, leave paraphrase and attribution to the writer.
    """
    history = state.get("day_history")
    if get_feature("daily_choice_payoff") and isinstance(history, list):
        history = writing_days(state["timeline"], history, state)
        if len(history) > 1 and history[-1]["day_index"] == history[-2]["day_index"]:
            # Anonymous imports can have multiple scenes. Silence in one
            # of them cannot disprove an exchange elsewhere on the same day.
            return False
    if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
        return False
    prior = history[-1]
    today = state["timeline"].get("day_index")
    if not isinstance(today, int) or today < 1 or prior.get("day_index") != today - 1:
        return False
    previous = prior.get("event_description")
    if not isinstance(previous, str) or not previous.strip() or not _CALLBACK.search(story):
        return False
    # A wish quoted as a thought is not a conversation. A real exchange
    # (even just a question) may support a paraphrase or reply on the next day.
    previous = re.sub(r"心愿——“[^”]*”", "", previous)
    if _EXCHANGE.search(previous):
        return False
    return any(
        _CALLBACK.search(sentence) and not _HYPOTHETICAL.search(sentence)
        for sentence in re.split(r"[。！？.!?\n]", story)
    )

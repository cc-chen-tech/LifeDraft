"""Budget checks before paid work. The final debit runs in the story transaction."""

import asyncio
from typing import Any, Optional

from fastapi import HTTPException

from src.database.models import SessionLocal
from src.game.daily_generation_intent import pending_daily_choices
from src.game.daily_timeline import DAILY_TIMELINE_TOTAL_DAYS
from src.game.weekly_choices import weekly_choices_pending
from src.services.membership import QuotaExhausted, can_generate


def quota_error() -> HTTPException:
    return HTTPException(
        402, detail={"code": QuotaExhausted.code, "message": str(QuotaExhausted())}
    )


def ends_story(state: Any) -> bool:
    timeline = getattr(state, "timeline", None)
    return isinstance(timeline, dict) and timeline.get("day_index") == DAILY_TIMELINE_TOTAL_DAYS - 1


async def require_credit(user_id: Optional[int]) -> None:
    def check() -> None:
        with SessionLocal() as db:
            if not can_generate(db, user_id):
                raise quota_error()

    if user_id is not None:
        await asyncio.to_thread(check)


async def require_generation_credit(user_id: Optional[int], loop: Any) -> None:
    # Loading a previously delivered chapter with missing options is a repair.
    if loop.current_event is None and not (
        pending_daily_choices(loop.player_state) or weekly_choices_pending(loop.player_state)
    ):
        await require_credit(user_id)


async def require_choice_credit(
    user_id: Optional[int],
    loop: Any,
    event_id: Optional[str],
    cursor: Optional[int] = None,
) -> None:
    # A duplicate can only recover an old receipt. Also let the reader finish
    # the final day without purchasing a chapter that can never be generated.
    event = loop.current_event
    if (
        cursor is None
        and event is not None
        and (event_id is None or event.event_id == event_id)
        and not ends_story(loop.player_state)
    ):
        await require_credit(user_id)

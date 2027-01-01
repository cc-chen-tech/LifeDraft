"""Bind an action to what the reader saw, including option order and effects."""

from __future__ import annotations

from typing import Any, Optional

from src.ai.models import GameEvent, RecoverableGameEvent
from src.database.models import Game, GameState, SessionLocal
from src.game.story_edit import story_source_digest
from src.game.daily_timeline import weekly_slot


def require_choice_source(
    game_id: int, event: GameEvent, branch: Optional[str], digest: Optional[str], *, bare: bool = False,
) -> None:
    if digest is not None:
        if not event.options or not event.event_description.strip() or story_source_digest(event, branch) != digest:
            raise ValueError("stale_event_revision")
        return
    _require_unambiguous_menu(game_id, event.event_id, event.revision, branch, bare, event=event)


def require_choice_receipt(
    game_id: int, record: dict[str, Any], branch: Optional[str], digest: Optional[str], *,
    bare: bool = False, daily: bool = False,
) -> None:
    """Check the saved source as well as the receipt's copy of the request digest."""
    stored = record.get("choice_source_digest")
    if "choice_source_digest" in record and (not isinstance(stored, str) or stored != digest):
        raise ValueError("stale_event_revision")
    event = None
    if daily or digest is not None or "options" in record:
        # New bound settlements and daily receipts retain the whole menu.
        # Legacy weekly records may have only the text and chosen action.
        # A readable legacy weekly save may expose a single remaining
        # option. Keep the original daily contract and require a real menu.
        schema = GameEvent if daily else RecoverableGameEvent
        try:
            event = schema.model_validate(record, strict=True)
        except ValueError:
            raise ValueError("stale_event_revision") from None
        # The generation parser can discard invalid deltas. Replay only a
        # menu whose stored effects already match the validated values.
        if (
            not event.options or not event.event_description.strip()
            or any(
                raw["effects"] != parsed.effects
                for raw, parsed in zip(record["options"], event.options, strict=True)
            )
            or (digest is not None and story_source_digest(event, branch) != digest)
        ):
            raise ValueError("stale_event_revision")
        if daily or not record.get("is_custom"):
            index = record.get("choice_option_index")
            if (
                type(index) is not int or not 0 <= index < len(event.options)
                or event.options[index].text != record.get("choice")
            ):
                raise ValueError("stale_event_revision")
    if digest is None:
        _require_unambiguous_menu(
            game_id, record.get("event_id"), record.get("revision"), branch, bare,
            event=event, receipt=record,
        )


def _require_unambiguous_menu(
    game_id: int, event_id: Optional[str], revision: Optional[int], branch: Optional[str], bare: bool,
    *, event: Optional[GameEvent] = None, receipt: Optional[dict[str, Any]] = None,
) -> None:
    """Only older clients need the retained-snapshot check."""
    if not event_id or not revision:
        raise ValueError("stale_event_revision")

    def check(raw: Any, prior_branch: Optional[str], week: Any, turn: Any) -> None:
        nonlocal event
        if not isinstance(raw, dict) or prior_branch != branch:
            return
        first = bare and weekly_slot(0 if week is None else week, 0 if turn is None else turn) == (0, 0)
        if not first and raw.get("event_id") != event_id:
            return
        try:
            prior = RecoverableGameEvent.model_validate(raw)
        except ValueError:
            return
        if not prior.options or not prior.event_description.strip():
            return
        if not first and prior.revision != revision:
            return
        if receipt is not None:
            if receipt.get("event_description") != prior.event_description:
                raise ValueError("stale_event_revision")
            if not receipt.get("is_custom"):
                index = receipt.get("choice_option_index")
                if (
                    type(index) is not int or not 0 <= index < len(prior.options)
                    or prior.options[index].text != receipt.get("choice")
                ):
                    raise ValueError("stale_event_revision")
        if event is None:
            event = prior
        elif (
            prior.options != event.options or prior.event_description != event.event_description
            or (prior.story_date and event.story_date and prior.story_date != event.story_date)
        ):
            raise ValueError("stale_event_revision")

    # A conflicting publication can be followed by identical checkpoints.
    # Select only the menu and coordinates, never entire saved histories.
    with SessionLocal() as db:
        for column, key in ((GameState.state_json, GameState.game_id), (Game.initial_state, Game.game_id)):
            rows = db.query(
                column["current_event_data"], column["save_branch"].as_string(),
                column["week"].as_string(), column["current_round"].as_string(),
            ).filter(key == game_id)
            if not bare:
                rows = rows.filter(column["current_event_data"]["event_id"].as_string() == event_id)
            for row in rows.yield_per(8):
                check(*row)

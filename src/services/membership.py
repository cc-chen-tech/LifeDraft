"""Invitation-only chapter passes. All changes share the caller's transaction."""

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from src.database.models import Game, MembershipDebit, MembershipPass, User
from src.database.state_repository import StaleGameState


class MembershipError(ValueError):
    """Safe error for the operator or recipient."""


class QuotaExhausted(StaleGameState):
    code = "CHAPTER_QUOTA_EXHAUSTED"

    def __init__(self) -> None:
        super().__init__("本期章节已用完，请到会员中心兑换。已保存的故事仍可阅读和重听。")


class Plan(BaseModel, frozen=True):
    plan: Literal["trial", "starter", "monthly"]
    price_fen: int
    chapters: int
    days: Optional[int]


PLANS = (
    Plan(plan="trial", price_fen=0, chapters=3, days=None),
    Plan(plan="starter", price_fen=990, chapters=10, days=30),
    Plan(plan="monthly", price_fen=2990, chapters=30, days=30),
)


class MembershipStatus(BaseModel):
    public_id: str
    enrolled: bool
    premium: bool
    active_plan: Optional[str]
    pending_plan: Optional[str]
    starter_available: bool
    remaining: Optional[int]
    paid_remaining: int
    expires_at: Optional[datetime]
    plans: tuple[Plan, ...] = PLANS


class RedemptionResult(MembershipStatus):
    already_redeemed: bool


def _lock_account(db: Session, user_id: int) -> None:
    # Games have separate locks. Serialize this account's last chapter across games,
    # redemption and operator actions. SQLite has no SELECT FOR UPDATE.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(
            update(User)
            .where(User.user_id == user_id)
            .values(public_id=User.public_id)
            .execution_options(synchronize_session=False)
        )
    else:
        db.execute(select(User.user_id).where(User.user_id == user_id).with_for_update()).one()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _rotate_code(row: MembershipPass) -> str:
    value = secrets.token_hex(16).upper()
    row.code_digest = _digest(value)
    return "-".join(value[i : i + 4] for i in range(0, len(value), 4))


def _owner(db: Session, public_id: str) -> int:
    uid = db.scalar(select(User.user_id).where(User.public_id == public_id.strip().upper()))
    if uid is None:
        raise MembershipError("未找到该公开 ID，请与用户核对。")
    _lock_account(db, uid)
    return int(uid)


def _passes(db: Session, user_id: int) -> list[MembershipPass]:
    return list(
        db.scalars(
            select(MembershipPass)
            .where(MembershipPass.user_id == user_id)
            .order_by(MembershipPass.pass_id.desc())
            .execution_options(populate_existing=True)
        )
    )


def _balance(db: Session, rows: list[MembershipPass]) -> list[tuple[MembershipPass, int]]:
    now = datetime.utcnow()
    active = [
        row
        for row in rows
        if row.redeemed_at
        and not row.revoked_at
        and (row.expires_at is None or row.expires_at > now)
    ]
    if not active:
        return []
    spent = dict(
        db.execute(
            select(MembershipDebit.pass_id, func.count())
            .where(MembershipDebit.pass_id.in_([row.pass_id for row in active]))
            .group_by(MembershipDebit.pass_id)
        )
        .tuples()
        .all()
    )
    # Spend expiring chapters first, preserving unused free chapters.
    return [(row, row.chapters - spent.get(row.pass_id, 0)) for row in active]


def status(db: Session, user_id: int) -> MembershipStatus:
    public_id = db.scalar(select(User.public_id).where(User.user_id == user_id))
    if not public_id:
        raise MembershipError("请重新登录。")
    rows = _passes(db, user_id)
    enrolled = any(p.redeemed_at for p in rows)
    balances = _balance(db, rows)
    paid = next((p for p, _ in balances if p.price_fen), None)
    return MembershipStatus(
        public_id=public_id,
        enrolled=enrolled,
        premium=paid is not None,
        active_plan=paid.plan if paid else None,
        pending_plan=next((p.plan for p in rows if not p.redeemed_at and not p.revoked_at), None),
        starter_available=not any(
            p.price_fen and (p.redeemed_at or not p.revoked_at) for p in rows
        ),
        remaining=sum(n for _, n in balances) if enrolled else None,
        paid_remaining=sum(n for p, n in balances if p.price_fen),
        expires_at=(
            paid.expires_at.replace(tzinfo=timezone.utc) if paid and paid.expires_at else None
        ),
    )


def premium_available(db: Session, user_id: Optional[int]) -> bool:
    return (
        user_id is not None
        and db.scalar(
            select(MembershipPass.pass_id)
            .where(
                MembershipPass.user_id == user_id,
                MembershipPass.price_fen > 0,
                MembershipPass.redeemed_at.is_not(None),
                MembershipPass.revoked_at.is_(None),
                MembershipPass.expires_at > datetime.utcnow(),
            )
            .limit(1)
        )
        is not None
    )


def issue(
    db: Session,
    public_id: str,
    plan: str,
    amount_fen: int,
    receipt: Optional[str],
) -> str:
    """Operator only. The operator has checked the incoming payment in the merchant ledger."""
    offer = next((p for p in PLANS if p.plan == plan), None)
    if not offer or amount_fen != offer.price_fen:
        raise MembershipError("实收金额与套餐不符，请核对后再发码。")
    reference = (receipt or "").strip().upper()
    if (amount_fen and not re.fullmatch(r"[A-Z0-9_-]{6,80}", reference)) or (
        not amount_fen and reference
    ):
        raise MembershipError("付费套餐须填写真实收款交易单号，免费邀请请留空。")
    uid = _owner(db, public_id)
    digest = _digest(reference) if reference else None
    if digest and db.scalar(select(MembershipPass.pass_id).filter_by(receipt_digest=digest)):
        raise MembershipError("该笔收款已登记，不能重复发码。")
    rows = _passes(db, uid)
    if any(not p.redeemed_at and not p.revoked_at for p in rows):
        raise MembershipError("该账号还有待兑换的码，请先兑换，遗失可补发。")
    if plan == "trial" and any(p.redeemed_at for p in rows):
        raise MembershipError("仅未参加过试运营的账号可领取一次免费邀请。")
    if plan == "starter" and any(p.price_fen and p.redeemed_at for p in rows):
        raise MembershipError("该账号已购买过会员，不能再享首购。")
    if any(p.price_fen and n > 0 for p, n in _balance(db, rows)):
        raise MembershipError("付费章节还有剩余，用完或到期后再续。")
    row = MembershipPass(user_id=uid, receipt_digest=digest, **offer.model_dump())
    code = _rotate_code(row)
    db.add(row)
    db.flush()
    return code


def _operator_pass(db: Session, public_id: str, pass_id: int) -> MembershipPass:
    uid = _owner(db, public_id)
    row = db.get(MembershipPass, pass_id, populate_existing=True)
    if row is None or row.user_id != uid or row.revoked_at:
        raise MembershipError("记录不存在、账号不符或已作废。")
    return row


def reissue(db: Session, public_id: str, pass_id: int) -> str:
    row = _operator_pass(db, public_id, pass_id)
    if row.redeemed_at:
        raise MembershipError("已经兑换，不能补发。")
    return _rotate_code(row)


def revoke(db: Session, public_id: str, pass_id: int) -> None:
    _operator_pass(db, public_id, pass_id).revoked_at = datetime.utcnow()


def redeem(db: Session, user_id: int, code: str) -> RedemptionResult:
    invalid = "兑换码无效或不属于当前账号，请核对公开 ID 和兑换码。"
    compact = re.sub(r"[\s-]", "", code).upper()
    if not re.fullmatch(r"[A-F0-9]{32}", compact):
        raise MembershipError(invalid)
    _lock_account(db, user_id)
    row = db.scalar(
        select(MembershipPass)
        .filter_by(
            user_id=user_id,
            code_digest=_digest(compact),
            revoked_at=None,
        )
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise MembershipError(invalid)
    already_redeemed = row.redeemed_at is not None
    if not already_redeemed:
        row.redeemed_at = datetime.utcnow()
        if row.days:
            row.expires_at = row.redeemed_at + timedelta(days=row.days)
        db.flush()
    return RedemptionResult(**status(db, user_id).model_dump(), already_redeemed=already_redeemed)


def can_generate(db: Session, user_id: Optional[int]) -> bool:
    if user_id is None:
        return True
    rows = _passes(db, user_id)
    return not any(p.redeemed_at for p in rows) or any(n > 0 for _, n in _balance(db, rows))


def publish_chapter(db: Session, game_id: int, event_id: str) -> None:
    # Only the locked game's persisted owner can be charged. Workers can have
    # no request identity, and a rewind can republish old prose under a new ID.
    game = db.get(Game, game_id)
    if game is not None and game.user_id is not None:
        consume_chapter(db, int(game.user_id), game_id, _digest(event_id))


def consume_chapter(db: Session, user_id: Optional[int], game_id: int, key: str) -> None:
    """Must run in the same transaction as the new playable chapter."""
    if user_id is None or not db.scalar(
        select(MembershipPass.pass_id)
        .where(MembershipPass.user_id == user_id, MembershipPass.redeemed_at.is_not(None))
        .limit(1)
    ):
        return
    _lock_account(db, user_id)
    if db.get(MembershipDebit, (game_id, key)) is not None:
        return
    for row, remaining in _balance(db, _passes(db, user_id)):
        if remaining > 0:
            db.add(MembershipDebit(game_id=game_id, chapter_key=key, pass_id=row.pass_id))
            db.flush()
            return
    raise QuotaExhausted()

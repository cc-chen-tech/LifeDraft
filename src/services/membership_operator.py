"""Guided pilot administration. Run only from an authorized backend terminal."""

import re
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from getpass import getpass

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from src.database.models import (MembershipDebit, MembershipPass, SessionLocal,
                                 User)
from src.services.membership import (PLANS, MembershipError, issue, reissue,
                                     revoke, status)

_NAMES = {"trial": "免费体验", "starter": "首购包", "monthly": "月卡"}


def _show_totals() -> None:
    # Separate pass and debit totals. Joining the two before summing payments
    # would multiply the recorded price by the number of delivered chapters.
    card = MembershipPass
    with SessionLocal() as db:
        totals = db.execute(
            select(
                card.plan,
                func.count(),
                func.count(card.revoked_at),
                func.count(case((card.revoked_at.is_(None), card.redeemed_at))),
                func.sum(case((card.revoked_at.is_(None), card.price_fen), else_=0)),
            ).group_by(card.plan)
        )
        counts = {plan: (issued, void, used, amount) for plan, issued, void, used, amount in totals}
        spent = dict(
            db.execute(
                select(card.plan, func.count())
                .join(MembershipDebit, MembershipDebit.pass_id == card.pass_id)
                .group_by(card.plan)
            )
            .tuples()
            .all()
        )
    print("试运营累计汇总（含到期记录，已用章数含作废前的消耗）")
    total_fen = 0
    for plan, name in _NAMES.items():
        issued, void, used, amount = counts.get(plan, (0, 0, 0, 0))
        total_fen += amount
        print(
            f"{name}  已发 {issued}  待兑换 {issued - void - used}  已兑换 {used}  "
            f"已作废 {void}  已用 {spent.get(plan, 0)} 章"
        )
    print(f"未作废登记金额 {total_fen / 100:.2f} 元（含待兑换，到账与退款以收款方账单为准）")


def _show_account(public_id: str) -> None:
    with SessionLocal() as db:
        uid = db.scalar(select(User.user_id).filter_by(public_id=public_id))
        if uid is None:
            raise MembershipError("未找到该公开 ID，请与用户核对。")
        card = status(db, uid)
        balance = f"剩余 {card.remaining} 章" if card.enrolled else "未加入试运营"
        print(f"公开 ID {card.public_id}  ·  {balance}")
        if card.pending_plan:
            print(f"{_NAMES[card.pending_plan]}待兑换，请勿再次收款。遗失可补发。")
        elif card.paid_remaining:
            print(f"还有 {card.paid_remaining} 章付费额度，暂勿收款。用完或到期后可续月卡。")
        elif card.starter_available:
            print("可首购 9.90 元，或直接购买 29.90 元月卡。直接买月卡会用掉首购资格。")
        else:
            print("可购买 29.90 元月卡，已无首购资格。")
        for row in db.scalars(
            select(MembershipPass)
            .filter_by(user_id=uid)
            .order_by(MembershipPass.pass_id.desc())
            .limit(10)
        ):
            state = "已兑换" if row.redeemed_at else "待兑换"
            if row.expires_at:
                until = row.expires_at + timedelta(hours=8)
                state = (
                    "已到期" if row.expires_at <= datetime.utcnow() else "有效"
                ) + f"（截至北京时间 {until:%F %R}）"
            if row.revoked_at:
                state = "已作废"
            print(f"编号 {row.pass_id}  {_NAMES[row.plan]}  {row.price_fen / 100:.2f} 元  {state}")


def _confirm(message: str) -> None:
    if input(f"{message}\n确认请输入 YES，其他输入取消 > ").strip() != "YES":
        raise MembershipError("操作已取消。")


def run() -> None:
    print("story101  ·  限量会员试运营\n仅用 8 位公开 ID。请勿索取登录密钥。")
    public_id = input("用户公开 ID（输入 0 查看汇总，直接回车退出）> ").strip().upper()
    if not public_id:
        return
    if public_id == "0":
        _show_totals()
        return
    if not re.fullmatch("[A-Z0-9]{8}", public_id):
        raise MembershipError("公开 ID 应为 8 位字母或数字。")
    _show_account(public_id)
    for i, plan in enumerate(PLANS, 1):
        print(f"{i}  {_NAMES[plan.plan]}  {plan.price_fen / 100:.2f} 元  {plan.chapters} 章")
    action = input("4  补发待兑换码   5  作废   0  仅查询并退出\n请选择 > ").strip()
    if action == "0":
        return
    if action in ("4", "5"):
        number = input("请输入上方记录的编号 > ").strip()
        if not number.isdecimal() or len(number) > 10:
            raise MembershipError("编号无效。")
        if action == "5":
            _confirm(f"作废 {public_id} 的记录 {number}，将立即撤销剩余权益。此操作不会原路退款。")
            with SessionLocal.begin() as db:
                revoke(db, public_id, int(number))
            print("已作废。")
            return
        _confirm(f"补发 {public_id} 的记录 {number}，旧码随即作废。")
        with SessionLocal.begin() as db:
            code = reissue(db, public_id, int(number))
    elif action in ("1", "2", "3"):
        plan = PLANS[int(action) - 1]
        amount, receipt = 0, None
        if plan.price_fen:
            print("请在收款方账单中确认已到账。不要仅凭付款截图发码。")
            raw = input("实际收到的金额（元）> ").strip()
            if not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,2})?", raw):
                raise MembershipError("请输入元，最多保留两位小数。")
            amount = int(Decimal(raw) * 100)
            if amount != plan.price_fen:
                raise MembershipError("实收金额与所选套餐不符。")
            ask = getpass if sys.stdin.isatty() else input
            receipt = ask("收款交易单号（不回显）> ")
        _confirm(
            f"给 {public_id} 发放{_NAMES[plan.plan]}，{plan.chapters} 章，实收 {amount / 100:.2f} 元。"
        )
        # No DB locks held while waiting for the operator to check the payment.
        with SessionLocal.begin() as db:
            code = issue(db, public_id, plan.plan, amount, receipt)
    else:
        raise MembershipError("选项无效。")
    print(f"\n仅发给 {public_id}。请登录 story101 → 会员中心 → 兑换。\n兑换码  {code}")


def main() -> int:
    try:
        run()
        return 0
    except MembershipError as exc:
        print(str(exc))
    except (KeyboardInterrupt, EOFError):
        print("操作中断。若未看到兑换码，请重新查询后再操作。")
    except IntegrityError:
        print("记录冲突，请核对是否重复登记交易单号。")
    except SQLAlchemyError:
        print("会员数据暂不可用，请先查询确认结果，勿重复收款。")
    return 1


if __name__ == "__main__":
    sys.exit(main())

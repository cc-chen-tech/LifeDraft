"""Real account, redemption, and accounting boundaries for the invitation pilot."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from src.api.deps import create_token
from src.api.main import app
from src.database.models import Base, SessionLocal, User

pytestmark = pytest.mark.integration
ROOT = "/api/membership"


def _owners(db):
    for account in ("READER01", "READER02"):
        db.add(User(public_id=account, private_id=uuid4().hex))
    db.flush()


@pytest.fixture
def reader(story_edit_db):
    with SessionLocal.begin() as db:
        _owners(db)
    return TestClient(app, headers={"Authorization": f"Bearer {create_token(1)}"})


def _issue(plan="starter", amount=990, receipt="pay-123456", owner="READER01"):
    from src.services.membership import issue

    with SessionLocal.begin() as db:
        return issue(db, owner, plan, amount, receipt)


def _redeem(client, code):
    return client.post(f"{ROOT}/redeem", json={"code": code})


def test_catalog_is_live_but_existing_accounts_are_never_silently_metered(reader):
    assert TestClient(app).get(ROOT).status_code == 401
    result = reader.get(ROOT)
    assert result.status_code == 200
    assert "no-store" in result.headers["cache-control"]
    card = result.json()
    assert card["public_id"] == "READER01"
    assert not card["enrolled"] and not card["premium"]
    assert card["remaining"] is None
    assert [(p["plan"], p["price_fen"], p["chapters"], p["days"]) for p in card["plans"]] == [
        ("trial", 0, 3, None),
        ("starter", 990, 10, 30),
        ("monthly", 2990, 30, 30),
    ]
    assert "private_id" not in card


def test_only_the_bound_account_can_redeem_once_even_after_network_retry(reader):
    code = _issue()
    pending = reader.get(ROOT).json()
    assert pending["enrolled"] is False and pending["pending_plan"] == "starter"
    assert _redeem(TestClient(app), code).status_code == 401
    other = TestClient(app, headers={"Authorization": f"Bearer {create_token(2)}"})
    denied = _redeem(other, code)
    assert denied.status_code == 400 and code not in denied.text and "READER01" not in denied.text
    assert not other.get(ROOT).json()["premium"]
    assert reader.post(f"{ROOT}/redeem", json={"code": code, "plan": "monthly"}).status_code == 422
    assert not reader.get(ROOT).json()["premium"]
    first = _redeem(reader, " " + code.lower().replace("-", " ") + "  ")
    assert first.status_code == 200
    assert code not in first.text and "pay-123456" not in first.text
    card = first.json()
    assert card.pop("already_redeemed") is False and card["pending_plan"] is None
    assert card["enrolled"] and card["premium"] and not card["starter_available"]
    assert card["remaining"] == card["paid_remaining"] == 10
    assert card["active_plan"] == "starter"
    expiry = datetime.fromisoformat(card["expires_at"].replace("Z", "+00:00"))
    assert abs((expiry - datetime.now(timezone.utc)) - timedelta(days=30)) < timedelta(seconds=10)
    duplicate = _redeem(reader, code).json()
    assert duplicate.pop("already_redeemed") is True
    assert duplicate == card == reader.get(ROOT).json()
    assert reader.get("/api/voice-reading/settings").json()["sleep_mode_available"] is True
    with SessionLocal() as db:
        rows = str(db.execute(text("SELECT * FROM membership_passes")).all())
        assert code.replace("-", "").lower() not in rows.lower() and "pay-123456" not in rows


def test_operator_checks_receipt_amount_account_and_only_one_pending_pass(reader):
    from src.services.membership import MembershipError

    for bad in (
        ("starter", 989, "pay-123456"),
        ("monthly", 990, "pay-123456"),
        ("starter", 990, ""),
        ("other", 0, None),
        ("trial", 0, "pay-123456"),
        ("starter", 990, "pay-123456", "UNKNOWN1"),
    ):
        with pytest.raises(MembershipError):
            _issue(*bad)
    code = _issue()
    with pytest.raises(MembershipError):
        _issue("monthly", 2990, "pay-123457")
    with pytest.raises(MembershipError):
        _issue(receipt=" PAY-123456 ", owner="READER02")
    assert _redeem(reader, code).status_code == 200
    with pytest.raises(MembershipError):
        _issue("monthly", 2990, "pay-123458")


def test_expiry_does_not_reopen_intro_price_or_erase_unspent_trial(reader):
    from src.database.models import MembershipPass
    from src.services.membership import MembershipError, consume_chapter

    trial = _issue("trial", 0, None)
    assert _redeem(reader, trial).json()["remaining"] == 3
    assert reader.get("/api/voice-reading/settings").json()["sleep_mode_available"] is False
    with SessionLocal.begin() as db:
        consume_chapter(db, 1, 42, "slot-1")
        consume_chapter(db, 1, 42, "slot-1")
    assert reader.get(ROOT).json()["remaining"] == 2
    card = _redeem(reader, _issue()).json()
    assert card["remaining"] == 12 and card["paid_remaining"] == 10
    with SessionLocal.begin() as db:
        consume_chapter(db, 1, 43, "slot-1")
    assert reader.get(ROOT).json()["paid_remaining"] == 9
    with SessionLocal.begin() as db:
        db.query(MembershipPass).filter_by(plan="starter").one().expires_at = datetime.utcnow()
    card = reader.get(ROOT).json()
    assert card["remaining"] == 2 and not card["premium"] and not card["starter_available"]
    assert reader.get("/api/voice-reading/settings").json()["sleep_mode_available"] is False
    for args in (("starter", 990, "pay-123457"), ("trial", 0, None)):
        with pytest.raises(MembershipError):
            _issue(*args)
    renewed = _redeem(reader, _issue("monthly", 2990, "pay-123458")).json()
    assert renewed["remaining"] == 32 and renewed["premium"]


def test_monthly_first_is_a_first_purchase_and_lost_code_can_be_rotated(reader):
    from src.services.membership import MembershipError, reissue, revoke

    old = _issue("monthly", 2990, "pay-111111")
    with SessionLocal.begin() as db:
        fresh = reissue(db, "READER01", 1)
    assert _redeem(reader, old).status_code == 400
    assert _redeem(reader, fresh).json()["remaining"] == 30
    with pytest.raises(MembershipError), SessionLocal.begin() as db:
        reissue(db, "READER01", 1)
    with pytest.raises(MembershipError), SessionLocal.begin() as db:
        revoke(db, "READER02", 1)
    with SessionLocal.begin() as db:
        revoke(db, "READER01", 1)
    assert _redeem(reader, fresh).status_code == 400
    card = reader.get(ROOT).json()
    assert not card["premium"] and card["remaining"] == 0 and not card["starter_available"]
    with pytest.raises(MembershipError):
        _issue()
    with pytest.raises(MembershipError):
        _issue("monthly", 2990, "pay-111111")


def test_last_chapter_cannot_be_spent_in_two_games_even_on_distinct_connections(tmp_path):
    from src.services.membership import (QuotaExhausted, consume_chapter,
                                         issue, redeem, status)

    engine = create_engine(f"sqlite:///{tmp_path}/two.db")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        _owners(db)
        code = issue(db, "READER01", "trial", 0, None)
        redeem(db, 1, code)
        for n in range(2):
            consume_chapter(db, 1, 1, f"slot-{n}")
    gate = Barrier(2)

    def spend(game_id):
        with sessions.begin() as db:
            gate.wait(timeout=5)
            try:
                consume_chapter(db, 1, game_id, "slot-3")
            except QuotaExhausted:
                return False
            return True

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(spend, (2, 3))) == [False, True]
    with sessions() as db:
        assert status(db, 1).remaining == 0
    engine.dispose()

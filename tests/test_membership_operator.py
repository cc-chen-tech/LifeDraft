"""The exact operator command runs against an isolated service database."""

import os
import re
import subprocess
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, MembershipPass, User
from src.services.membership import consume_chapter, redeem


def test_guided_issuance_checks_the_receipt_before_returning_a_redeemable_code(tmp_path):
    url = f"sqlite:///{tmp_path}/operator.db"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add(User(public_id="READER01", private_id="never-show-private-id"))

    def run(*answers, account="reader01"):
        completed = subprocess.run(
            [sys.executable, "-m", "src.services.membership_operator"],
            input="\n".join((account, *answers)) + "\n",
            text=True,
            timeout=30,
            capture_output=True,
            env={**os.environ, "DATABASE_URL": url},
        )
        output = completed.stdout + completed.stderr
        assert "never-show-private-id" not in output and "WX123456789" not in output
        return completed.returncode, output

    assert run(account="")[0] == 0
    assert "可首购" in run("0")[1]
    assert run("2", "9.899")[0] != 0
    assert run("2", "9.90", "WX123456789", "no")[0] != 0
    with sessions() as db:
        assert db.query(MembershipPass).count() == 0
    code, output = run("2", "9.9", "WX123456789", "YES")
    assert code == 0, output
    match = re.search(r"\b[A-F0-9]{4}(?:-[A-F0-9]{4}){7}\b", output)
    assert match, output
    assert "请勿再次收款" in run("0")[1]
    with sessions.begin() as db:
        assert redeem(db, 1, match.group()).remaining == 10
    code, output = run("0")
    assert code == 0 and "剩余 10 章" in output and match.group() not in output
    assert "暂勿收款" in output
    code, output = run("2", "9.9", "WX123456789", "YES")
    assert code != 0 and "已登记" in output
    with sessions.begin() as db:
        consume_chapter(db, 1, 42, "new-chapter")
    code, report = run(account="0")
    assert code == 0 and "READER01" not in report and match.group() not in report
    assert "首购包  已发 1  待兑换 0  已兑换 1  已作废 0  已用 1 章" in report
    assert "未作废登记金额 9.90 元" in report
    assert run("5", "1", "YES")[0] == 0
    code, report = run(account="0")
    assert code == 0 and "已作废 1  已用 1 章" in report and "未作废登记金额 0.00 元" in report
    assert run("3", "29.90", "WX123456789", "YES")[0] != 0
    assert run("3", "29.90", "WX223456789", "YES")[0] == 0
    code, replacement = run("4", "2", "YES")
    assert code == 0 and "兑换码  " in replacement
    code, report = run(account="0")
    assert code == 0 and "月卡  已发 1  待兑换 1  已兑换 0  已作废 0  已用 0 章" in report
    assert "未作废登记金额 29.90 元" in report
    engine.dispose()

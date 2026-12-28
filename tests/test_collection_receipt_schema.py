"""An existing receipt table must survive database startup."""

import os
import subprocess
import sys

import pytest


@pytest.mark.integration
def test_existing_collection_receipts_gain_nullable_image_identity(tmp_path):
    # Import the application with a dedicated engine, as a server restart would.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from src.database.models import engine, init_db

assert engine.dialect.name == "sqlite" and engine.url.database == sys.argv[1]
with engine.begin() as db:
    db.exec_driver_sql("CREATE TABLE collection_image_jobs (job_id TEXT PRIMARY KEY, image_id INTEGER)")
    db.exec_driver_sql("INSERT INTO collection_image_jobs VALUES ('original', 7)")
init_db()
init_db()
with engine.connect() as db:
    row = db.exec_driver_sql("SELECT job_id, image_id, result_fingerprint, source_scope FROM collection_image_jobs").one()
assert tuple(row) == ("original", 7, None, None)
""",
            str(tmp_path / "existing.db"),
        ],
        env={**os.environ, "DATABASE_URL": f"sqlite:///{tmp_path / 'existing.db'}"},
        check=True,
    )


@pytest.mark.integration
def test_upgrade_preserves_only_verifiable_live_image_sources(tmp_path):
    # A worker from before the upgrade can still complete and release its
    # active key, without knowing about the new source column.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json
import sys
from src.database.models import engine, init_db

assert engine.dialect.name == "sqlite" and engine.url.database == sys.argv[1]
scope = json.dumps(["branch:1", 2]) + ":"
suffix = "24:item:桥:青"
with engine.begin() as db:
    db.exec_driver_sql(
        "CREATE TABLE collection_image_jobs (job_id TEXT PRIMARY KEY, game_id INTEGER, "
        "entity_type TEXT, name TEXT, active_key TEXT, status TEXT, updated_at TEXT)"
    )
    db.exec_driver_sql(
        "INSERT INTO collection_image_jobs VALUES (?, 24, 'item', '桥:青', ?, ?, 'unchanged')",
        [
            ("live", scope + suffix, "running"),
            ("queued", "[null, 1]:" + suffix, "queued"),
            ("terminal", None, "succeeded"),
            ("failed", scope + suffix, "failed"),
            ("wrong", scope + "25:item:桥:青", "running"),
            ("bad", "broken:" + suffix, "running"),
            ("boolean", "[null, true]:" + suffix, "running"),
            ("alias", scope + suffix + "桥", "running"),
        ],
    )
init_db()
with engine.begin() as db:
    db.exec_driver_sql(
        "UPDATE collection_image_jobs SET status='succeeded', active_key=NULL WHERE job_id='live'"
    )
init_db()
with engine.connect() as db:
    rows = db.exec_driver_sql("SELECT job_id, source_scope, updated_at FROM collection_image_jobs").all()
assert len(rows) == 8
expected = {"live": scope, "queued": "[null, 1]:"}
for job_id, source, stamp in rows:
    assert source == expected.get(job_id), job_id
    assert stamp == "unchanged"
""",
            str(tmp_path / "upgrade.db"),
        ],
        env={**os.environ, "DATABASE_URL": f"sqlite:///{tmp_path / 'upgrade.db'}"},
        check=True,
    )

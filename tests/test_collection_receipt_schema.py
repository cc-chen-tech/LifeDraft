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

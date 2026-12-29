"""Exercise startup and rollback against snapshots written by a pre-upgrade server."""

import os
import subprocess
import sys

import pytest


@pytest.mark.integration
def test_snapshot_image_column_survives_old_readers_and_writers(tmp_path):
    path = str(tmp_path / "snapshots.db")
    # A separate interpreter exercises the server engine and init_db, not a
    # replacement or an in-memory metadata-only schema.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from sqlalchemy import inspect
from src.database.models import GameState, SessionLocal, engine, init_db

assert engine.url.database == sys.argv[1] and engine.dialect.name == "sqlite"
insert = "INSERT INTO game_states (game_id, week, age, state_json) VALUES (9, 1, 30, '{}')"
with engine.begin() as db:
    db.exec_driver_sql('''CREATE TABLE game_states (
        state_id INTEGER PRIMARY KEY, game_id INTEGER, week INTEGER, age INTEGER,
        state_json JSON, created_at DATETIME, is_save_point BOOLEAN, save_name TEXT)''')
    db.exec_driver_sql(insert)
with SessionLocal() as db:
    assert db.get(GameState, 1).state_json == {}
init_db()
column = next(c for c in inspect(engine).get_columns("game_states") if c["name"] == "collection_images")
assert column["nullable"]
with engine.begin() as db:
    assert db.exec_driver_sql("SELECT collection_images FROM game_states").scalar_one() is None
    db.exec_driver_sql("INSERT INTO game_states (game_id, week, age, state_json, collection_images) "
                       "VALUES (9, 1, 30, '{}', ?)", ('{"version":1,"images":[]}',))
    db.exec_driver_sql(insert)
init_db()
with engine.connect() as db:
    assert list(db.exec_driver_sql("SELECT state_json FROM game_states")) == [("{}",)] * 3
    assert list(db.exec_driver_sql("SELECT collection_images FROM game_states ORDER BY state_id").scalars()) == [
        None, '{"version":1,"images":[]}', None,
    ]
""",
            path,
        ],
        env={**os.environ, "DATABASE_URL": f"sqlite:///{path}"},
        check=True,
    )

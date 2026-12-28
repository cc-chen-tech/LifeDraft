"""A delayed cleanup must never remove a just-committed save."""

import pytest
from sqlalchemy import create_engine, event, null
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, Game, GameState
from src.database.state_repository import StateRepository

pytestmark = pytest.mark.integration


def snapshot(label, *, game_id=1, manual=False):
    return GameState(
        game_id=game_id, week=1, age=20, state_json={"save_branch": label}, is_save_point=manual
    )


@pytest.fixture
def sessions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'saves.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    try:
        with factory.begin() as db:
            db.add_all([Game(game_id=1), Game(game_id=2)])
            db.add_all(
                [
                    snapshot("other", game_id=2),
                    snapshot("manual", manual=True),
                    snapshot("legacy", manual=null()),
                    snapshot("old"),
                    snapshot("current"),
                ]
            )
        yield factory
    finally:
        engine.dispose()


def remaining(sessions):
    with sessions() as db:
        return [
            row.state_json["save_branch"]
            for row in db.query(GameState).order_by(GameState.state_id)
        ]


@pytest.mark.parametrize("reuse_id", [False, True])
def test_prune_keeps_a_save_committed_just_before_delete(sessions, reuse_id):
    repo = StateRepository()
    repo.AUTO_SNAPSHOT_KEEP_COUNT = 2
    with sessions() as cleanup:

        # Pause the real DELETE at the driver boundary. The other connection
        # can commit a rewind after the cleanup has decided what to retain.
        @event.listens_for(cleanup.connection(), "before_cursor_execute")
        def publish(conn, cursor, sql, parameters, context, many):
            if not sql.lstrip().upper().startswith("DELETE FROM GAME_STATES"):
                return
            with sessions.begin() as writer:
                assert writer.connection().connection is not conn.connection
                if reuse_id:
                    # SQLite can reuse rowids after removal of the highest rows.
                    auto = writer.query(GameState).filter(
                        GameState.game_id == 1, GameState.is_save_point.is_not(True)
                    )
                    first = auto.order_by(GameState.state_id).first().state_id
                    auto.delete(synchronize_session=False)
                fresh = snapshot("rewound")
                writer.add(fresh)
                writer.flush()
                if reuse_id:
                    assert fresh.state_id == first

        pruned = repo._prune_old_auto_snapshots(cleanup, 1)
    retained = ["rewound"] if reuse_id else ["current", "rewound"]
    assert remaining(sessions) == ["other", "manual", *retained]
    assert pruned == (0 if reuse_id else 2)


@pytest.mark.parametrize("keep", [0, -1, 5])
def test_disabled_or_unfilled_retention_preserves_all_rows(sessions, keep):
    repo = StateRepository()
    repo.AUTO_SNAPSHOT_KEEP_COUNT = keep
    with sessions() as db:
        assert repo._prune_old_auto_snapshots(db, 1) == 0
    assert remaining(sessions) == ["other", "manual", "legacy", "old", "current"]

from datetime import UTC, datetime, timedelta
from pathlib import Path

from backend import db


def test_ryland_db_path_is_used_for_startup_and_purge(tmp_path, monkeypatch):
    monkeypatch.delenv("RYLAND_DB_PATH", raising=False)
    assert db.db_path() == Path(db.__file__).parent / "curriculum.db"

    database = tmp_path / "volume" / "curriculum.db"
    assert not database.parent.exists()
    monkeypatch.setenv("RYLAND_DB_PATH", str(database))
    assert db.db_path() == database

    db.init_db()
    assert database.is_file()

    expired_id = "11111111-1111-1111-1111-111111111111"
    deleted_at = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    with db.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO User
                (id, email, password, username, email_verified, deleted_at)
            VALUES (?, ?, ?, ?, 1, ?)
            """,
            (expired_id, "gone@example.com", "x", "gone", deleted_at),
        )

    assert db.purge_expired_accounts() == 1
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM User WHERE id = ?",
            (expired_id,),
        ).fetchone()
    assert row is None

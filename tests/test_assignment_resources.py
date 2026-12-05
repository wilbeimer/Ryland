"""Assignment detail includes only usable attached catalog resources."""

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.db import (
    add_assignment_to_db,
    add_course_to_db,
    add_user_to_db,
    add_week_to_db,
    init_db,
)
from backend.endpoints import app
from backend.link_check import LinkStatus
from backend.models import Assignment, AssignmentType, Course, User, Week

SEEDED_USER = UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture
def client(tmp_path, monkeypatch):
    database = tmp_path / "curriculum.db"
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")

    @contextmanager
    def get_conn(path=database):
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.commit()
            conn.close()

    monkeypatch.setattr("backend.db.get_conn", get_conn)
    monkeypatch.setattr("backend.resources.SEED_PATH", empty)
    init_db()
    add_user_to_db(
        User(
            id=SEEDED_USER,
            email="test@mail.com",
            password=SecretStr("password"),
        )
    )
    with TestClient(app) as test_client:
        yield test_client


def _assignment() -> str:
    course_id = uuid4()
    week_id = uuid4()
    assignment_id = uuid4()
    add_course_to_db(
        Course(
            id=course_id,
            user_id=SEEDED_USER,
            name="Linear algebra",
            description="Vectors",
        )
    )
    add_week_to_db(
        Week(
            id=week_id,
            course_id=course_id,
            week_number=1,
            description="Vectors",
        )
    )
    add_assignment_to_db(
        Assignment(
            id=assignment_id,
            week_id=week_id,
            type=AssignmentType.TEXT,
            name="Vector practice",
            description="Solve the set",
            rubric={"criteria": []},
            due_date=datetime(2026, 12, 1, 17, tzinfo=UTC),
        )
    )
    return str(assignment_id)


def _resource(resource_id, *, title, url, status, ok, last_checked):
    from backend import db

    with db.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO Resource (
                id, title, url, type, topics, source, last_checked, ok, status
            ) VALUES (?, ?, ?, 'article', '[]', 'manual', ?, ?, ?)
            """,
            (resource_id, title, url, last_checked, ok, status),
        )
        return resource_id


def _attach(assignment_id, resource_id):
    from backend import db

    with db.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO AssignmentResource (assignment_id, resource_id)
            VALUES (?, ?)
            """,
            (assignment_id, resource_id),
        )


def test_assignment_detail_returns_only_approved_ok_resources(client):
    assignment_id = _assignment()
    fresh = datetime.now(UTC).isoformat()
    usable_id = str(uuid4())
    pending_id = str(uuid4())
    dead_id = str(uuid4())
    _resource(
        usable_id,
        title="Linear algebra notes",
        url="https://example.com/linalg",
        status="approved",
        ok=1,
        last_checked=fresh,
    )
    _resource(
        pending_id,
        title="Pending notes",
        url="https://example.com/pending",
        status="pending",
        ok=1,
        last_checked=fresh,
    )
    _resource(
        dead_id,
        title="Dead notes",
        url="https://example.com/dead",
        status="approved",
        ok=0,
        last_checked=fresh,
    )
    for resource_id in (usable_id, pending_id, dead_id):
        _attach(assignment_id, resource_id)

    response = client.get(f"/assignments/{assignment_id}")
    assert response.status_code == 200
    resources = response.json()["resources"]
    assert resources == [
        {
            "id": usable_id,
            "title": "Linear algebra notes",
            "type": "article",
            "url": "https://example.com/linalg",
        }
    ]


def test_stale_recheck_runs_after_the_response(client, monkeypatch):
    assignment_id = _assignment()
    checked = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    fresh = datetime.now(UTC).isoformat()
    dead_id = str(uuid4())
    unknown_id = str(uuid4())
    fresh_id = str(uuid4())
    _resource(
        dead_id,
        title="Old notes",
        url="https://example.com/old",
        status="approved",
        ok=1,
        last_checked=checked,
    )
    _resource(
        unknown_id,
        title="Uncertain notes",
        url="https://example.com/uncertain",
        status="approved",
        ok=1,
        last_checked=checked,
    )
    _resource(
        fresh_id,
        title="Fresh notes",
        url="https://example.com/fresh",
        status="approved",
        ok=1,
        last_checked=fresh,
    )
    _attach(assignment_id, dead_id)
    _attach(assignment_id, unknown_id)
    _attach(assignment_id, fresh_id)
    calls = []

    def fake_check(url):
        calls.append(url)
        outcome = "dead" if url.endswith("/old") else "unknown"
        return LinkStatus(outcome=outcome, url=url)

    monkeypatch.setattr("backend.resources.check_link", fake_check)

    response = client.get(f"/assignments/{assignment_id}")
    assert response.status_code == 200
    returned = {item["id"] for item in response.json()["resources"]}
    assert returned == {dead_id, unknown_id, fresh_id}
    assert set(calls) == {
        "https://example.com/old",
        "https://example.com/uncertain",
    }
    assert "https://example.com/fresh" not in calls

    from backend import db

    with db.get_conn() as conn:
        rows = {
            row["id"]: row
            for row in conn.execute(
                "SELECT id, ok, last_checked FROM Resource WHERE id IN (?, ?, ?)",
                (dead_id, unknown_id, fresh_id),
            ).fetchall()
        }
    assert rows[dead_id]["ok"] == 0
    assert rows[unknown_id]["ok"] == 1
    assert rows[fresh_id]["ok"] == 1
    assert rows[fresh_id]["last_checked"] == fresh
    for resource_id in (dead_id, unknown_id):
        assert datetime.fromisoformat(
            rows[resource_id]["last_checked"]
        ) > datetime.fromisoformat(checked)

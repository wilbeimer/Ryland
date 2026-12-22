"""Course resources lists only usable attachments the owner can see."""

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.auth import get_current_user
from backend.db import (
    add_assignment_to_db,
    add_course_to_db,
    add_user_to_db,
    add_week_to_db,
    get_user_by_id,
    init_db,
)
from backend.endpoints import app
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


def _course_with_two_weeks() -> tuple[str, str, str]:
    course_id = uuid4()
    week_one = uuid4()
    week_two = uuid4()
    assignment_one = uuid4()
    assignment_two = uuid4()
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
            id=week_one,
            course_id=course_id,
            week_number=1,
            description="Vectors",
        )
    )
    add_week_to_db(
        Week(
            id=week_two,
            course_id=course_id,
            week_number=2,
            description="Matrices",
        )
    )
    add_assignment_to_db(
        Assignment(
            id=assignment_one,
            week_id=week_one,
            type=AssignmentType.TEXT,
            name="Vector practice",
            description="Solve the set",
            rubric={"criteria": []},
            due_date=datetime(2026, 12, 1, 17, tzinfo=UTC),
        )
    )
    add_assignment_to_db(
        Assignment(
            id=assignment_two,
            week_id=week_two,
            type=AssignmentType.TEXT,
            name="Matrix practice",
            description="Multiply matrices",
            rubric={"criteria": []},
            due_date=datetime(2026, 12, 8, 17, tzinfo=UTC),
        )
    )
    return str(course_id), str(assignment_one), str(assignment_two)


def _resource(resource_id, *, title, url, status, ok):
    from backend import db

    with db.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO Resource (
                id, title, url, type, topics, source, last_checked, ok, status
            ) VALUES (?, ?, ?, 'article', '[]', 'manual', ?, ?, ?)
            """,
            (
                resource_id,
                title,
                url,
                datetime.now(UTC).isoformat(),
                ok,
                status,
            ),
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


def test_owner_sees_usable_resources_grouped_by_week(client):
    course_id, assignment_one, assignment_two = _course_with_two_weeks()
    usable_one = str(uuid4())
    usable_two = str(uuid4())
    pending_id = str(uuid4())
    dead_id = str(uuid4())
    _resource(
        usable_one,
        title="Linear algebra notes",
        url="https://example.com/linalg",
        status="approved",
        ok=1,
    )
    _resource(
        usable_two,
        title="Matrix notes",
        url="https://example.com/matrices",
        status="approved",
        ok=1,
    )
    _resource(
        pending_id,
        title="Pending notes",
        url="https://example.com/pending",
        status="pending",
        ok=1,
    )
    _resource(
        dead_id,
        title="Dead notes",
        url="https://example.com/dead",
        status="approved",
        ok=0,
    )
    _attach(assignment_one, usable_one)
    _attach(assignment_one, pending_id)
    _attach(assignment_one, dead_id)
    _attach(assignment_two, usable_two)

    response = client.get(f"/courses/{course_id}/resources")
    assert response.status_code == 200
    assert response.json() == [
        {
            "week_number": 1,
            "assignments": [
                {
                    "id": assignment_one,
                    "name": "Vector practice",
                    "resources": [
                        {
                            "id": usable_one,
                            "title": "Linear algebra notes",
                            "type": "article",
                            "url": "https://example.com/linalg",
                        }
                    ],
                }
            ],
        },
        {
            "week_number": 2,
            "assignments": [
                {
                    "id": assignment_two,
                    "name": "Matrix practice",
                    "resources": [
                        {
                            "id": usable_two,
                            "title": "Matrix notes",
                            "type": "article",
                            "url": "https://example.com/matrices",
                        }
                    ],
                }
            ],
        },
    ]


def test_empty_course_resources_returns_empty_list(client):
    course_id, _, _ = _course_with_two_weeks()
    response = client.get(f"/courses/{course_id}/resources")
    assert response.status_code == 200
    assert response.json() == []


def test_other_user_course_resources_return_404(client):
    course_id, assignment_one, _ = _course_with_two_weeks()
    usable_id = str(uuid4())
    _resource(
        usable_id,
        title="Linear algebra notes",
        url="https://example.com/linalg",
        status="approved",
        ok=1,
    )
    _attach(assignment_one, usable_id)

    other_id = uuid4()
    add_user_to_db(
        User(
            id=other_id,
            email="other@mail.com",
            password=SecretStr("password"),
        )
    )

    def _other_user():
        return get_user_by_id(str(other_id))

    app.dependency_overrides[get_current_user] = _other_user
    denied = client.get(f"/courses/{course_id}/resources")
    assert denied.status_code == 404

    app.dependency_overrides[get_current_user] = lambda: get_user_by_id(
        str(SEEDED_USER)
    )
    owned = client.get(f"/courses/{course_id}/resources")
    assert owned.status_code == 200
    assert owned.json()[0]["assignments"][0]["resources"][0]["id"] == usable_id

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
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
from backend.models import (
    SUBMISSION_TEXT_MAX,
    Assignment,
    AssignmentType,
    Course,
    User,
    Week,
)

SEEDED_USER = UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture
def client(tmp_path, monkeypatch):
    database = tmp_path / "curriculum.db"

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


def _add_text_assignment() -> UUID:
    course_id = uuid4()
    week_id = uuid4()
    assignment_id = uuid4()
    add_course_to_db(
        Course(
            id=course_id,
            user_id=SEEDED_USER,
            name="Writing",
            description="Short responses",
        )
    )
    add_week_to_db(
        Week(
            id=week_id,
            course_id=course_id,
            week_number=1,
            description="Week one",
        )
    )
    add_assignment_to_db(
        Assignment(
            id=assignment_id,
            week_id=week_id,
            type=AssignmentType.TEXT,
            name="Explain a join",
            description="Write a few sentences.",
            rubric={"criteria": []},
            due_date=datetime.now(UTC) + timedelta(days=3),
        )
    )
    return assignment_id


def test_owner_can_submit_and_list_newest_first(client: TestClient):
    assignment_id = _add_text_assignment()
    path = f"/assignments/{assignment_id}/submissions"

    missing = client.post(
        f"/assignments/{uuid4()}/submissions",
        json={"text": "hello"},
    )
    assert missing.status_code == 404

    blank = client.post(path, json={"text": "   "})
    assert blank.status_code == 422

    too_long = client.post(path, json={"text": "a" * (SUBMISSION_TEXT_MAX + 1)})
    assert too_long.status_code == 422

    first = client.post(path, json={"text": "first draft"})
    assert first.status_code == 201
    created = first.json()
    assert created["assignment_id"] == str(assignment_id)
    assert created["content"] == {"text": "first draft"}
    assert created["grade"] is None

    second = client.post(path, json={"text": "  revised answer  "})
    assert second.status_code == 201
    assert second.json()["content"] == {"text": "revised answer"}
    assert second.json()["id"] != created["id"]

    listed = client.get(path)
    assert listed.status_code == 200
    rows = listed.json()
    assert [row["content"]["text"] for row in rows] == [
        "revised answer",
        "first draft",
    ]
    assert rows[0]["submission_time"] >= rows[1]["submission_time"]
    assert all(row["grade"] is None for row in rows)


def test_other_user_submission_routes_return_404(client: TestClient):
    assignment_id = _add_text_assignment()
    path = f"/assignments/{assignment_id}/submissions"

    owned = client.post(path, json={"text": "the owner's answer"})
    assert owned.status_code == 201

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
    denied_post = client.post(path, json={"text": "not yours"})
    denied_get = client.get(path)
    assert denied_post.status_code == 404
    assert denied_get.status_code == 404

    app.dependency_overrides[get_current_user] = lambda: get_user_by_id(
        str(SEEDED_USER)
    )
    listed = client.get(path)
    assert listed.status_code == 200
    assert [row["content"]["text"] for row in listed.json()] == ["the owner's answer"]

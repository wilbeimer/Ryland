"""Text assignments store a plain-text rubric produced with the assignment."""

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from agent.agent_loop import CONTEXT_FILE
from agent.tools import create_assignment
from backend.db import (
    add_assignment_to_db,
    add_course_to_db,
    add_user_to_db,
    add_week_to_db,
    get_assignments,
    init_db,
)
from backend.endpoints import app
from backend.models import Assignment, AssignmentType, Course, User, Week

SEEDED_USER = UUID("00000000-0000-0000-0000-000000000001")

TEXT_RUBRIC = {
    "criteria": [
        {
            "name": "Understanding",
            "description": (
                "Explains the difference between INNER JOIN and LEFT JOIN "
                "in the student's own words."
            ),
            "points": 4,
        },
        {
            "name": "Correctness",
            "description": (
                "The example query keeps unmatched left-table rows only "
                "for the LEFT JOIN case."
            ),
            "points": 4,
        },
        {
            "name": "Completeness",
            "description": (
                "Covers both join types named in the prompt and when each "
                "one is the better choice."
            ),
            "points": 2,
        },
    ]
}


@pytest.fixture
def db(tmp_path, monkeypatch):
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
    return database


@pytest.fixture
def client(db):
    with TestClient(app) as test_client:
        yield test_client


def _week() -> UUID:
    course_id = uuid4()
    week_id = uuid4()
    add_course_to_db(
        Course(
            id=course_id,
            user_id=SEEDED_USER,
            name="SQL joins",
            description="Query two tables",
        )
    )
    add_week_to_db(
        Week(
            id=week_id,
            course_id=course_id,
            week_number=1,
            description="INNER JOIN and LEFT JOIN",
        )
    )
    return week_id


def test_create_text_assignment_stores_rubric_with_the_assignment(db):
    week_id = _week()
    result, is_error = create_assignment(
        {
            "week_id": str(week_id),
            "assignment_type": "text",
            "assignment_name": "Join types",
            "assignment_description": (
                "Explain INNER JOIN and LEFT JOIN, and give one query for each."
            ),
            "rubric": TEXT_RUBRIC,
        }
    )

    assert is_error is False
    stored = get_assignments(week_id)
    assert len(stored) == 1
    assert stored[0]["id"] == result["assignment_id"]
    assert stored[0]["type"] == "text"
    assert stored[0]["rubric"] == TEXT_RUBRIC


def test_create_text_assignment_rejects_formatting_only_rubric(db):
    week_id = _week()
    result, is_error = create_assignment(
        {
            "week_id": str(week_id),
            "assignment_type": "text",
            "assignment_name": "Join types",
            "assignment_description": "Explain INNER JOIN and LEFT JOIN.",
            "rubric": {
                "criteria": [
                    {
                        "name": "Formatting",
                        "description": (
                            "Specifies the font and spacing used in the submission."
                        ),
                        "points": 10,
                    }
                ]
            },
        }
    )

    assert is_error is True
    assert "Formatting" in result["content"]
    assert "font" in result["content"].lower()
    assert get_assignments(week_id) == []


def test_create_text_assignment_accepts_css_and_file_format_topics(db):
    week_id = _week()
    rubric = {
        "criteria": [
            {
                "name": "Layout",
                "description": "Sets the page layout with CSS grid.",
                "points": 4,
            },
            {
                "name": "Fonts",
                "description": "Chooses a readable font stack for body text.",
                "points": 3,
            },
            {
                "name": "File format",
                "description": (
                    "Explains why CSV is a better file format than JSON here, "
                    "and when a PDF export is the wrong choice."
                ),
                "points": 3,
            },
        ]
    }
    result, is_error = create_assignment(
        {
            "week_id": str(week_id),
            "assignment_type": "text",
            "assignment_name": "CSS and data formats",
            "assignment_description": (
                "Explain CSS grid layout, font stacks, and CSV versus JSON."
            ),
            "rubric": rubric,
        }
    )

    assert is_error is False
    stored = get_assignments(week_id)
    assert len(stored) == 1
    assert stored[0]["id"] == result["assignment_id"]
    assert stored[0]["rubric"] == rubric


def test_create_text_assignment_rejects_empty_criteria(db):
    week_id = _week()
    _result, is_error = create_assignment(
        {
            "week_id": str(week_id),
            "assignment_type": "text",
            "assignment_name": "Join types",
            "assignment_description": "Explain INNER JOIN and LEFT JOIN.",
            "rubric": {"criteria": []},
        }
    )

    assert is_error is True
    assert "criteria" in _result["content"]
    assert get_assignments(week_id) == []


def test_missing_rubric_does_not_break_assignment_reads(client, db):
    week_id = _week()
    assignment_id = uuid4()
    add_assignment_to_db(
        Assignment(
            id=assignment_id,
            week_id=week_id,
            type=AssignmentType.TEXT,
            name="Legacy prompt",
            description="Write a short explanation.",
            rubric={"criteria": []},
            due_date=datetime.now(UTC) + timedelta(days=2),
        )
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE Assignment SET rubric = ? WHERE id = ?",
            ("null", str(assignment_id)),
        )
        conn.commit()

    listed = client.get(f"/weeks/{week_id}/assignments")
    assert listed.status_code == 200
    assert listed.json()[0]["id"] == str(assignment_id)
    assert listed.json()[0]["rubric"] == {}

    detail = client.get(f"/assignments/{assignment_id}")
    assert detail.status_code == 200
    assert detail.json()["name"] == "Legacy prompt"
    assert detail.json()["rubric"] == {}

    calendar = client.get("/calendar/weeks")
    assert calendar.status_code == 200
    names = [
        assignment["name"]
        for week in calendar.json()
        for assignment in week["assignments"]
    ]
    assert "Legacy prompt" in names


def test_context_requires_plain_text_rubric_criteria():
    prompt = CONTEXT_FILE.read_text()
    lowered = prompt.lower()
    assert "understanding" in lowered
    assert "correctness" in lowered
    assert "completeness" in lowered
    assert "plain text" in lowered or "plain-text" in lowered
    assert "font" in lowered
    assert "spacing" in lowered

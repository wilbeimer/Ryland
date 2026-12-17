"""Invite-code sign-up and the daily generation cap."""

import re
import sqlite3
import time
from contextlib import contextmanager
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from agent.agent_loop import AgentRunResult
from backend import db
from backend.auth import get_current_user
from backend.db import add_user_to_db, init_db
from backend.endpoints import app
from backend.models import User

SEEDED_USER = UUID("00000000-0000-0000-0000-000000000001")
GENERATE_BODY = {
    "goal": "Learn SQL joins",
    "level": "beginner",
    "time_available": "4 hours a week for 3 weeks",
    "timezone": "America/New_York",
}
SIGNUP_BODY = {
    "username": "ada",
    "password": "correct-horse",
    "email": "ada@example.com",
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    database = tmp_path / "curriculum.db"

    @contextmanager
    def connect(path=database):
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.commit()
            conn.close()

    monkeypatch.setattr("backend.db.get_conn", connect)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("BREVO_API_KEY", raising=False)
    monkeypatch.delenv("RYLAND_DEV_SEED", raising=False)
    from backend import endpoints

    endpoints._jobs.clear()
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

    endpoints._jobs.clear()


def _usernames() -> list[str]:
    with db.get_conn() as conn:
        rows = conn.execute("SELECT username FROM User").fetchall()
    return [row["username"] for row in rows]


def _wait_until_finished(client: TestClient, job_id: str) -> dict:
    deadline = time.time() + 5
    last = None
    while time.time() < deadline:
        response = client.get(f"/courses/generate/{job_id}")
        assert response.status_code == 200
        last = response.json()
        if last["status"] in {"succeeded", "incomplete", "failed"}:
            return last
        time.sleep(0.02)
    raise AssertionError(last)


def test_signup_rejects_wrong_invite_code_when_set(client: TestClient, monkeypatch):
    monkeypatch.setenv("RYLAND_INVITE_CODE", "let-me-in")

    missing = client.post("/auth/signup", json=SIGNUP_BODY)
    assert missing.status_code == 403
    assert missing.json()["detail"] == "A valid invite code is required"

    wrong = client.post(
        "/auth/signup",
        json={**SIGNUP_BODY, "invite_code": "not-the-code"},
    )
    assert wrong.status_code == 403
    assert wrong.json()["detail"] == "A valid invite code is required"
    assert "ada" not in _usernames()

    created = client.post(
        "/auth/signup",
        json={**SIGNUP_BODY, "invite_code": "let-me-in"},
    )
    assert created.status_code == 201
    assert created.json()["username"] == "ada"


def test_signin_restores_deleted_account_without_invite_code(
    client: TestClient, monkeypatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv("RYLAND_INVITE_CODE", "let-me-in")
    app.dependency_overrides.pop(get_current_user, None)

    created = client.post(
        "/auth/signup",
        json={**SIGNUP_BODY, "invite_code": "let-me-in"},
    )
    assert created.status_code == 201
    output = capsys.readouterr().out
    match = re.search(r"token=([^&\s]+)", output)
    assert match, output
    verified = client.post("/auth/verify", json={"token": match.group(1)})
    assert verified.status_code == 200

    signed = client.post(
        "/auth/signin",
        json={"username": "ada", "password": "correct-horse"},
    )
    assert signed.status_code == 200
    deleted = client.request(
        "DELETE",
        "/auth/account",
        headers={"Authorization": f"Bearer {signed.json()['token']}"},
        json={"password": "correct-horse"},
    )
    assert deleted.status_code == 204

    restored = client.post(
        "/auth/signin",
        json={"username": "ada", "password": "correct-horse"},
    )
    assert restored.status_code == 200
    assert restored.json()["restored"] is True


def test_generate_per_user_daily_cap_returns_429(client: TestClient, monkeypatch):
    monkeypatch.setenv("RYLAND_DAILY_GENERATIONS_PER_USER", "1")

    def fake_run_generation(**kwargs):
        return AgentRunResult(course_id=None, summary="skipped", completed=True)

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)

    first = client.post("/courses/generate", json=GENERATE_BODY)
    assert first.status_code == 202
    finished = _wait_until_finished(client, first.json()["job_id"])
    assert finished["status"] == "failed"

    blocked = client.post("/courses/generate", json=GENERATE_BODY)
    assert blocked.status_code == 429
    assert blocked.json()["detail"] == "Daily limit reached, try again tomorrow"

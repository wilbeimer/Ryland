import re
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import db
from backend.auth import get_current_user, password_reset_link, verification_link
from backend.db import init_db
from backend.endpoints import app
from backend.rate_limit import AUTH_RATE_LIMIT_DETAIL, reset_auth_rate_limits


@pytest.fixture
def client(tmp_path, monkeypatch, act_as_seed_user):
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
    monkeypatch.delenv("SMTP_FROM", raising=False)
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("BREVO_API_KEY", raising=False)
    monkeypatch.delenv("RYLAND_DEV_SEED", raising=False)
    app.dependency_overrides.pop(get_current_user, None)
    init_db()

    with TestClient(app) as test_client:
        yield test_client


def _verification_token(capsys: pytest.CaptureFixture[str]) -> str:
    output = capsys.readouterr().out
    match = re.search(r"token=([^&\s]+)", output)
    assert match, output
    return match.group(1)


def test_public_links_strip_trailing_slash(monkeypatch):
    monkeypatch.setenv("APP_PUBLIC_URL", "https://ryland.example/")
    assert verification_link("tok") == "https://ryland.example/verify-email?token=tok"
    assert (
        password_reset_link("tok") == "https://ryland.example/reset-password?token=tok"
    )

    monkeypatch.setenv("APP_PUBLIC_URL", "   ")
    assert verification_link("tok").startswith("http://localhost:5173/verify-email?")


def test_auth_routes_return_429_when_rate_limited(client: TestClient, monkeypatch):
    monkeypatch.setenv("AUTH_RATE_LIMIT", "1")
    sign_in = {"username": "nobody", "password": "wrong-password-1"}
    assert client.post("/auth/signin", json=sign_in).status_code == 401
    blocked = client.post("/auth/signin", json=sign_in)
    assert blocked.status_code == 429
    assert blocked.json()["detail"] == AUTH_RATE_LIMIT_DETAIL

    forged = {"X-Real-IP": "203.0.113.8", "X-Forwarded-For": "198.51.100.20"}
    assert client.post("/auth/signin", json=sign_in, headers=forged).status_code == 429

    reset_auth_rate_limits()
    assert client.post("/auth/resend", json=sign_in).status_code == 401
    assert client.post("/auth/resend", json=sign_in).status_code == 429

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    reset_auth_rate_limits()
    preferred = {"X-Real-IP": "203.0.113.8", "X-Forwarded-For": "198.51.100.20"}
    assert (
        client.post("/auth/signin", json=sign_in, headers=preferred).status_code == 401
    )
    same_real_ip = {"X-Real-IP": "203.0.113.8", "X-Forwarded-For": "198.51.100.99"}
    assert (
        client.post("/auth/signin", json=sign_in, headers=same_real_ip).status_code
        == 429
    )
    forwarded_only = {"X-Forwarded-For": "203.0.113.9, 10.0.0.4"}
    other_forwarded = {"X-Forwarded-For": "203.0.113.10"}
    assert (
        client.post("/auth/signin", json=sign_in, headers=forwarded_only).status_code
        == 401
    )
    assert (
        client.post("/auth/signin", json=sign_in, headers=other_forwarded).status_code
        == 401
    )
    assert (
        client.post("/auth/signin", json=sign_in, headers=forwarded_only).status_code
        == 429
    )

    reset_auth_rate_limits()
    signup = {
        "username": "ada",
        "password": "correct-horse",
        "email": "ada@example.com",
    }
    assert client.post("/auth/signup", json=signup).status_code == 201
    second = client.post(
        "/auth/signup",
        json={**signup, "username": "ada2", "email": "ada2@example.com"},
    )
    assert second.status_code == 429

    reset_auth_rate_limits()
    forgot = {"email": "ada@example.com"}
    assert client.post("/auth/forgot", json=forgot).status_code == 200
    assert client.post("/auth/forgot", json=forgot).status_code == 429

    reset_auth_rate_limits()
    reset = {"token": "not-a-real-token", "password": "correct-horse"}
    assert client.post("/auth/reset", json=reset).status_code == 400
    assert client.post("/auth/reset", json=reset).status_code == 429


def test_signup_verify_and_signin(
    client: TestClient, capsys: pytest.CaptureFixture[str]
):
    signup = client.post(
        "/auth/signup",
        json={
            "username": "Ada",
            "password": "correct-horse",
            "email": "Ada@Example.com",
        },
    )
    assert signup.status_code == 201
    created = signup.json()
    assert created["username"] == "Ada"
    assert created["email"] == "ada@example.com"
    assert created["email_verified"] is False
    assert created["delivery"] == "logged"
    token = _verification_token(capsys)

    early = client.post(
        "/auth/signin",
        json={"username": "ada", "password": "correct-horse"},
    )
    assert early.status_code == 403

    bad = client.post("/auth/verify", json={"token": "not-a-real-token"})
    assert bad.status_code == 400

    verified = client.post("/auth/verify", json={"token": token})
    assert verified.status_code == 200
    assert verified.json()["email_verified"] is True
    again = client.post("/auth/verify", json={"token": token})
    assert again.status_code == 200

    wrong = client.post(
        "/auth/signin",
        json={"username": "ada", "password": "wrong-password-1"},
    )
    assert wrong.status_code == 401

    email_login = client.post(
        "/auth/signin",
        json={"username": "ada@example.com", "password": "correct-horse"},
    )
    assert email_login.status_code == 401

    signed = client.post(
        "/auth/signin",
        json={"username": "Ada", "password": "correct-horse"},
    )
    assert signed.status_code == 200
    payload = signed.json()
    assert payload["user"]["username"] == "Ada"
    assert payload["user"]["email_verified"] is True
    assert "password" not in payload["user"]
    session = payload["token"]

    anonymous = client.get("/courses")
    assert anonymous.status_code == 401
    courses = client.get("/courses", headers={"Authorization": f"Bearer {session}"})
    assert courses.status_code == 200
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {session}"})
    assert me.status_code == 200
    assert me.json()["email"] == "ada@example.com"

    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT password FROM User WHERE email = ?",
            ("ada@example.com",),
        ).fetchone()
    assert row is not None
    assert row["password"] != "correct-horse"
    assert row["password"].startswith("scrypt$")


def test_signup_rejects_duplicate_username_and_email(client: TestClient):
    first = client.post(
        "/auth/signup",
        json={
            "username": "grace",
            "password": "correct-horse",
            "email": "grace@example.com",
        },
    )
    assert first.status_code == 201

    duplicate_username = client.post(
        "/auth/signup",
        json={
            "username": "Grace",
            "password": "correct-horse",
            "email": "other@example.com",
        },
    )
    assert duplicate_username.status_code == 409

    duplicate_email = client.post(
        "/auth/signup",
        json={
            "username": "grace2",
            "password": "correct-horse",
            "email": "GRACE@example.com",
        },
    )
    assert duplicate_email.status_code == 409


def test_resend_and_resignup_after_expired_link(
    client: TestClient, capsys: pytest.CaptureFixture[str]
):
    body = {
        "username": "ada",
        "password": "correct-horse",
        "email": "ada@example.com",
    }
    created = client.post("/auth/signup", json=body)
    assert created.status_code == 201
    capsys.readouterr()

    resent = client.post(
        "/auth/resend",
        json={"username": "ada", "password": "correct-horse"},
    )
    assert resent.status_code == 200
    assert resent.json()["delivery"] == "logged"
    assert "token=" in capsys.readouterr().out
    blocked = client.post(
        "/auth/signup",
        json={**body, "password": "another-password"},
    )
    assert blocked.status_code == 409

    with db.get_conn() as conn:
        conn.execute(
            "UPDATE EmailVerification SET expires_at = ?",
            ("2000-01-01T00:00:00+00:00",),
        )
    replaced = client.post(
        "/auth/signup",
        json={**body, "password": "another-password"},
    )
    assert replaced.status_code == 201
    assert (
        client.post(
            "/auth/signin",
            json={"username": "ada", "password": "correct-horse"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/auth/signin",
            json={"username": "ada", "password": "another-password"},
        ).status_code
        == 403
    )


def test_signup_keeps_unverified_user_that_never_had_a_token(client: TestClient):
    user_id = uuid4()
    course_id = uuid4()
    with db.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO User (id, email, password, username, email_verified)
            VALUES (?, ?, ?, ?, 0)
            """,
            (str(user_id), "legacy@example.com", "password", "legacy"),
        )
        conn.execute(
            """
            INSERT INTO Course (id, user_id, name, description)
            VALUES (?, ?, ?, ?)
            """,
            (str(course_id), str(user_id), "Kept", "Still here"),
        )

    response = client.post(
        "/auth/signup",
        json={
            "username": "legacy",
            "password": "another-password",
            "email": "legacy@example.com",
        },
    )
    assert response.status_code == 409

    with db.get_conn() as conn:
        user = conn.execute(
            "SELECT id, password FROM User WHERE username = ?",
            ("legacy",),
        ).fetchone()
        course = conn.execute(
            "SELECT user_id FROM Course WHERE id = ?",
            (str(course_id),),
        ).fetchone()
    assert user is not None
    assert user["id"] == str(user_id)
    assert user["password"] == "password"
    assert course is not None
    assert course["user_id"] == str(user_id)


def test_seed_user_requires_dev_flag(tmp_path, monkeypatch):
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
    monkeypatch.delenv("RYLAND_DEV_SEED", raising=False)
    db.ensure_seed_user()
    with connect() as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM User").fetchone()
    assert count is not None
    assert count["n"] == 0

    monkeypatch.setenv("RYLAND_DEV_SEED", "1")
    db.ensure_seed_user()
    with connect() as conn:
        row = conn.execute(
            "SELECT username, email_verified, password FROM User"
        ).fetchone()
    assert row is not None
    assert row["username"] == "test"
    assert row["email_verified"] == 1
    assert str(row["password"]).startswith("scrypt$")


def _verified_session(
    client: TestClient, capsys: pytest.CaptureFixture[str], username: str
) -> str:
    created = client.post(
        "/auth/signup",
        json={
            "username": username,
            "password": "correct-horse",
            "email": f"{username}@example.com",
        },
    )
    assert created.status_code == 201
    token = _verification_token(capsys)
    verified = client.post("/auth/verify", json={"token": token})
    assert verified.status_code == 200
    signed = client.post(
        "/auth/signin",
        json={"username": username, "password": "correct-horse"},
    )
    assert signed.status_code == 200
    assert signed.json()["restored"] is False
    return signed.json()["token"]


def test_delete_account_soft_deletes_and_sign_in_restores(
    client: TestClient, capsys: pytest.CaptureFixture[str]
):
    session = _verified_session(client, capsys, "ada")
    headers = {"Authorization": f"Bearer {session}"}
    created = client.post(
        "/courses",
        headers=headers,
        json={"name": "Kept", "description": "Still here"},
    )
    assert created.status_code == 201
    course_id = created.json()["id"]

    wrong = client.request(
        "DELETE",
        "/auth/account",
        headers=headers,
        json={"password": "wrong-password-1"},
    )
    assert wrong.status_code == 401
    assert client.get("/auth/me", headers=headers).status_code == 200

    deleted = client.request(
        "DELETE",
        "/auth/account",
        headers=headers,
        json={"password": "correct-horse"},
    )
    assert deleted.status_code == 204
    assert client.get("/auth/me", headers=headers).status_code == 401
    assert client.get("/courses", headers=headers).status_code == 401

    reserved = client.post(
        "/auth/signup",
        json={
            "username": "ada",
            "password": "another-password",
            "email": "other@example.com",
        },
    )
    assert reserved.status_code == 409
    reserved_email = client.post(
        "/auth/signup",
        json={
            "username": "ada2",
            "password": "another-password",
            "email": "ada@example.com",
        },
    )
    assert reserved_email.status_code == 409

    with db.get_conn() as conn:
        user = conn.execute(
            "SELECT id, deleted_at FROM User WHERE username = ?",
            ("ada",),
        ).fetchone()
        course = conn.execute(
            "SELECT id FROM Course WHERE id = ?",
            (course_id,),
        ).fetchone()
        sessions = conn.execute(
            "SELECT COUNT(*) AS n FROM Session WHERE user_id = ?",
            (user["id"],),
        ).fetchone()
    assert user is not None
    assert user["deleted_at"]
    assert course is not None
    assert sessions is not None
    assert sessions["n"] == 0

    restored = client.post(
        "/auth/signin",
        json={"username": "ada", "password": "correct-horse"},
    )
    assert restored.status_code == 200
    body = restored.json()
    assert body["restored"] is True
    assert body["user"]["username"] == "ada"
    new_headers = {"Authorization": f"Bearer {body['token']}"}
    courses = client.get("/courses", headers=new_headers)
    assert courses.status_code == 200
    assert courses.json()[0]["id"] == course_id

    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT deleted_at FROM User WHERE username = ?",
            ("ada",),
        ).fetchone()
    assert row is not None
    assert row["deleted_at"] is None


def test_startup_purges_accounts_deleted_more_than_30_days(client: TestClient):
    now = datetime.now(UTC)
    expired_id = str(uuid4())
    recent_id = str(uuid4())
    expired_course = str(uuid4())
    recent_course = str(uuid4())
    week_id = str(uuid4())
    assignment_id = str(uuid4())
    quiz_id = str(uuid4())
    with db.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO User
                (id, email, password, username, email_verified, deleted_at)
            VALUES (?, ?, ?, ?, 1, ?)
            """,
            (
                expired_id,
                "expired@example.com",
                "password",
                "expired",
                (now - timedelta(days=31)).isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO User
                (id, email, password, username, email_verified, deleted_at)
            VALUES (?, ?, ?, ?, 1, ?)
            """,
            (
                recent_id,
                "recent@example.com",
                "password",
                "recent",
                (now - timedelta(days=1)).isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO Course (id, user_id, name, description)
            VALUES (?, ?, ?, ?)
            """,
            (expired_course, expired_id, "Old", "Gone"),
        )
        conn.execute(
            """
            INSERT INTO Course (id, user_id, name, description)
            VALUES (?, ?, ?, ?)
            """,
            (recent_course, recent_id, "New", "Kept"),
        )
        conn.execute(
            """
            INSERT INTO Week (id, course_id, week_number, description)
            VALUES (?, ?, ?, ?)
            """,
            (week_id, expired_course, 1, "Week"),
        )
        conn.execute(
            """
            INSERT INTO Assignment
                (id, week_id, type, name, description, rubric, due_date)
            VALUES (?, ?, 'quiz', 'Quiz', 'Questions', '{}', ?)
            """,
            (assignment_id, week_id, now.isoformat()),
        )
        conn.execute(
            """
            INSERT INTO Quiz (id, assignment_id, time_limit, questions)
            VALUES (?, ?, 60, '[]')
            """,
            (quiz_id, assignment_id),
        )
        conn.execute(
            """
            INSERT INTO Submission (
                id, assignment_id, submission_time, content, grade
            )
            VALUES (?, ?, ?, ?, NULL)
            """,
            (str(uuid4()), assignment_id, now.isoformat(), '{"text": "answer"}'),
        )
        conn.execute(
            """
            INSERT INTO Session (token_hash, user_id, expires_at)
            VALUES (?, ?, ?)
            """,
            ("expired-session", expired_id, (now + timedelta(days=1)).isoformat()),
        )
        conn.execute(
            """
            INSERT INTO EmailVerification (token_hash, user_id, expires_at)
            VALUES (?, ?, ?)
            """,
            ("expired-token", expired_id, (now + timedelta(days=1)).isoformat()),
        )

    init_db()

    with db.get_conn() as conn:
        expired = conn.execute(
            "SELECT id FROM User WHERE id = ?",
            (expired_id,),
        ).fetchone()
        recent = conn.execute(
            "SELECT deleted_at FROM User WHERE id = ?",
            (recent_id,),
        ).fetchone()
        kept = conn.execute(
            "SELECT id FROM Course WHERE id = ?",
            (recent_course,),
        ).fetchone()
        assert expired is None
        assert recent is not None
        assert recent["deleted_at"]
        assert kept is not None
        gone = conn.execute(
            "SELECT COUNT(*) AS n FROM Course WHERE user_id = ?",
            (expired_id,),
        ).fetchone()
        assert gone is not None
        assert gone["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM Week").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM Assignment").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM Quiz").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM Submission").fetchone()["n"] == 0
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM Session WHERE user_id = ?",
                (expired_id,),
            ).fetchone()["n"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM EmailVerification WHERE user_id = ?",
                (expired_id,),
            ).fetchone()["n"]
            == 0
        )

    assert client.get("/auth/me").status_code == 401


def _reset_token(output: str) -> str:
    match = re.search(r"/reset-password\?token=([^&\s]+)", output)
    assert match, output
    return match.group(1)


def test_forgot_then_reset_replaces_password(
    client: TestClient, capsys: pytest.CaptureFixture[str]
):
    session = _verified_session(client, capsys, "ada")
    missing = client.post("/auth/forgot", json={"email": "nobody@example.com"})
    forgot = client.post("/auth/forgot", json={"email": "Ada@Example.com"})
    assert missing.status_code == 200
    assert forgot.status_code == 200
    body = {"detail": "If an account exists, we sent an email"}
    assert missing.json() == forgot.json() == body
    output = capsys.readouterr().out
    assert output.count("reset-password?token=") == 1
    assert "(username ada)" in output
    first_token = _reset_token(output)

    again = client.post("/auth/forgot", json={"email": "ada@example.com"})
    assert again.status_code == 200
    assert again.json() == body
    assert "reset-password?token=" not in capsys.readouterr().out

    reset = client.post(
        "/auth/reset",
        json={"token": first_token, "password": "new-password"},
    )
    assert reset.status_code == 200
    assert reset.json()["ok"] is True
    assert (
        client.get(
            "/auth/me", headers={"Authorization": f"Bearer {session}"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/auth/signin",
            json={"username": "ada", "password": "correct-horse"},
        ).status_code
        == 401
    )
    signed = client.post(
        "/auth/signin",
        json={"username": "ada", "password": "new-password"},
    )
    assert signed.status_code == 200
    reused = client.post(
        "/auth/reset",
        json={"token": first_token, "password": "another-password"},
    )
    assert reused.status_code == 400
    assert (
        client.post(
            "/auth/signin",
            json={"username": "ada", "password": "new-password"},
        ).status_code
        == 200
    )

    with db.get_conn() as conn:
        user = conn.execute(
            "SELECT password FROM User WHERE username = ?",
            ("ada",),
        ).fetchone()
        stored = conn.execute(
            "SELECT token_hash, used_at FROM PasswordReset"
        ).fetchone()
    assert user is not None
    assert user["password"].startswith("scrypt$")
    assert user["password"] != "new-password"
    assert stored is not None
    assert stored["used_at"]
    assert stored["token_hash"] != first_token


def test_reset_rejects_expired_token(
    client: TestClient, capsys: pytest.CaptureFixture[str]
):
    _verified_session(client, capsys, "ada")
    forgot = client.post("/auth/forgot", json={"email": "ada@example.com"})
    assert forgot.status_code == 200
    token = _reset_token(capsys.readouterr().out)
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE PasswordReset SET expires_at = ?",
            ("2000-01-01T00:00:00+00:00",),
        )
    expired = client.post(
        "/auth/reset",
        json={"token": token, "password": "new-password"},
    )
    assert expired.status_code == 400
    assert (
        client.post(
            "/auth/signin",
            json={"username": "ada", "password": "correct-horse"},
        ).status_code
        == 200
    )

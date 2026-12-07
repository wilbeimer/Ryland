"""Agent suggestions stay pending, and unsafe URLs are not fetched."""

import socket
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from agent.tools import attach_resources, find_resources, suggest_resource
from backend import db
from backend.link_check import LinkStatus, check_suggested_link
from backend.models import Assignment, AssignmentType, Course, Week

SEEDED_USER = UUID("00000000-0000-0000-0000-000000000001")
VIDEO_ID = "abcdefghijk"


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("RYLAND_DB_PATH", str(tmp_path / "catalog.db"))
    monkeypatch.setenv("RYLAND_DEV_SEED", "1")
    monkeypatch.delenv("RYLAND_ADMIN_USERNAMES", raising=False)
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    monkeypatch.setattr("backend.resources.SEED_PATH", empty)

    def ok_link(url):
        return LinkStatus(outcome="ok", url=url)

    monkeypatch.setattr("backend.resources.check_suggested_link", ok_link)
    db.ensure_seed_user()
    return db


def _assignment() -> str:
    course_id = uuid4()
    week_id = uuid4()
    assignment_id = uuid4()
    db.add_course_to_db(
        Course(
            id=course_id,
            user_id=SEEDED_USER,
            name="Linear algebra",
            description="Vectors",
        )
    )
    db.add_week_to_db(
        Week(
            id=week_id,
            course_id=course_id,
            week_number=1,
            description="Vectors",
        )
    )
    db.add_assignment_to_db(
        Assignment(
            id=assignment_id,
            week_id=week_id,
            type=AssignmentType.TEXT,
            name="Practice",
            description="Read the notes",
            rubric={"criteria": []},
            due_date=datetime(2026, 12, 1, 17, tzinfo=UTC),
        )
    )
    return str(assignment_id)


def test_suggest_resource_inserts_pending_and_rejects_bad_ids(catalog):
    rejected, is_error = suggest_resource(
        {
            "video_id": "https://www.youtube.com/watch?v=abcdefghijk",
            "title": "Not an id",
            "topics": ["math"],
        }
    )
    assert is_error is True
    assert "11-character" in rejected["content"]

    _short, short_error = suggest_resource(
        {"video_id": "short", "title": "Too short", "topics": ["math"]}
    )
    assert short_error is True

    site, site_error = suggest_resource(
        {
            "url": "https://docs.example.com/guide",
            "type": "docs",
            "title": "Example guide",
            "topics": ["docs"],
        }
    )
    assert site_error is False
    site_id = site["resource_id"]

    _video, video_error = suggest_resource(
        {
            "video_id": VIDEO_ID,
            "title": "Lecture",
            "topics": ["math"],
        }
    )
    assert video_error is False

    duplicate, duplicate_error = suggest_resource(
        {
            "url": "https://docs.example.com/guide",
            "type": "docs",
            "title": "Example guide again",
            "topics": ["docs"],
        }
    )
    assert duplicate_error is True
    assert "already" in duplicate["content"]

    with catalog.get_conn() as conn:
        rows = {
            row["title"]: row
            for row in conn.execute(
                "SELECT title, url, type, source, status, ok FROM Resource"
            ).fetchall()
        }
    assert rows["Example guide"]["source"] == "agent"
    assert rows["Example guide"]["status"] == "pending"
    assert rows["Example guide"]["ok"] == 1
    assert rows["Lecture"]["source"] == "youtube_api"
    assert rows["Lecture"]["status"] == "pending"
    assert rows["Lecture"]["url"] == f"https://www.youtube.com/watch?v={VIDEO_ID}"

    found, find_error = find_resources({"query": "guide"})
    assert find_error is False
    assert found["resources"] == []

    assignment_id = _assignment()
    attached, attach_error = attach_resources(
        {"assignment_id": assignment_id, "resource_ids": [site_id]},
        SEEDED_USER,
    )
    assert attach_error is True
    assert site_id in attached["content"]


def test_admin_approve_makes_pending_resource_usable(catalog, monkeypatch):
    assignment_id = _assignment()
    missing, missing_error = suggest_resource(
        {
            "url": "https://example.com/not-mine",
            "type": "article",
            "title": "Not mine",
            "topics": ["algebra"],
            "assignment_id": str(uuid4()),
        },
        SEEDED_USER,
    )
    assert missing_error is True
    assert missing["content"] == "Assignment not found"

    suggested, suggest_error = suggest_resource(
        {
            "url": "https://example.com/pending-notes",
            "type": "article",
            "title": "Pending notes",
            "topics": ["algebra"],
            "assignment_id": assignment_id,
        },
        SEEDED_USER,
    )
    assert suggest_error is False
    resource_id = suggested["resource_id"]
    rejected_row, reject_error = suggest_resource(
        {
            "url": "https://example.com/rejected-notes",
            "type": "article",
            "title": "Rejected notes",
            "topics": ["algebra"],
            "assignment_id": assignment_id,
        },
        SEEDED_USER,
    )
    assert reject_error is False
    rejected_id = rejected_row["resource_id"]

    with TestClient(catalog_app()) as client:
        denied = client.get("/admin/resources?status=pending")
        assert denied.status_code == 403
        denied_approve = client.post(f"/admin/resources/{resource_id}/approve")
        assert denied_approve.status_code == 403

        monkeypatch.setenv("RYLAND_ADMIN_USERNAMES", "test")
        listed = client.get("/admin/resources?status=pending")
        assert listed.status_code == 200
        by_id = {item["id"]: item for item in listed.json()}
        assert by_id[resource_id]["assignment_id"] == assignment_id
        assert by_id[resource_id]["assignment_name"] == "Practice"
        assert by_id[resource_id]["course_name"] == "Linear algebra"
        approved = client.post(f"/admin/resources/{resource_id}/approve")
        assert approved.status_code == 200
        rejected = client.post(f"/admin/resources/{rejected_id}/reject")
        assert rejected.status_code == 200

    found, find_error = find_resources({"query": "pending"})
    assert find_error is False
    assert [item["id"] for item in found["resources"]] == [resource_id]
    with catalog.get_conn() as conn:
        links = conn.execute(
            "SELECT assignment_id, resource_id FROM AssignmentResource"
        ).fetchall()
    assert [(row["assignment_id"], row["resource_id"]) for row in links] == [
        (assignment_id, resource_id)
    ]


def catalog_app():
    from backend.endpoints import app

    return app


class _Stream:
    def __init__(
        self,
        status_code: int,
        headers: dict | None = None,
        title: str = "Notes",
    ):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = f"<html><title>{title}</title></html>".encode()

    def iter_bytes(self):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_suggested_link_rejects_private_ip_and_redirect(monkeypatch):
    def fake_getaddrinfo(host, *_args, **_kwargs):
        try:
            import ipaddress

            ipaddress.ip_address(host)
            ip = host
        except ValueError:
            ip = (
                "93.184.216.34"
                if host in {"public.example", "docs.example"}
                else "10.1.2.3"
            )
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    pages = {
        "https://public.example/start": _Stream(
            302, {"location": "http://10.0.0.5/hidden"}
        ),
        "https://docs.example/topics/auth/": _Stream(200, title="Authentication - MDN"),
        "https://docs.example/django": _Stream(
            200, title="Handling not found errors in Django"
        ),
        "https://docs.example/status-codes": _Stream(
            200, title="HTTP 404 vs 410 explained"
        ),
        "https://docs.example/missing": _Stream(200, title="404 Not Found"),
        "https://docs.example/gone": _Stream(200, title="Page not found"),
        "https://docs.example/docs": _Stream(
            302, {"location": "https://docs.example/login?next=/docs"}
        ),
        "https://docs.example/login?next=/docs": _Stream(200, title="Sign in"),
        "https://docs.example/app": _Stream(
            302, {"location": "https://docs.example/accounts/login"}
        ),
        "https://docs.example/accounts/login": _Stream(200, title="Sign in"),
        "https://docs.example/en/stable/topics/auth/": _Stream(
            302, {"location": "https://docs.example/en/5.1/topics/auth/"}
        ),
        "https://docs.example/en/5.1/topics/auth/": _Stream(
            200, title="Using the Django authentication system"
        ),
    }
    fetched: list[str] = []

    def fake_stream(method, url, **kwargs):
        assert method == "GET"
        assert kwargs["follow_redirects"] is False
        fetched.append(url)
        return pages[url]

    monkeypatch.setattr("backend.link_check.socket.getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr("backend.link_check.httpx.stream", fake_stream)

    private = check_suggested_link("https://evil.example/secret")
    assert private.outcome == "dead"
    assert fetched == []

    redirected = check_suggested_link("https://public.example/start")
    assert redirected.outcome == "dead"
    assert fetched == ["https://public.example/start"]

    docs = check_suggested_link("https://docs.example/topics/auth/")
    assert docs.outcome == "ok"
    lesson = check_suggested_link("https://docs.example/django")
    assert lesson.outcome == "ok"
    status_codes = check_suggested_link("https://docs.example/status-codes")
    assert status_codes.outcome == "ok"
    soft = check_suggested_link("https://docs.example/missing")
    assert soft.outcome == "dead"
    missing_page = check_suggested_link("https://docs.example/gone")
    assert missing_page.outcome == "dead"

    login = check_suggested_link("https://docs.example/docs")
    assert login.outcome == "dead"
    accounts = check_suggested_link("https://docs.example/app")
    assert accounts.outcome == "dead"
    canonical = check_suggested_link("https://docs.example/en/stable/topics/auth/")
    assert canonical.outcome == "ok"

import json
from datetime import datetime

import httpx

from backend import db
from backend.link_check import CHECK_TIMEOUT_SECONDS, USER_AGENT, check_link
from backend.resources import (
    add_resource,
    check_unchecked_resources,
    load_seed_resources,
    usable_resources,
)

OEMBED = "https://www.youtube.com/oembed"


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def test_link_check_marks_ok_responses_and_rejects_404(monkeypatch):
    def fake_get(url, **kwargs):
        assert kwargs["follow_redirects"] is True
        assert kwargs["timeout"] == CHECK_TIMEOUT_SECONDS
        assert kwargs["headers"]["User-Agent"] == USER_AGENT
        if url == OEMBED:
            target = kwargs["params"]["url"]
            assert kwargs["params"]["format"] == "json"
            if target.endswith("v=00000000000"):
                return _Response(404)
            if target.endswith("v=aaaaaaaaaaa"):
                return _Response(401)
            if target.endswith("v=bbbbbbbbbbb"):
                return _Response(503)
            assert target == "https://www.youtube.com/watch?v=fNk_zzaMoSs"
            return _Response(200, {"title": "Vectors, what even are they?"})
        if url.endswith("/missing"):
            return _Response(404)
        if url.endswith("/gone"):
            return _Response(410)
        if url.endswith("/denied"):
            return _Response(403)
        if url.endswith("/limit"):
            return _Response(429)
        if url.endswith("/down"):
            return _Response(503)
        if url.endswith("/drop"):
            raise httpx.ConnectError("connection refused")
        if url.endswith("/moved"):
            return _Response(302)
        return _Response(200)

    monkeypatch.setattr("backend.link_check.httpx.get", fake_get)

    youtube = check_link("https://youtu.be/fNk_zzaMoSs?si=ignored&t=12")
    assert youtube.outcome == "ok"
    assert youtube.ok is True
    assert youtube.url == "https://www.youtube.com/watch?v=fNk_zzaMoSs"
    assert youtube.title == "Vectors, what even are they?"

    listed = check_link("https://www.youtube.com/watch?v=fNk_zzaMoSs&list=PLexample")
    assert listed.outcome == "ok"
    assert listed.url == "https://www.youtube.com/watch?v=fNk_zzaMoSs"

    page = check_link("https://docs.python.org/3/")
    assert page.outcome == "ok"
    assert page.url == "https://docs.python.org/3/"
    assert page.title is None

    moved = check_link("https://example.com/moved")
    assert moved.outcome == "ok"

    missing = check_link("https://example.com/missing")
    assert missing.outcome == "dead"
    assert missing.ok is False

    gone_page = check_link("https://example.com/gone")
    assert gone_page.outcome == "dead"

    gone = check_link("https://www.youtube.com/watch?v=00000000000")
    assert gone.outcome == "dead"
    assert gone.title is None
    assert gone.url == "https://www.youtube.com/watch?v=00000000000"

    private = check_link("https://www.youtube.com/watch?v=aaaaaaaaaaa")
    assert private.outcome == "dead"

    assert check_link("https://example.com/denied").outcome == "unknown"
    assert check_link("https://example.com/limit").outcome == "unknown"
    assert check_link("https://example.com/down").outcome == "unknown"
    assert (
        check_link("https://www.youtube.com/watch?v=bbbbbbbbbbb").outcome == "unknown"
    )
    assert check_link("https://example.com/drop").outcome == "unknown"


def test_seed_load_inserts_checked_row_and_skips_duplicate(tmp_path, monkeypatch):
    database = tmp_path / "catalog.db"
    monkeypatch.setenv("RYLAND_DB_PATH", str(database))
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    seed_path = tmp_path / "seed.json"
    seed_path.write_text(
        json.dumps(
            [
                {
                    "title": "Python documentation",
                    "url": "https://docs.python.org/3/",
                    "type": "docs",
                    "topics": ["python", "programming"],
                }
            ]
        ),
        encoding="utf-8",
    )

    def fake_get(url, **kwargs):
        if url.endswith("/flaky"):
            raise httpx.ConnectError("connection refused")
        if url.endswith("/blocked"):
            return _Response(503)
        if url.endswith("/limited"):
            return _Response(429)
        if url == OEMBED:
            target = kwargs["params"]["url"]
            if "00000000000" in target:
                return _Response(404)
            return _Response(200, {"title": "Vectors, what even are they?"})
        if url.endswith(("/missing", "/removed")):
            return _Response(404)
        return _Response(200)

    monkeypatch.setattr("backend.link_check.httpx.get", fake_get)
    monkeypatch.setattr("backend.resources.SEED_PATH", empty)
    db.init_db()
    monkeypatch.setattr("backend.resources.SEED_PATH", seed_path)

    assert load_seed_resources(check=True) == 1
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM Resource").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["title"] == "Python documentation"
    assert row["url"] == "https://docs.python.org/3/"
    assert row["type"] == "docs"
    assert json.loads(row["topics"]) == ["python", "programming"]
    assert row["source"] == "seed"
    assert row["ok"] == 1
    assert row["status"] == "approved"
    assert datetime.fromisoformat(row["last_checked"])

    same_id = row["id"]
    assert load_seed_resources(check=True) == 0
    with db.get_conn() as conn:
        again = conn.execute("SELECT id FROM Resource").fetchall()
    assert [item["id"] for item in again] == [same_id]

    usable = usable_resources()
    assert [item.url for item in usable] == ["https://docs.python.org/3/"]
    assert usable[0].status.value == "approved"
    assert usable[0].ok is True

    pending_id = add_resource(
        "https://example.com/from-api",
        "API lecture",
        "article",
        ["algorithms"],
        "youtube_api",
    )
    agent_id = add_resource(
        "https://example.com/from-agent",
        "Agent lecture",
        "article",
        ["algorithms"],
        "agent",
    )
    manual_id = add_resource(
        "https://example.com/manual",
        "Manual notes",
        "article",
        ["algorithms"],
        "manual",
    )
    rejected_id = add_resource(
        "https://example.com/rejected",
        "Rejected notes",
        "article",
        ["algorithms"],
        "manual",
        "rejected",
    )
    youtube_id = add_resource(
        "https://youtu.be/fNk_zzaMoSs",
        "",
        "youtube",
        ["math"],
        "manual",
    )
    assert (
        add_resource(
            "https://example.com/missing",
            "Missing page",
            "article",
            ["algorithms"],
            "manual",
        )
        is None
    )
    assert (
        add_resource(
            "https://docs.python.org/3/",
            "Python documentation",
            "docs",
            ["python"],
            "manual",
        )
        is None
    )
    assert (
        add_resource(
            "https://www.youtube.com/watch?v=fNk_zzaMoSs",
            "Vectors",
            "youtube",
            ["math"],
            "manual",
        )
        is None
    )

    with db.get_conn() as conn:
        stored = {
            item["id"]: item
            for item in conn.execute("SELECT * FROM Resource").fetchall()
        }
    assert stored[pending_id]["status"] == "pending"
    assert stored[pending_id]["source"] == "youtube_api"
    assert stored[pending_id]["ok"] == 1
    assert stored[agent_id]["status"] == "pending"
    assert stored[agent_id]["source"] == "agent"
    assert stored[manual_id]["status"] == "approved"
    assert stored[rejected_id]["status"] == "rejected"
    assert stored[youtube_id]["status"] == "approved"
    assert stored[youtube_id]["title"] == "Vectors, what even are they?"
    assert stored[youtube_id]["url"] == "https://www.youtube.com/watch?v=fNk_zzaMoSs"

    usable_urls = {item.url for item in usable_resources()}
    assert usable_urls == {
        "https://docs.python.org/3/",
        "https://example.com/manual",
        "https://www.youtube.com/watch?v=fNk_zzaMoSs",
    }
    assert (
        add_resource(
            "https://example.com/limited",
            "Rate limited",
            "article",
            ["programming"],
            "manual",
        )
        is None
    )

    retry_seed = tmp_path / "retry.json"
    retry_seed.write_text(
        json.dumps(
            [
                {
                    "title": "Stable notes",
                    "url": "https://example.com/stable",
                    "type": "article",
                    "topics": ["programming"],
                },
                {
                    "title": "Flaky notes",
                    "url": "https://example.com/flaky",
                    "type": "article",
                    "topics": ["programming"],
                },
                {
                    "title": "Blocked notes",
                    "url": "https://example.com/blocked",
                    "type": "article",
                    "topics": ["programming"],
                },
                {
                    "title": "Missing notes",
                    "url": "https://example.com/removed",
                    "type": "article",
                    "topics": ["programming"],
                },
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("backend.resources.SEED_PATH", retry_seed)
    assert load_seed_resources(check=False) == 4
    assert check_unchecked_resources() == 2

    with db.get_conn() as conn:
        retried = {item["url"]: item for item in conn.execute("""
                SELECT url, ok, last_checked
                FROM Resource
                WHERE url IN (
                    'https://example.com/stable',
                    'https://example.com/flaky',
                    'https://example.com/blocked',
                    'https://example.com/removed',
                    'https://example.com/limited'
                )
                """).fetchall()}
    assert retried["https://example.com/stable"]["ok"] == 1
    assert datetime.fromisoformat(retried["https://example.com/stable"]["last_checked"])
    assert retried["https://example.com/flaky"]["ok"] == 0
    assert retried["https://example.com/flaky"]["last_checked"] is None
    assert retried["https://example.com/blocked"]["ok"] == 0
    assert retried["https://example.com/blocked"]["last_checked"] is None
    assert retried["https://example.com/removed"]["ok"] == 0
    assert datetime.fromisoformat(
        retried["https://example.com/removed"]["last_checked"]
    )
    assert "https://example.com/limited" not in retried
    assert check_unchecked_resources() == 0

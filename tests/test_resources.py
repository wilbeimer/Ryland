import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from agent.tools import (
    attach_resources,
    create_assignment,
    create_course,
    create_quiz,
    create_week,
    find_resources,
)
from backend import db
from backend.link_check import CHECK_TIMEOUT_SECONDS, USER_AGENT, check_link
from backend.models import Assignment, AssignmentType, Course, Week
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
        if url.endswith("/timeout"):
            return _Response(408)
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

    private_or_unembeddable = check_link("https://www.youtube.com/watch?v=aaaaaaaaaaa")
    assert private_or_unembeddable.outcome == "unknown"
    assert private_or_unembeddable.title is None

    assert check_link("https://example.com/denied").outcome == "unknown"
    assert check_link("https://example.com/timeout").outcome == "unknown"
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


def _insert_resource(resource_id, *, title, url, status, ok, topics):
    with db.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO Resource (
                id, title, url, type, topics, source, last_checked, ok, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resource_id,
                title,
                url,
                "article",
                json.dumps(topics),
                "manual",
                datetime.now(UTC).isoformat(),
                ok,
                status,
            ),
        )


def test_attach_resources_rejects_unusable_id(tmp_path, monkeypatch):
    monkeypatch.setenv("RYLAND_DB_PATH", str(tmp_path / "catalog.db"))
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    monkeypatch.setattr("backend.resources.SEED_PATH", empty)
    db.init_db()

    owner_id = uuid4()
    other_id = uuid4()
    owned_assignment = uuid4()
    other_assignment = uuid4()
    usable_id = str(uuid4())
    pending_id = str(uuid4())

    def _course(user_id, assignment_id):
        course_id = uuid4()
        week_id = uuid4()
        db.add_course_to_db(
            Course(
                id=course_id,
                user_id=user_id,
                name="Linear algebra",
                description="A first course",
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
                name="Vector practice",
                description="Solve the set",
                rubric={"criteria": []},
                due_date=datetime(2026, 12, 1, 17, tzinfo=UTC),
            )
        )

    _course(owner_id, owned_assignment)
    _course(other_id, other_assignment)
    _insert_resource(
        usable_id,
        title="Linear algebra notes",
        url="https://example.com/linalg",
        status="approved",
        ok=1,
        topics=["algebra", "vectors"],
    )
    _insert_resource(
        pending_id,
        title="Pending linear notes",
        url="https://example.com/pending",
        status="pending",
        ok=1,
        topics=["algebra"],
    )

    found, find_error = find_resources({"query": "linear", "type": "article"})
    assert find_error is False
    assert [item["id"] for item in found["resources"]] == [usable_id]
    assert set(found["resources"][0]) == {"id", "title", "type", "topics"}

    phrase, phrase_error = find_resources(
        {"query": "linear algebra vectors", "type": "article"}
    )
    assert phrase_error is False
    assert [item["id"] for item in phrase["resources"]] == [usable_id]

    shore_id = str(uuid4())
    _insert_resource(
        shore_id,
        title="At the shore",
        url="https://example.com/shore",
        status="approved",
        ok=1,
        topics=["tides"],
    )
    filtered, filter_error = find_resources({"query": "to vectors", "type": "article"})
    assert filter_error is False
    assert [item["id"] for item in filtered["resources"]] == [usable_id]
    tides, tides_error = find_resources({"query": "to tides", "type": "article"})
    assert tides_error is False
    assert [item["id"] for item in tides["resources"]] == [shore_id]
    fallback, fallback_error = find_resources({"query": "at the", "type": "article"})
    assert fallback_error is False
    assert [item["id"] for item in fallback["resources"]] == [shore_id]

    rejected, is_error = attach_resources(
        {
            "assignment_id": str(owned_assignment),
            "resource_ids": [pending_id],
        },
        owner_id,
    )
    assert is_error is True
    assert pending_id in rejected["content"]

    not_owned, is_error = attach_resources(
        {
            "assignment_id": str(other_assignment),
            "resource_ids": [usable_id],
        },
        owner_id,
    )
    assert is_error is True
    assert not_owned["content"] == "Assignment not found"

    with db.get_conn() as conn:
        assert conn.execute("SELECT * FROM AssignmentResource").fetchall() == []

    attached, is_error = attach_resources(
        {
            "assignment_id": str(owned_assignment),
            "resource_ids": [usable_id, usable_id],
        },
        owner_id,
    )
    assert is_error is False
    assert attached["resource_ids"] == [usable_id]
    attach_resources(
        {
            "assignment_id": str(owned_assignment),
            "resource_ids": [usable_id],
        },
        owner_id,
    )
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT assignment_id, resource_id FROM AssignmentResource"
        ).fetchall()
    assert [(row["assignment_id"], row["resource_id"]) for row in rows] == [
        (str(owned_assignment), usable_id)
    ]


def test_create_tools_reject_written_urls(tmp_path, monkeypatch):
    monkeypatch.setenv("RYLAND_DB_PATH", str(tmp_path / "catalog.db"))
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    monkeypatch.setattr("backend.resources.SEED_PATH", empty)
    db.init_db()
    user_id = uuid4()

    created, is_error = create_course(
        {
            "course_name": "Linear algebra",
            "course_description": "Vectors, matrices, and proofs",
        },
        user_id,
    )
    assert is_error is False
    assert created["course_id"]

    concept, is_error = create_week(
        {
            "course_id": created["course_id"],
            "week_number": 1,
            "week_description": (
                "Explain HTTP, https, and the http:// prefix versus a www. label. "
                "Compare Node.js/Express, Vue.js/React, and package.json/tsconfig. "
                "Use df.info(), logging.info, java.io, java.net, System.IO, "
                "ASP.NET, Socket.IO, and Socket.IO/Express."
            ),
        }
    )
    assert is_error is False
    assert concept["week_id"]

    rejected = [
        create_course(
            {
                "course_name": "See https://example.com",
                "course_description": "Vectors",
            },
            user_id,
        ),
        create_week(
            {
                "course_id": created["course_id"],
                "week_number": 1,
                "week_description": "Read http://example.com/guide",
            }
        ),
        create_assignment(
            {
                "week_id": str(uuid4()),
                "assignment_type": "text",
                "assignment_name": "Practice",
                "assignment_description": "Solve the set",
                "rubric": {
                    "criteria": [
                        {
                            "name": "work",
                            "description": "Cite WWW.EXAMPLE.COM",
                            "points": 1,
                        }
                    ]
                },
            }
        ),
        create_quiz(
            {
                "assignment_id": str(uuid4()),
                "time_limit_minutes": 10,
                "questions": [
                    {
                        "question_type": "short answer",
                        "prompt": "Define a vector. See HTTP://example.com",
                        "correct_answer": "magnitude and direction",
                    }
                ],
            }
        ),
        create_course(
            {
                "course_name": "Watch",
                "course_description": (
                    "Open youtube.com/watch?v=dQw4w9WgXcQ or example.org/path"
                ),
            },
            user_id,
        ),
    ]
    for result, is_error in rejected:
        assert is_error is True
        assert "attach_resources" in result["content"]

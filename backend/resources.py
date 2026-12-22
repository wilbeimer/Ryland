"""Curated learning resources stored in the shared SQLite database."""

import json
import logging
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from backend import db
from backend.link_check import (
    canonical_resource_url,
    check_link,
    check_suggested_link,
    is_youtube_video_id,
    youtube_video_id,
)
from backend.models import Resource

logger = logging.getLogger(__name__)

SEED_PATH = Path(__file__).parent / "resources_seed.json"

RESOURCE_TYPES = ("youtube", "article", "docs", "book")
RESOURCE_SOURCES = ("seed", "manual", "youtube_api", "agent")
RESOURCE_STATUSES = ("pending", "approved", "rejected")

# Approved rows that passed the checker. Pending and rejected stay out.
USABLE_RESOURCE_WHERE = "status = 'approved' AND ok = 1"
RESOURCE_STALE_AFTER = timedelta(days=7)

_CHECK_THREAD_LOCK = threading.Lock()
_check_started = False


def default_resource_status(source: str) -> str:
    """Seed and manual additions are approved. API and agent rows wait."""
    if source in {"seed", "manual"}:
        return "approved"
    if source in {"youtube_api", "agent"}:
        return "pending"
    raise ValueError(f"unknown resource source: {source}")


def _require_choice(value: str, allowed: tuple[str, ...], label: str) -> str:
    if value not in allowed:
        allowed_text = ", ".join(allowed)
        raise ValueError(f"{label} must be one of: {allowed_text}")
    return value


def _clean_topics(topics: list[str]) -> list[str]:
    cleaned: list[str] = []
    for topic in topics:
        text = str(topic).strip()
        if text:
            cleaned.append(text)
    return cleaned


def _read_seed() -> list[dict]:
    if not SEED_PATH.is_file():
        return []
    payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise TypeError("resources seed must be a JSON list")
    items: list[dict] = []
    for entry in payload:
        if not isinstance(entry, dict):
            raise TypeError("resources seed entries must be objects")
        title = entry.get("title")
        url = entry.get("url")
        resource_type = entry.get("type")
        topics = entry.get("topics", [])
        if not isinstance(title, str) or not title.strip():
            raise ValueError("resources seed title is required")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("resources seed url is required")
        _require_choice(str(resource_type), RESOURCE_TYPES, "type")
        if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
            raise ValueError("resources seed topics must be a list of strings")
        items.append(
            {
                "title": title.strip(),
                "url": canonical_resource_url(url),
                "type": resource_type,
                "topics": _clean_topics(topics),
            }
        )
    return items


def _url_exists(conn: sqlite3.Connection, url: str) -> bool:
    row = conn.execute("SELECT 1 FROM Resource WHERE url = ?", (url,)).fetchone()
    return row is not None


def _insert_resource(
    conn: sqlite3.Connection,
    *,
    title: str,
    url: str,
    type: str,
    topics: list[str],
    source: str,
    last_checked: str | None,
    ok: bool,
    status: str,
    suggested_assignment_id: str | None = None,
) -> str | None:
    resource_id = str(uuid4())
    try:
        conn.execute(
            """
            INSERT INTO Resource (
                id, title, url, type, topics, source, last_checked, ok, status,
                suggested_assignment_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resource_id,
                title,
                url,
                type,
                json.dumps(topics),
                source,
                last_checked,
                1 if ok else 0,
                status,
                suggested_assignment_id,
            ),
        )
    except sqlite3.IntegrityError:
        return None
    return resource_id


def _insert_seed_item(
    conn: sqlite3.Connection,
    item: dict,
    *,
    ok: bool,
    last_checked: str | None,
) -> str | None:
    if _url_exists(conn, item["url"]):
        return None
    return _insert_resource(
        conn,
        title=item["title"],
        url=item["url"],
        type=item["type"],
        topics=item["topics"],
        source="seed",
        last_checked=last_checked,
        ok=ok,
        status="approved",
    )


def load_seed_resources(*, check: bool = False) -> int:
    """Insert seed URLs that are not already stored.

    ``check=False`` writes ``ok=0`` and leaves ``last_checked`` null so startup
    does not touch the network. ``check=True`` stores the checker result.
    Duplicate URLs are skipped. Returns the number of rows inserted.
    """
    items = _read_seed()
    inserted = 0
    if not check:
        with db.get_conn() as conn:
            for item in items:
                if _insert_seed_item(conn, item, ok=False, last_checked=None):
                    inserted += 1
        return inserted

    missing: list[dict] = []
    with db.get_conn() as conn:
        for item in items:
            if not _url_exists(conn, item["url"]):
                missing.append(item)
    for item in missing:
        result = check_link(item["url"])
        # Unknown leaves last_checked unset so the next startup check retries.
        checked_at = (
            datetime.now(UTC).isoformat() if result.outcome != "unknown" else None
        )
        title = item["title"] or (result.title or "")
        with db.get_conn() as conn:
            resource_id = _insert_seed_item(
                conn,
                {**item, "title": title, "url": result.url},
                ok=result.outcome == "ok",
                last_checked=checked_at,
            )
            if resource_id is not None:
                inserted += 1
    return inserted


def check_unchecked_resources() -> int:
    """Fill ``ok`` and ``last_checked`` for rows that have not been checked.

    An unknown result (403, 408, 429, 5xx, timeout, connection error) does not
    change ``ok`` and leaves ``last_checked`` unset so the next pass retries.
    """
    with db.get_conn() as conn:
        rows = conn.execute("""
            SELECT id, title, url
            FROM Resource
            WHERE last_checked IS NULL
            """).fetchall()
        pending = [(row["id"], row["title"], row["url"]) for row in rows]
    updated = 0
    for resource_id, title, url in pending:
        result = check_link(url)
        if result.outcome == "unknown":
            logger.warning("Resource check inconclusive for %s", url)
            continue
        checked_title = title.strip() if isinstance(title, str) else ""
        if not checked_title and result.title:
            checked_title = result.title
        if not checked_title:
            checked_title = url
        with db.get_conn() as conn:
            cursor = conn.execute(
                """
                UPDATE Resource
                SET ok = ?, last_checked = ?, title = ?
                WHERE id = ? AND last_checked IS NULL
                """,
                (
                    1 if result.ok else 0,
                    datetime.now(UTC).isoformat(),
                    checked_title,
                    resource_id,
                ),
            )
            updated += cursor.rowcount
    return updated


def _check_unchecked_safely() -> None:
    try:
        check_unchecked_resources()
    except Exception:
        logger.exception("Unchecked resource links were not updated")


def schedule_resource_checks() -> None:
    """Start one daemon pass over unchecked rows. Pytest does not start it."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    global _check_started
    with _CHECK_THREAD_LOCK:
        if _check_started:
            return
        thread = threading.Thread(
            target=_check_unchecked_safely,
            name="ryland-resource-check",
            daemon=True,
        )
        thread.start()
        _check_started = True


class SuggestResourceError(Exception):
    """A suggestion the agent can correct and retry."""


def _user_owns_assignment(assignment_id: str, user_id: str) -> bool:
    with db.get_conn() as conn:
        row = conn.execute(
            """
            SELECT a.id
            FROM Assignment a
            JOIN Week w ON a.week_id = w.id
            JOIN Course c ON w.course_id = c.id
            WHERE a.id = ? AND c.user_id = ?
            """,
            (assignment_id, user_id),
        ).fetchone()
    return row is not None


def suggest_catalog_resource(
    *,
    title: str,
    topics: list[str],
    video_id: str | None = None,
    url: str | None = None,
    type: str | None = None,
    assignment_id: str | None = None,
    user_id: str | None = None,
) -> str:
    """Insert a pending catalog row after a successful link check.

    ``video_id`` is a bare YouTube id from search and is stored as
    ``youtube_api``. A ``url`` plus ``type`` is stored as ``agent``. YouTube
    URLs are canonicalized. The caller must not pass both.
    """
    cleaned_title = title.strip()
    if not cleaned_title:
        raise SuggestResourceError("title is required")
    if video_id and url:
        raise SuggestResourceError("Pass video_id or url, not both")
    if video_id:
        if not is_youtube_video_id(video_id):
            raise SuggestResourceError(
                "video_id must be an 11-character YouTube id, not a URL"
            )
        canonical = f"https://www.youtube.com/watch?v={video_id}"
        resource_type = "youtube"
        source = "youtube_api"
    elif url:
        if type is None:
            raise SuggestResourceError("type is required when suggesting a url")
        resource_type = _require_choice(type, RESOURCE_TYPES, "type")
        if resource_type == "youtube":
            if youtube_video_id(url) is None:
                raise SuggestResourceError(
                    "A youtube resource must be a YouTube watch or youtu.be URL"
                )
            canonical = canonical_resource_url(url)
        else:
            canonical = url.strip()
        source = "agent"
    else:
        raise SuggestResourceError("Pass video_id or url")

    suggested_for: str | None = None
    if assignment_id:
        try:
            suggested_for = str(UUID(str(assignment_id)))
        except ValueError as exc:
            raise SuggestResourceError(
                "assignment_id must be an assignment id"
            ) from exc
        if user_id is None or not _user_owns_assignment(suggested_for, str(user_id)):
            raise SuggestResourceError("Assignment not found")

    with db.get_conn() as conn:
        if _url_exists(conn, canonical):
            raise SuggestResourceError("That resource is already in the catalog")
    result = check_suggested_link(canonical)
    if not result.ok:
        raise SuggestResourceError(
            "Link check did not pass, so the resource was not added"
        )
    with db.get_conn() as conn:
        resource_id = _insert_resource(
            conn,
            title=cleaned_title,
            url=result.url,
            type=resource_type,
            topics=_clean_topics(topics),
            source=source,
            last_checked=datetime.now(UTC).isoformat(),
            ok=True,
            status="pending",
            suggested_assignment_id=suggested_for,
        )
    if resource_id is None:
        raise SuggestResourceError("That resource is already in the catalog")
    return resource_id


def list_pending_resources() -> list[dict]:
    """Pending catalog rows for the admin review page, including URLs."""
    with db.get_conn() as conn:
        rows = conn.execute("""
            SELECT
                r.id AS id,
                r.title AS title,
                r.type AS type,
                r.topics AS topics,
                r.url AS url,
                a.id AS assignment_id,
                a.name AS assignment_name,
                c.name AS course_name
            FROM Resource r
            LEFT JOIN Assignment a ON a.id = r.suggested_assignment_id
            LEFT JOIN Week w ON w.id = a.week_id
            LEFT JOIN Course c ON c.id = w.course_id
            WHERE r.status = 'pending'
            ORDER BY r.title COLLATE NOCASE
            """).fetchall()
    return [
        {
            "id": row["id"],
            "title": row["title"],
            "type": row["type"],
            "topics": json.loads(row["topics"]),
            "url": row["url"],
            "assignment_id": row["assignment_id"],
            "assignment_name": row["assignment_name"],
            "course_name": row["course_name"],
        }
        for row in rows
    ]


def set_pending_resource_status(resource_id: str, status: str) -> bool:
    """Approve or reject one pending row. Returns False when it is not pending.

    Approval also attaches the resource when the suggestion named an assignment
    that still exists. Rejection does not attach anything.
    """
    if status not in {"approved", "rejected"}:
        raise ValueError(f"status must be approved or rejected, not {status}")
    with db.get_conn() as conn:
        row = conn.execute(
            """
            SELECT suggested_assignment_id
            FROM Resource
            WHERE id = ? AND status = 'pending'
            """,
            (resource_id,),
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            """
            UPDATE Resource
            SET status = ?
            WHERE id = ? AND status = 'pending'
            """,
            (status, resource_id),
        )
        assignment_id = row["suggested_assignment_id"]
        if status != "approved" or not assignment_id:
            return True
        still_there = conn.execute(
            "SELECT 1 FROM Assignment WHERE id = ?",
            (assignment_id,),
        ).fetchone()
        if still_there is None:
            return True
        conn.execute(
            """
            INSERT OR IGNORE INTO AssignmentResource (assignment_id, resource_id)
            VALUES (?, ?)
            """,
            (assignment_id, resource_id),
        )
        return True


def add_resource(
    url: str,
    title: str | None,
    type: str,
    topics: list[str],
    source: str,
    status: str | None = None,
) -> str | None:
    """Check ``url`` and insert it when the link is ok.

    Skips a URL that is already stored. ``status`` defaults to approved for
    manual and seed rows, and pending for ``youtube_api`` and ``agent``.
    Returns the new id, or None when the link is not ok or the URL exists.
    """
    resource_type = _require_choice(type, RESOURCE_TYPES, "type")
    resource_source = _require_choice(source, RESOURCE_SOURCES, "source")
    resource_status = (
        default_resource_status(resource_source)
        if status is None
        else _require_choice(status, RESOURCE_STATUSES, "status")
    )
    canonical = canonical_resource_url(url)
    with db.get_conn() as conn:
        if _url_exists(conn, canonical):
            return None
    result = check_link(url)
    if not result.ok:
        return None
    final_title = (title or "").strip() or (result.title or "").strip()
    if not final_title:
        return None
    with db.get_conn() as conn:
        return _insert_resource(
            conn,
            title=final_title,
            url=result.url,
            type=resource_type,
            topics=_clean_topics(topics),
            source=resource_source,
            last_checked=datetime.now(UTC).isoformat(),
            ok=True,
            status=resource_status,
        )


def _resource_from_row(row: sqlite3.Row) -> Resource:
    data = dict(row)
    data["topics"] = json.loads(data["topics"])
    return Resource.model_validate(data)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _is_stale(last_checked: str | None, now: datetime) -> bool:
    if not last_checked:
        return True
    try:
        checked = _as_utc(datetime.fromisoformat(last_checked))
    except ValueError:
        return True
    return now - checked > RESOURCE_STALE_AFTER


def _store_recheck(resource_id: str, outcome: str, checked_at: str) -> None:
    """Persist a recheck. Unknown keeps a previously ok row usable."""
    with db.get_conn() as conn:
        if outcome == "dead":
            conn.execute(
                """
                UPDATE Resource
                SET ok = 0, last_checked = ?
                WHERE id = ?
                """,
                (checked_at, resource_id),
            )
            return
        if outcome == "unknown":
            conn.execute(
                """
                UPDATE Resource
                SET last_checked = ?
                WHERE id = ?
                """,
                (checked_at, resource_id),
            )
            return
        conn.execute(
            """
            UPDATE Resource
            SET ok = 1, last_checked = ?
            WHERE id = ?
            """,
            (checked_at, resource_id),
        )


def recheck_stale_assignment_resources(assignment_id) -> None:
    """Recheck usable links for one assignment that are older than 7 days.

    Meant to run after the response is sent. Dead is stored and drops out on
    the next load. Unknown keeps the row ok and only refreshes last_checked.
    """
    now = datetime.now(UTC)
    with db.get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT r.id, r.url, r.last_checked
            FROM AssignmentResource ar
            JOIN Resource r ON r.id = ar.resource_id
            WHERE ar.assignment_id = ?
              AND {USABLE_RESOURCE_WHERE}
            """,
            (str(assignment_id),),
        ).fetchall()
    checked_at = now.isoformat()
    for row in rows:
        if not _is_stale(row["last_checked"], now):
            continue
        result = check_link(row["url"])
        _store_recheck(row["id"], result.outcome, checked_at)


def recheck_stale_course_resources(course_id) -> None:
    """Recheck stale usable links attached to any assignment in the course."""
    with db.get_conn() as conn:
        rows = conn.execute(
            """
            SELECT a.id
            FROM Assignment a
            JOIN Week w ON a.week_id = w.id
            WHERE w.course_id = ?
            """,
            (str(course_id),),
        ).fetchall()
    for row in rows:
        recheck_stale_assignment_resources(row["id"])


def resources_for_assignment(assignment_id) -> list[dict]:
    """Usable catalog rows linked to an assignment, with URLs.

    Only approved rows whose stored link check is ok are included. This does
    not call the network.
    """
    with db.get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT r.id, r.title, r.url, r.type
            FROM AssignmentResource ar
            JOIN Resource r ON r.id = ar.resource_id
            WHERE ar.assignment_id = ?
              AND {USABLE_RESOURCE_WHERE}
            ORDER BY r.title COLLATE NOCASE
            """,
            (str(assignment_id),),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "title": row["title"],
            "type": row["type"],
            "url": row["url"],
        }
        for row in rows
    ]


def resources_for_course(course_id) -> list[dict]:
    """Usable resources for a course, grouped by week and assignment.

    Only approved rows whose stored link check is ok are included. Weeks and
    assignments with no usable resources are omitted. This does not call the
    network.
    """
    with db.get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT
                w.week_number AS week_number,
                a.id AS assignment_id,
                a.name AS assignment_name,
                r.id AS resource_id,
                r.title AS title,
                r.type AS type,
                r.url AS url
            FROM Week w
            JOIN Assignment a ON a.week_id = w.id
            JOIN AssignmentResource ar ON ar.assignment_id = a.id
            JOIN Resource r ON r.id = ar.resource_id
            WHERE w.course_id = ?
              AND {USABLE_RESOURCE_WHERE}
            ORDER BY w.week_number,
                     CASE a.type WHEN 'text' THEN 0 WHEN 'quiz' THEN 1 ELSE 2 END,
                     a.due_date,
                     r.title COLLATE NOCASE
            """,
            (str(course_id),),
        ).fetchall()
    weeks: list[dict] = []
    week_index: dict[int, dict] = {}
    assignment_index: dict[str, dict] = {}
    for row in rows:
        week_number = int(row["week_number"])
        week = week_index.get(week_number)
        if week is None:
            week = {"week_number": week_number, "assignments": []}
            week_index[week_number] = week
            weeks.append(week)
        assignment_id = row["assignment_id"]
        assignment = assignment_index.get(assignment_id)
        if assignment is None:
            assignment = {
                "id": assignment_id,
                "name": row["assignment_name"],
                "resources": [],
            }
            assignment_index[assignment_id] = assignment
            week["assignments"].append(assignment)
        assignment["resources"].append(
            {
                "id": row["resource_id"],
                "title": row["title"],
                "type": row["type"],
                "url": row["url"],
            }
        )
    return weeks


def usable_resources() -> list[Resource]:
    """Approved resources whose link check succeeded."""
    with db.get_conn() as conn:
        rows = conn.execute(f"""
            SELECT id, title, url, type, topics, source, last_checked, ok, status
            FROM Resource
            WHERE {USABLE_RESOURCE_WHERE}
            ORDER BY title COLLATE NOCASE
            """).fetchall()
    return [_resource_from_row(row) for row in rows]

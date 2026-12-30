import os
import re
from datetime import UTC, date, datetime, timedelta, tzinfo
from uuid import UUID, uuid4

import httpx
from pydantic import ValidationError

from backend.course_dates import DEFAULT_COURSE_COLOR, due_datetime_for_assignment
from backend.db import (
    InvalidAssignmentError,
    InvalidCourseError,
    InvalidWeekError,
    add_assignment_to_db,
    add_course_to_db,
    add_quiz_to_db,
    add_week_to_db,
    attach_assignment_resources,
    get_week_schedule_context,
)
from backend.exceptions import InvalidQuizError
from backend.models import Assignment, AssignmentType, Course, Quiz, Week
from backend.resources import (
    RESOURCE_TYPES,
    SuggestResourceError,
    suggest_catalog_resource,
    usable_resources,
)

_YOUTUBE_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
_YOUTUBE_SEARCH_TIMEOUT_SECONDS = 10.0

_WRITTEN_LINK_ERROR = (
    "Do not write URLs. Search with find_resources and use attach_resources "
    "to attach catalog resources by id."
)
# Scheme plus a dotted host, or www. plus a domain. A bare host counts only
# when a lowercase domain ending is followed by "/" or "?" and at least one
# more character (youtube.com/watch, example.org/path). Mixed-case names such
# as System.IO, ASP.NET, and Socket.IO/Express are not links, and neither is
# a bare example.com. "HTTP", "https", and "the http:// prefix" are allowed.
_BARE_TLDS = (
    "online|info|tech|site|wiki|app|dev|edu|gov|int|mil|com|org|net|"
    "xyz|ai|au|be|br|ca|cc|ch|co|de|es|eu|fr|in|io|jp|ly|me|nl|no|nz|"
    "se|tv|uk|us"
)
_WRITTEN_LINK = re.compile(
    rf"(?i:\b(?:https?://|www\.)[^\s/]+\.[^\s]+)"
    rf"|"
    rf"\b(?:[A-Za-z0-9-]+\.)+(?:{_BARE_TLDS})(?:/[^\s]+|\?[^\s]+)"
)
_FIND_RESOURCES_LIMIT = 10
# Match rules about how the submission itself is formatted, not subject
# matter such as CSS fonts, page layout, or file formats.
_SUBMISSION_FORMATTING = re.compile(
    r"(?i)("
    r"double[-\s]?spac(?:e|ed|ing)|"
    r"single[-\s]?spac(?:e|ed|ing)|"
    r"\d+\s*pt\b|"
    r"\d+[-\s]point\s+font|"
    r"times\s+new\s+roman|"
    r"font\s+and\s+spacing|"
    r"spacing\s+used|"
    r"font\s+used|"
    r"specif(?:y|ies|ied)\s+(?:the\s+)?font|"
    r"submission(?:'s)?\s+font"
    r")"
)
_QUERY_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "to",
        "of",
        "for",
        "and",
        "or",
        "in",
        "on",
        "with",
        "from",
        "by",
        "at",
        "is",
        "are",
    }
)


def _contains_written_link(value: object) -> bool:
    if isinstance(value, str):
        return _WRITTEN_LINK.search(value) is not None
    if isinstance(value, dict):
        return any(_contains_written_link(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_written_link(item) for item in value)
    return False


def _reject_written_links(
    tool_input: object,
) -> tuple[dict[str, str], bool] | None:
    if _contains_written_link(tool_input):
        return {"content": _WRITTEN_LINK_ERROR}, True
    return None


TOOLS = [
    {
        "name": "create_course",
        "description": (
            "Creates a new course and adds it to the database. "
            "Returns the new course_id, which is required by create_week."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "course_name": {
                    "type": "string",
                    "description": "The name of the course",
                },
                "course_description": {
                    "type": "string",
                    "description": "A detailed description of the course",
                },
            },
            "required": ["course_name", "course_description"],
        },
    },
    {
        "name": "create_week",
        "description": (
            "Creates a new week within a course and adds it to the database. "
            "Returns the new week_id, which is required by create_assignment."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "course_id": {
                    "type": "string",
                    "description": "The course_id returned by create_course",
                },
                "week_number": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Position of this week in the course, starting at 1",
                },
                "week_description": {
                    "type": "string",
                    "description": "What this week covers: topics, goals, and any key concepts",
                },
            },
            "required": ["course_id", "week_number", "week_description"],
        },
    },
    {
        "name": "create_assignment",
        "description": (
            "Creates a new assignment within a week and adds it to the database. "
            "Each week should have 2 to 4 text assignments, scaled to the learner's time, "
            "then one quiz. "
            "A quiz is a post-learning test of only that week's taught material: "
            "create it after the week's text work, give it a later due date, and "
            "never use it as a diagnostic or pre-test of prior knowledge. "
            "Returns the new assignment_id. If assignment_type is 'quiz', "
            "follow up with create_quiz using that assignment_id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "week_id": {
                    "type": "string",
                    "description": "The week_id returned by create_week",
                },
                "assignment_type": {
                    "type": "string",
                    "enum": ["text", "quiz"],
                    "description": (
                        "'text' for a written response the student writes freely, "
                        "'quiz' for a set of questions"
                    ),
                },
                "assignment_name": {
                    "type": "string",
                    "description": "A short title for the assignment",
                },
                "assignment_description": {
                    "type": "string",
                    "description": "Instructions shown to the student",
                },
                "rubric": {
                    "type": "object",
                    "description": (
                        "The grading rubric stored with this assignment. "
                        "For a text assignment, criteria must be scorable from "
                        "a plain-text answer: understanding, correctness, and "
                        "completeness for that assignment's goals. Do not "
                        "include font, spacing, or other formatting a textarea "
                        "cannot show."
                    ),
                    "properties": {
                        "criteria": {
                            "type": "array",
                            "description": "The individual criteria submissions are graded against",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {
                                        "type": "string",
                                        "description": "Short name of the criterion",
                                    },
                                    "description": {
                                        "type": "string",
                                        "description": "What full credit looks like for this criterion",
                                    },
                                    "points": {
                                        "type": "number",
                                        "description": "Maximum points for this criterion",
                                    },
                                },
                                "required": ["name", "description", "points"],
                            },
                        }
                    },
                    "required": ["criteria"],
                },
                "due_date": {
                    "type": "string",
                    "description": (
                        "Optional ISO 8601 due date with timezone offset. "
                        "The server keeps it only when it falls inside the week's "
                        "date range; otherwise it assigns a date inside that week."
                    ),
                },
            },
            "required": [
                "week_id",
                "assignment_type",
                "assignment_name",
                "assignment_description",
                "rubric",
            ],
        },
    },
    {
        "name": "create_quiz",
        "description": (
            "Creates a quiz and its questions for an existing assignment whose "
            "assignment_type is 'quiz'. The quiz is a post-learning test of that "
            "week's taught material only — never a diagnostic or pre-test. "
            "Do not use this for text assignments."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "assignment_id": {
                    "type": "string",
                    "description": "The assignment_id returned by create_assignment",
                },
                "time_limit_minutes": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "How long the student has to complete the quiz, in minutes",
                },
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "description": "The quiz questions, in the order they should appear",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question_type": {
                                "type": "string",
                                "enum": ["short answer", "multiple choice"],
                                "description": "The format of the question",
                            },
                            "prompt": {
                                "type": "string",
                                "description": "The question text shown to the student",
                            },
                            "options": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "The answer choices. Only for multiple choice questions; "
                                    "omit for short answer"
                                ),
                            },
                            "correct_answer": {
                                "type": "string",
                                "description": (
                                    "The correct answer. For multiple choice, it must exactly "
                                    "match one of the options. For short answer, the expected "
                                    "answer or key points the grader should look for"
                                ),
                            },
                        },
                        "required": ["question_type", "prompt", "correct_answer"],
                    },
                },
            },
            "required": ["assignment_id", "time_limit_minutes", "questions"],
        },
    },
    {
        "name": "search_youtube",
        "description": (
            "Search YouTube for embeddable videos. Returns video id, title, "
            "channel, and a short description. Does not return URLs. "
            "Pass a video id to suggest_resource. Prefer find_resources first."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search text, for example the lesson topic",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "suggest_resource",
        "description": (
            "Suggest a catalog resource for a human to approve. Pass either "
            "video_id from search_youtube, or url plus type (youtube, article, "
            "docs, or book). Also pass title and topics. The row stays pending "
            "until a person approves it, so find_resources will not return it yet. "
            "Never pass a URL as video_id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "video_id": {
                    "type": "string",
                    "description": "11-character YouTube id from search_youtube",
                },
                "url": {
                    "type": "string",
                    "description": "Website URL. Do not use this for a video id.",
                },
                "type": {
                    "type": "string",
                    "enum": ["youtube", "article", "docs", "book"],
                    "description": "Required with url. youtube, article, docs, or book",
                },
                "title": {
                    "type": "string",
                    "description": "Title shown to the learner after approval",
                },
                "topics": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Topic words used by find_resources",
                },
                "assignment_id": {
                    "type": "string",
                    "description": (
                        "Optional assignment_id this suggestion is for. "
                        "When a person approves it, the resource is attached there."
                    ),
                },
            },
            "required": ["title", "topics"],
        },
    },
    {
        "name": "find_resources",
        "description": (
            "Search the checked catalog for usable resources (approved and ok). "
            "Returns id, title, type, and topics. Does not return URLs. "
            "Pass the ids to attach_resources."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Optional search text. Filler words are ignored, and "
                        "each remaining word is matched on its own against "
                        "titles and topics. At most 10 matches are returned"
                    ),
                },
                "type": {
                    "type": "string",
                    "enum": ["youtube", "article", "docs", "book"],
                    "description": "Optional resource type filter",
                },
            },
        },
    },
    {
        "name": "attach_resources",
        "description": (
            "Link catalog resources to an assignment by id. "
            "Takes assignment_id from create_assignment and resource ids from "
            "find_resources. Only usable resources and assignments owned by "
            "the current user are accepted."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "assignment_id": {
                    "type": "string",
                    "description": "The assignment_id returned by create_assignment",
                },
                "resource_ids": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string"},
                    "description": "Resource ids returned by find_resources",
                },
            },
            "required": ["assignment_id", "resource_ids"],
        },
    },
    {
        "name": "ask_user",
        "description": "Ask the user a clarifying question when the request is missing information you need. Use this tool any time you need clarification or missing information from the user before proceeding. Do not ask the user questions in plain text — always use this tool.",
        "input_schema": {
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
        },
    },
]


def create_course(
    tool_input,
    user_id: UUID,
    *,
    start_date: date | None = None,
) -> tuple[dict[str, str], bool]:
    rejected = _reject_written_links(tool_input)
    if rejected is not None:
        return rejected
    course_id = uuid4()
    try:
        course = Course(
            id=course_id,
            user_id=user_id,
            name=tool_input["course_name"],
            description=tool_input["course_description"],
            color=DEFAULT_COURSE_COLOR,
            start_date=start_date or date.today(),
        )
        course_id = add_course_to_db(course=course)
        return {"course_id": course_id}, False
    except InvalidCourseError as e:
        return {"content": str(e)}, True
    except KeyError as e:
        return {"content": f"Missing required fields {e}"}, True


def create_week(tool_input) -> tuple[dict[str, str], bool]:
    rejected = _reject_written_links(tool_input)
    if rejected is not None:
        return rejected
    week_id = uuid4()
    try:
        week = Week(
            id=week_id,
            course_id=tool_input["course_id"],
            week_number=tool_input["week_number"],
            description=tool_input["week_description"],
        )
        week_id = add_week_to_db(week=week)
        return {"week_id": week_id}, False
    except InvalidWeekError as e:
        return {"content": str(e)}, True
    except KeyError as e:
        return {"content": f"Missing required fields {e}"}, True


def _criterion_text(criterion: object) -> str:
    if not isinstance(criterion, dict):
        return ""
    parts = [criterion.get("name"), criterion.get("description")]
    return " ".join(part for part in parts if isinstance(part, str))


def _validate_text_rubric(rubric: object) -> str | None:
    """Return an error message when a text rubric cannot grade a plain-text answer."""
    if not isinstance(rubric, dict):
        return "Text assignment rubric must be an object with a criteria list."
    criteria = rubric.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        return "Text assignment rubric field 'criteria' must be a non-empty list."
    for index, criterion in enumerate(criteria, start=1):
        if not isinstance(criterion, dict):
            return (
                f"Criterion #{index} must be an object with name, "
                "description, and points."
            )
        name = criterion.get("name")
        description = criterion.get("description")
        points = criterion.get("points")
        label = name.strip() if isinstance(name, str) and name.strip() else f"#{index}"
        if not isinstance(name, str) or not name.strip():
            return f"Criterion '{label}' is missing field 'name'."
        if not isinstance(description, str) or not description.strip():
            return f"Criterion '{label}' is missing field 'description'."
        if not isinstance(points, (int, float)) or isinstance(points, bool):
            return f"Criterion '{label}' has invalid field 'points'."
        match = _SUBMISSION_FORMATTING.search(_criterion_text(criterion))
        if match:
            return (
                f"Criterion '{label}' mentions '{match.group(0)}', "
                "which a plain-text answer can't show."
            )
    return None


def create_assignment(
    tool_input,
    *,
    tz: tzinfo = UTC,
) -> tuple[dict[str, str], bool]:
    rejected = _reject_written_links(tool_input)
    if rejected is not None:
        return rejected
    assignment_id = uuid4()
    try:
        week_id = tool_input["week_id"]
        schedule = get_week_schedule_context(UUID(str(week_id)))
        if schedule is None:
            return {"content": "Week not found"}, True
        assignment_type = AssignmentType(tool_input["assignment_type"])
        if assignment_type is AssignmentType.TEXT:
            rubric_error = _validate_text_rubric(tool_input["rubric"])
            if rubric_error is not None:
                return {"content": rubric_error}, True
        provided = None
        raw_due = tool_input.get("due_date")
        if raw_due:
            provided = datetime.fromisoformat(str(raw_due))
        due_date = due_datetime_for_assignment(
            schedule["start_date"],
            schedule["week_number"],
            assignment_type,
            provided,
            tz=tz,
        )
        assignment = Assignment(
            id=assignment_id,
            week_id=week_id,
            type=assignment_type,
            name=tool_input["assignment_name"],
            description=tool_input["assignment_description"],
            rubric=tool_input["rubric"],
            due_date=due_date,
        )
        assignment_id = add_assignment_to_db(assignment=assignment)
        return {"assignment_id": assignment_id}, False
    except InvalidAssignmentError as e:
        return {"content": str(e)}, True
    except (KeyError, ValueError, TypeError) as e:
        return {"content": f"Invalid assignment input: {e}"}, True


def create_quiz(tool_input) -> tuple[dict[str, str], bool]:
    rejected = _reject_written_links(tool_input)
    if rejected is not None:
        return rejected
    quiz_id = uuid4()
    try:
        quiz = Quiz(
            id=quiz_id,
            assignment_id=tool_input["assignment_id"],
            time_limit=timedelta(minutes=tool_input["time_limit_minutes"]),
            questions=tool_input["questions"],
        )
        quiz_id = add_quiz_to_db(quiz=quiz)
        return {"quiz_id": quiz_id}, False
    except InvalidQuizError as e:
        return {"content": str(e)}, True
    except ValidationError as e:
        return {"content": str(e)}, True
    except KeyError as e:
        return {"content": f"Missing required fields {e}"}, True


def _short_text(value: str, limit: int = 200) -> str:
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def search_youtube(tool_input) -> tuple[dict, bool]:
    if not isinstance(tool_input, dict):
        return {"content": "Invalid search_youtube input"}, True
    query = tool_input.get("query")
    if not isinstance(query, str) or not query.strip():
        return {"content": "query is required"}, True
    api_key = os.getenv("YOUTUBE_API_KEY", "").strip()
    if not api_key:
        return {
            "content": (
                "YouTube search is unavailable because YOUTUBE_API_KEY is not set. "
                "Use find_resources, or suggest a site you are sure exists."
            )
        }, True
    try:
        response = httpx.get(
            _YOUTUBE_SEARCH_URL,
            params={
                "part": "snippet",
                "q": query.strip(),
                "type": "video",
                "videoEmbeddable": "true",
                "maxResults": 5,
                "safeSearch": "moderate",
                "key": api_key,
            },
            timeout=_YOUTUBE_SEARCH_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError:
        return {
            "content": "YouTube search failed. Use find_resources or try again."
        }, True
    if response.status_code != 200:
        return {
            "content": (
                f"YouTube search failed ({response.status_code}). "
                "Use find_resources or try again."
            )
        }, True
    try:
        payload = response.json()
    except ValueError:
        return {"content": "YouTube search returned an unreadable response."}, True
    videos = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        identity = item.get("id") if isinstance(item.get("id"), dict) else {}
        snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
        video_id = identity.get("videoId")
        title = snippet.get("title")
        if not isinstance(video_id, str) or not isinstance(title, str):
            continue
        channel = snippet.get("channelTitle")
        description = snippet.get("description")
        videos.append(
            {
                "video_id": video_id,
                "title": title.strip(),
                "channel": channel.strip() if isinstance(channel, str) else "",
                "description": (
                    _short_text(description) if isinstance(description, str) else ""
                ),
            }
        )
    return {"videos": videos}, False


def suggest_resource(tool_input, user_id: UUID | None = None) -> tuple[dict, bool]:
    if not isinstance(tool_input, dict):
        return {"content": "Invalid suggest_resource input"}, True
    topics = tool_input.get("topics")
    title = tool_input.get("title")
    if not isinstance(title, str) or not isinstance(topics, list):
        return {"content": "title and topics are required"}, True
    if not all(isinstance(topic, str) for topic in topics):
        return {"content": "topics must be a list of strings"}, True
    video_id = tool_input.get("video_id")
    url = tool_input.get("url")
    resource_type = tool_input.get("type")
    assignment_id = tool_input.get("assignment_id")
    if video_id is not None and not isinstance(video_id, str):
        return {"content": "video_id must be text"}, True
    if url is not None and not isinstance(url, str):
        return {"content": "url must be text"}, True
    if resource_type is not None and not isinstance(resource_type, str):
        return {"content": "type must be text"}, True
    if assignment_id is not None and not isinstance(assignment_id, str):
        return {"content": "assignment_id must be text"}, True
    try:
        resource_id = suggest_catalog_resource(
            title=title,
            topics=topics,
            video_id=(
                video_id.strip()
                if isinstance(video_id, str) and video_id.strip()
                else None
            ),
            url=url.strip() if isinstance(url, str) and url.strip() else None,
            type=resource_type.strip() if isinstance(resource_type, str) else None,
            assignment_id=(
                assignment_id.strip()
                if isinstance(assignment_id, str) and assignment_id.strip()
                else None
            ),
            user_id=str(user_id) if user_id is not None else None,
        )
    except SuggestResourceError as exc:
        return {"content": str(exc)}, True
    return {
        "resource_id": resource_id,
        "status": "pending",
        "detail": (
            "Saved for human approval. find_resources will not return it "
            "until it is approved."
        ),
    }, False


def find_resources(tool_input) -> tuple[dict, bool]:
    if not isinstance(tool_input, dict):
        return {"content": "Invalid find_resources input"}, True
    query = tool_input.get("query") or ""
    resource_type = tool_input.get("type")
    if not isinstance(query, str):
        return {"content": "query must be text"}, True
    if resource_type is not None and not isinstance(resource_type, str):
        return {"content": "type must be text"}, True
    query = query.strip()
    if isinstance(resource_type, str):
        resource_type = resource_type.strip() or None
    if resource_type is not None and resource_type not in RESOURCE_TYPES:
        allowed = ", ".join(RESOURCE_TYPES)
        return {"content": f"type must be one of: {allowed}"}, True

    terms = _query_terms(query)
    ranked: list[tuple[int, dict]] = []
    for resource in usable_resources():
        if resource_type is not None and resource.type.value != resource_type:
            continue
        hits = 0
        if terms:
            haystack = " ".join([resource.title, *resource.topics]).casefold()
            hits = sum(term in haystack for term in terms)
            if hits == 0:
                continue
        ranked.append(
            (
                hits,
                {
                    "id": str(resource.id),
                    "title": resource.title,
                    "type": resource.type.value,
                    "topics": list(resource.topics),
                },
            )
        )
    ranked.sort(key=lambda item: item[0], reverse=True)
    return {"resources": [item for _, item in ranked[:_FIND_RESOURCES_LIMIT]]}, False


def _query_terms(query: str) -> list[str]:
    """Split a search into words, dropping filler words.

    Punctuation stuck to a word is ignored. If every word is a stopword,
    the original words are used so the search is not empty.
    """
    terms = []
    for raw in query.casefold().split():
        term = raw.strip(".,;:!?\"'()[]{}")
        if term:
            terms.append(term)
    kept = [term for term in terms if term not in _QUERY_STOPWORDS]
    return kept or terms


def attach_resources(tool_input, user_id: UUID) -> tuple[dict, bool]:
    try:
        assignment_id = UUID(str(tool_input["assignment_id"]))
        raw_ids = tool_input["resource_ids"]
        if not isinstance(raw_ids, list) or not raw_ids:
            return {
                "content": "resource_ids must be a non-empty list of resource ids"
            }, True
        resource_ids: list[UUID] = []
        seen: set[UUID] = set()
        for item in raw_ids:
            resource_id = UUID(str(item))
            if resource_id in seen:
                continue
            seen.add(resource_id)
            resource_ids.append(resource_id)
        owner_id = user_id if isinstance(user_id, UUID) else UUID(str(user_id))
    except (KeyError, ValueError, TypeError, AttributeError) as e:
        return {"content": f"Invalid attach_resources input: {e}"}, True
    try:
        attach_assignment_resources(assignment_id, resource_ids, owner_id)
    except InvalidAssignmentError as e:
        return {"content": str(e)}, True
    return {
        "assignment_id": str(assignment_id),
        "resource_ids": [str(resource_id) for resource_id in resource_ids],
    }, False


def ask_user(tool_input) -> tuple[str, bool]:
    answer = input(f"\n{tool_input['question']}\n> ")
    return answer, False

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from uuid import UUID, uuid4

import pytest
from anthropic import Anthropic
from fastapi.testclient import TestClient
from pydantic import SecretStr

from agent.agent_loop import (
    CONTEXT_FILE,
    MAX_ITERATIONS,
    MAX_TOKENS,
    Agent,
    AgentRunResult,
    AskCancelled,
    _parse_max_iterations,
    learner_brief,
    run_agent,
    run_generation,
)
from agent.tools import ask_user
from backend.db import add_course_to_db, add_user_to_db, init_db
from backend.endpoints import (
    _ACTIVE_JOB_TIMEOUT_SECONDS,
    _AWAITING_INPUT_TIMEOUT_SECONDS,
    allowed_origins,
    app,
)
from backend.models import Course, User

SEEDED_USER = UUID("00000000-0000-0000-0000-000000000001")

GENERATE_BODY = {
    "goal": "Learn SQL joins",
    "level": "beginner",
    "time_available": "4 hours a week for 3 weeks",
    "timezone": "America/New_York",
}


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


def wait_for_job(client: TestClient, job_id: str) -> dict:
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


def wait_for_status(client: TestClient, job_id: str, status: str) -> dict:
    deadline = time.time() + 5
    last = None
    while time.time() < deadline:
        response = client.get(f"/courses/generate/{job_id}")
        assert response.status_code == 200
        last = response.json()
        if last["status"] == status:
            return last
        time.sleep(0.02)
    raise AssertionError(last)


def test_generate_polls_until_course_is_saved(client, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    course_id = uuid4()

    def fake_run_generation(
        *,
        user_id,
        goal,
        level,
        time_available,
        timezone_name,
        on_progress=None,
        on_course_created=None,
        should_stop=None,
        on_ask=None,
    ):
        assert goal == GENERATE_BODY["goal"]
        assert level == GENERATE_BODY["level"]
        assert time_available == GENERATE_BODY["time_available"]
        assert timezone_name == GENERATE_BODY["timezone"]
        assert on_ask is not None
        if on_progress:
            on_progress("Using create_course")
        started.set()
        assert release.wait(timeout=2)
        add_course_to_db(
            Course(
                id=course_id,
                user_id=user_id,
                name="SQL Joins",
                description=goal,
            )
        )
        if on_course_created:
            on_course_created(str(course_id))
        return AgentRunResult(
            course_id=str(course_id), summary="Built SQL Joins", completed=True
        )

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)

    try:
        created = client.post("/courses/generate", json=GENERATE_BODY)
        assert created.status_code == 202
        body = created.json()
        assert body["status"] == "pending"
        assert body["course_id"] is None
        job_id = body["job_id"]
        assert created.headers["location"] == f"/courses/generate/{job_id}"

        assert started.wait(timeout=2)
        running = client.get(f"/courses/generate/{job_id}")
        assert running.status_code == 200
        assert running.json()["status"] == "running"
        assert running.json()["detail"] == "Using create_course"
        assert running.json()["course"] is None
    finally:
        release.set()

    finished = wait_for_job(client, job_id)
    assert finished["status"] == "succeeded"
    assert finished["error"] is None
    assert finished["course_id"] == str(course_id)
    assert finished["course"]["id"] == str(course_id)
    assert finished["course"]["name"] == "SQL Joins"
    assert finished["course"]["description"] == "Learn SQL joins"
    assert finished["course"]["color"] == "#e5446d"
    assert finished["course"]["start_date"]
    assert finished["detail"] == "Built SQL Joins"

    listed = client.get("/courses")
    assert listed.status_code == 200
    assert any(item["id"] == str(course_id) for item in listed.json())


def test_generate_reports_failure_without_a_course(client, monkeypatch):
    def fake_run_generation(**kwargs):
        raise RuntimeError("ANTHROPIC_API_KEY is not set")

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)
    created = client.post("/courses/generate", json=GENERATE_BODY)
    assert created.status_code == 202
    finished = wait_for_job(client, created.json()["job_id"])
    assert finished["status"] == "failed"
    assert finished["error"] == "ANTHROPIC_API_KEY is not set"
    assert finished["course_id"] is None
    assert client.get("/courses").json() == []


def test_turn_cap_after_create_course_is_incomplete(client, monkeypatch):
    course_id = uuid4()

    def fake_run_generation(
        *,
        user_id,
        goal,
        level,
        time_available,
        timezone_name,
        on_progress=None,
        on_course_created=None,
        should_stop=None,
        on_ask=None,
    ):
        assert on_ask is not None
        add_course_to_db(
            Course(
                id=course_id,
                user_id=user_id,
                name="Partial SQL",
                description=goal,
            )
        )
        if on_course_created:
            on_course_created(str(course_id))
        return AgentRunResult(
            course_id=str(course_id),
            summary="Stopped mid-outline",
            completed=False,
        )

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)
    created = client.post("/courses/generate", json=GENERATE_BODY)
    assert created.status_code == 202
    finished = wait_for_job(client, created.json()["job_id"])
    assert finished["status"] == "incomplete"
    assert finished["course_id"] == str(course_id)
    assert finished["course"]["name"] == "Partial SQL"
    assert f"{MAX_ITERATIONS}-turn cap" in finished["detail"]
    assert "may be missing" in finished["detail"]
    assert "Stopped mid-outline" in finished["detail"]
    assert finished["error"] is None


def test_timed_out_worker_stops_before_another_build(client, monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr("backend.endpoints.time.monotonic", lambda: clock["now"])
    started = threading.Event()
    release = threading.Event()
    course_id = uuid4()
    writes_after_stop = {"n": 0}

    def fake_run_generation(**kwargs):
        should_stop = kwargs["should_stop"]
        user_id = kwargs["user_id"]
        on_progress = kwargs.get("on_progress")
        if on_progress:
            on_progress("Using create_course")
        if not started.is_set():
            add_course_to_db(
                Course(
                    id=course_id,
                    user_id=user_id,
                    name="SQL Joins",
                    description=kwargs["goal"],
                )
            )
            started.set()
            assert release.wait(timeout=5)
            if not should_stop():
                writes_after_stop["n"] += 1
            return AgentRunResult(
                course_id=str(course_id),
                summary="stopped after the course",
                completed=False,
                cancelled=bool(should_stop()),
            )
        return AgentRunResult(course_id=None, summary="", completed=True)

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)
    minutes = _ACTIVE_JOB_TIMEOUT_SECONDS // 60
    unit = "minute" if minutes == 1 else "minutes"
    try:
        first = client.post("/courses/generate", json=GENERATE_BODY)
        assert first.status_code == 202
        job_id = first.json()["job_id"]
        assert started.wait(timeout=2)

        clock["now"] += 60
        blocked = client.post("/courses/generate", json=GENERATE_BODY)
        assert blocked.status_code == 409
        assert job_id in blocked.json()["detail"]

        clock["now"] += _ACTIVE_JOB_TIMEOUT_SECONDS
        stale = client.get(f"/courses/generate/{job_id}")
        assert stale.status_code == 200
        assert stale.json()["status"] == "running"
        assert stale.json()["error"] is None
        assert "Stopping the build" in stale.json()["detail"]
        still_blocked = client.post("/courses/generate", json=GENERATE_BODY)
        assert still_blocked.status_code == 409

        release.set()
        finished = wait_for_job(client, job_id)
        assert finished["status"] == "failed"
        assert f"timed out after {minutes} {unit}" in finished["error"]
        assert finished["course_id"] == str(course_id)
        assert writes_after_stop["n"] == 0
        assert len(client.get("/courses").json()) == 1

        again = client.post("/courses/generate", json=GENERATE_BODY)
        assert again.status_code == 202
        assert again.json()["job_id"] != job_id
        assert wait_for_job(client, again.json()["job_id"])["status"] == "failed"
    finally:
        release.set()


def test_run_agent_stops_before_model_turn_and_tool_call(monkeypatch):
    calls = {"model": 0, "tool": 0}

    class _Block:
        def __init__(self, kind: str):
            self.type = kind
            self.name = "create_course"
            self.input = {}
            self.id = "tool-1"
            self.text = "hello"

    class _Response:
        def __init__(self, content):
            self.content = content

    def fake_make_call(self, messages):
        calls["model"] += 1
        return _Response([_Block("tool_use")])

    def fake_tool(self, name, tool_input):
        calls["tool"] += 1
        return {"course_id": "course-1"}, False

    monkeypatch.setattr(Agent, "make_call", fake_make_call)
    monkeypatch.setattr(Agent, "process_tool_call", fake_tool)

    stopped = run_agent(
        user_id=SEEDED_USER,
        task="build a course",
        client=object(),
        model="test",
        should_stop=lambda: True,
    )
    assert stopped.cancelled is True
    assert stopped.completed is False
    assert stopped.course_id is None
    assert calls == {"model": 0, "tool": 0}

    checks = {"n": 0}

    def stop_before_tool() -> bool:
        checks["n"] += 1
        return checks["n"] > 1

    stopped_tool = run_agent(
        user_id=SEEDED_USER,
        task="build a course",
        client=object(),
        model="test",
        should_stop=stop_before_tool,
    )
    assert stopped_tool.cancelled is True
    assert stopped_tool.course_id is None
    assert calls == {"model": 1, "tool": 0}


def test_second_build_is_rejected_while_one_is_running(client, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def fake_run_generation(**kwargs):
        on_progress = kwargs.get("on_progress")
        if on_progress:
            on_progress("Using create_course")
        started.set()
        assert release.wait(timeout=2)
        return AgentRunResult(course_id=None, summary="", completed=True)

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)
    try:
        first = client.post("/courses/generate", json=GENERATE_BODY)
        assert first.status_code == 202
        job_id = first.json()["job_id"]
        assert started.wait(timeout=2)
        second = client.post("/courses/generate", json=GENERATE_BODY)
        assert second.status_code == 409
        assert job_id in second.json()["detail"]
    finally:
        release.set()

    assert wait_for_job(client, job_id)["status"] == "failed"
    third = client.post("/courses/generate", json=GENERATE_BODY)
    assert third.status_code == 202
    assert wait_for_job(client, third.json()["job_id"])["status"] == "failed"


def test_finished_jobs_expire(client, monkeypatch):
    def fake_run_generation(**kwargs):
        return AgentRunResult(course_id=None, summary="no course", completed=True)

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)
    monkeypatch.setattr("backend.endpoints._MAX_FINISHED_JOBS", 1)
    first = client.post("/courses/generate", json=GENERATE_BODY)
    first_id = first.json()["job_id"]
    assert wait_for_job(client, first_id)["status"] == "failed"

    second = client.post("/courses/generate", json=GENERATE_BODY)
    second_id = second.json()["job_id"]
    assert wait_for_job(client, second_id)["status"] == "failed"

    # The next read evicts the oldest finished job once the cap is exceeded.
    assert client.get(f"/courses/generate/{first_id}").status_code == 404
    assert client.get(f"/courses/generate/{second_id}").status_code == 200

    monkeypatch.setattr("backend.endpoints._FINISHED_JOB_TTL_SECONDS", 0)
    assert client.get(f"/courses/generate/{second_id}").status_code == 404


def test_generate_rejects_blank_fields(client):
    response = client.post(
        "/courses/generate",
        json={**GENERATE_BODY, "goal": "   "},
    )
    assert response.status_code == 422

    missing = client.post(
        "/courses/generate",
        json={"goal": "Learn SQL joins", "level": "beginner"},
    )
    assert missing.status_code == 422


def test_generate_rejects_invalid_timezone(client, monkeypatch):
    def fail_if_called(**kwargs):
        raise AssertionError("invalid timezone should not start a build")

    monkeypatch.setattr("backend.endpoints.run_generation", fail_if_called)
    response = client.post(
        "/courses/generate",
        json={**GENERATE_BODY, "timezone": "Eastern"},
    )
    assert response.status_code == 422
    assert "timezone" in response.text
    assert client.get("/courses").json() == []


def test_unknown_generation_job_is_not_found(client):
    response = client.get(f"/courses/generate/{uuid4()}")
    assert response.status_code == 404


def test_cors_preflight_allows_local_vite(client):
    origin = "http://localhost:5173"
    response = client.options(
        "/courses/generate",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == origin

    blocked = client.options(
        "/courses/generate",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert blocked.headers.get("access-control-allow-origin") != "http://evil.example"


def test_allowed_origins_reads_env(monkeypatch):
    monkeypatch.delenv("APP_PUBLIC_URL", raising=False)
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5173, http://127.0.0.1:4173")
    assert allowed_origins() == ["http://localhost:5173", "http://127.0.0.1:4173"]

    monkeypatch.setenv("CORS_ORIGINS", "  ")
    assert allowed_origins() == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    monkeypatch.setenv("APP_PUBLIC_URL", "https://ryland.example/")
    assert allowed_origins() == ["https://ryland.example"]

    monkeypatch.setenv("CORS_ORIGINS", "https://app.example, https://ryland.example/")
    assert allowed_origins() == ["https://app.example", "https://ryland.example"]


def test_learner_brief_includes_what_the_agent_asks_for():
    brief = learner_brief(
        goal="Learn SQL joins",
        level="beginner",
        time_available="4 hours a week for 3 weeks",
        timezone_name="America/New_York",
    )
    assert "Goal: Learn SQL joins" in brief
    assert "Level: beginner" in brief
    assert "Time available: 4 hours a week for 3 weeks" in brief
    assert "Timezone: America/New_York" in brief
    assert "Current date and time:" in brief
    assert "could not resolve" not in brief

    unknown = learner_brief(
        goal="Learn SQL joins",
        level="beginner",
        time_available="4 hours a week",
        timezone_name="not-a-timezone",
    )
    assert "not-a-timezone" in unknown
    assert "could not resolve timezone" in unknown


def test_run_generation_requires_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY is not set"):
        run_generation(
            user_id=SEEDED_USER,
            goal="Learn SQL joins",
            level="beginner",
            time_available="4 hours a week",
            timezone_name="UTC",
        )


def test_cli_agent_still_asks_on_the_terminal_by_default():
    agent = Agent(user_id=SEEDED_USER, client=object(), model="claude-haiku-4-5")
    assert agent.ask is ask_user


def test_generate_pauses_for_clarifying_answers_then_resumes(client, monkeypatch):
    course_id = uuid4()
    asked = threading.Event()
    saw_answers = threading.Event()

    def fake_run_generation(**kwargs):
        on_ask = kwargs["on_ask"]
        on_progress = kwargs.get("on_progress")
        user_id = kwargs["user_id"]
        if on_progress:
            on_progress("Planning the outline")
        asked.set()
        answers = on_ask(
            [
                "Do you prefer theory or hands-on labs?",
                "Any topics to skip?",
            ]
        )
        assert answers == ["hands-on labs", "skip recursion"]
        saw_answers.set()
        if on_progress:
            on_progress("Using create_course")
        add_course_to_db(
            Course(
                id=course_id,
                user_id=user_id,
                name="SQL Joins",
                description=kwargs["goal"],
            )
        )
        return AgentRunResult(
            course_id=str(course_id),
            summary="Built with clarifications",
            completed=True,
        )

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)

    created = client.post("/courses/generate", json=GENERATE_BODY)
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    assert asked.wait(timeout=2)

    waiting = wait_for_status(client, job_id, "awaiting_input")
    assert waiting["questions"] == [
        "Do you prefer theory or hands-on labs?",
        "Any topics to skip?",
    ]
    assert waiting["detail"] == "Waiting for your answers"
    assert waiting["course_id"] is None

    # Still blocks a second build while waiting on the user.
    blocked = client.post("/courses/generate", json=GENERATE_BODY)
    assert blocked.status_code == 409
    assert job_id in blocked.json()["detail"]

    wrong_count = client.post(
        f"/courses/generate/{job_id}/answers",
        json={"answers": ["only one"]},
    )
    assert wrong_count.status_code == 422

    blank = client.post(
        f"/courses/generate/{job_id}/answers",
        json={"answers": ["hands-on labs", "   "]},
    )
    assert blank.status_code == 422

    resumed = client.post(
        f"/courses/generate/{job_id}/answers",
        json={"answers": ["hands-on labs", "skip recursion"]},
    )
    assert resumed.status_code == 200
    body = resumed.json()
    assert body["status"] == "running"
    assert body["questions"] is None
    assert body["detail"] == "Resuming course generation"
    assert saw_answers.wait(timeout=2)

    finished = wait_for_job(client, job_id)
    assert finished["status"] == "succeeded"
    assert finished["course_id"] == str(course_id)
    assert finished["questions"] is None

    not_waiting = client.post(
        f"/courses/generate/{job_id}/answers",
        json={"answers": ["too late"]},
    )
    assert not_waiting.status_code == 409


def test_awaiting_input_does_not_consume_agent_timeout(client, monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr("backend.endpoints.time.monotonic", lambda: clock["now"])
    asked = threading.Event()
    release = threading.Event()
    course_id = uuid4()

    def fake_run_generation(**kwargs):
        on_ask = kwargs["on_ask"]
        asked.set()
        answers = on_ask(["Still there?"])
        assert answers == ["yes"]
        assert release.wait(timeout=2)
        add_course_to_db(
            Course(
                id=course_id,
                user_id=kwargs["user_id"],
                name="SQL Joins",
                description=kwargs["goal"],
            )
        )
        return AgentRunResult(
            course_id=str(course_id),
            summary="Finished after a slow answer",
            completed=True,
        )

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)

    created = client.post("/courses/generate", json=GENERATE_BODY)
    job_id = created.json()["job_id"]
    assert asked.wait(timeout=2)
    wait_for_status(client, job_id, "awaiting_input")

    # Wall clock exceeds the agent timeout while waiting on the learner.
    clock["now"] += _ACTIVE_JOB_TIMEOUT_SECONDS + 120
    still_waiting = client.get(f"/courses/generate/{job_id}")
    assert still_waiting.status_code == 200
    assert still_waiting.json()["status"] == "awaiting_input"
    assert still_waiting.json()["error"] is None

    resumed = client.post(
        f"/courses/generate/{job_id}/answers",
        json={"answers": ["yes"]},
    )
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "running"
    release.set()

    finished = wait_for_job(client, job_id)
    assert finished["status"] == "succeeded"
    assert finished["course_id"] == str(course_id)


def test_awaiting_input_has_its_own_timeout(client, monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr("backend.endpoints.time.monotonic", lambda: clock["now"])
    asked = threading.Event()

    def fake_run_generation(**kwargs):
        asked.set()
        try:
            kwargs["on_ask"](["Are you still there?"])
        except AskCancelled:
            return AgentRunResult(
                course_id=None,
                summary="",
                completed=False,
                cancelled=True,
            )
        return AgentRunResult(course_id=None, summary="", completed=True)

    monkeypatch.setattr("backend.endpoints.run_generation", fake_run_generation)

    created = client.post("/courses/generate", json=GENERATE_BODY)
    job_id = created.json()["job_id"]
    assert asked.wait(timeout=2)
    wait_for_status(client, job_id, "awaiting_input")

    clock["now"] += _AWAITING_INPUT_TIMEOUT_SECONDS + 1
    stale = client.get(f"/courses/generate/{job_id}")
    assert stale.status_code == 200
    assert "waiting too long for answers" in stale.json()["detail"]

    finished = wait_for_job(client, job_id)
    assert finished["status"] == "failed"
    assert "Waited too long for clarifying answers" in finished["error"]


def test_run_agent_batches_ask_user_through_on_ask(monkeypatch):
    class _Block:
        def __init__(self, kind: str, **fields):
            self.type = kind
            self.name = fields.get("name")
            self.input = fields.get("input", {})
            self.id = fields.get("id", "tool-1")
            self.text = fields.get("text", "")

    class _Response:
        def __init__(self, content):
            self.content = content

    calls = {"n": 0}
    asked = []

    def fake_make_call(self, messages):
        calls["n"] += 1
        if calls["n"] == 1:
            return _Response(
                [
                    _Block(
                        "tool_use",
                        name="ask_user",
                        id="ask-1",
                        input={"question": "Pace?"},
                    ),
                    _Block(
                        "tool_use",
                        name="ask_user",
                        id="ask-2",
                        input={"question": "Focus?"},
                    ),
                ]
            )
        return _Response([_Block("text", text="done")])

    def on_ask(questions):
        asked.append(list(questions))
        return ["steady", "joins"]

    monkeypatch.setattr(Agent, "make_call", fake_make_call)
    result = run_agent(
        user_id=SEEDED_USER,
        task="build",
        client=object(),
        model="test",
        on_ask=on_ask,
    )
    assert asked == [["Pace?", "Focus?"]]
    assert result.completed is True
    assert result.cancelled is False


def test_run_agent_on_ask_cancel_marks_cancelled(monkeypatch):
    class _Block:
        def __init__(self):
            self.type = "tool_use"
            self.name = "ask_user"
            self.input = {"question": "Need more detail?"}
            self.id = "ask-1"

    class _Response:
        def __init__(self):
            self.content = [_Block()]

    monkeypatch.setattr(Agent, "make_call", lambda self, messages: _Response())

    def on_ask(questions):
        raise AskCancelled()

    result = run_agent(
        user_id=SEEDED_USER,
        task="build",
        client=object(),
        model="test",
        on_ask=on_ask,
    )
    assert result.cancelled is True
    assert result.completed is False


def test_context_file_does_not_depend_on_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    agent = Agent(
        user_id=SEEDED_USER,
        client=object(),
        model="claude-haiku-4-5",
        context_file=CONTEXT_FILE,
    )
    assert CONTEXT_FILE.is_file()
    assert "course-building agent" in agent.system_prompt


def test_default_generation_limits():
    assert _parse_max_iterations(None) == 48
    assert _parse_max_iterations("") == 48
    assert _parse_max_iterations("   ") == 48
    assert _parse_max_iterations("12") == 12
    assert MAX_TOKENS == 4096
    assert MAX_ITERATIONS == _parse_max_iterations(os.getenv("AGENT_MAX_ITERATIONS"))


def test_make_call_uses_configured_max_tokens(monkeypatch):
    captured = {}

    class _Response:
        def __init__(self):
            self.content = []

    def fake_create(**kwargs):
        captured.update(kwargs)
        return _Response()

    client = Anthropic(api_key="test-key")
    monkeypatch.setattr(client.messages, "create", fake_create)
    agent = Agent(
        user_id=SEEDED_USER,
        client=client,
        model="claude-haiku-4-5",
        context_file=CONTEXT_FILE,
    )
    agent.make_call([{"role": "user", "content": "build"}])
    assert captured["max_tokens"] == MAX_TOKENS
    assert captured["model"] == "claude-haiku-4-5"


def test_context_asks_for_several_text_assignments_per_week():
    prompt = CONTEXT_FILE.read_text()
    assert "2 to 4 text assignments" in prompt
    assert "time the learner has" in prompt
    assert "one post-learning quiz" in prompt
    assert "later due date" in prompt
    assert "never a diagnostic or pre-test" in prompt

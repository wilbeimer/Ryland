import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from anthropic import Anthropic
from dotenv import load_dotenv

from agent.tools import (
    TOOLS,
    ask_user,
    attach_resources,
    create_assignment,
    create_course,
    create_quiz,
    create_week,
    find_resources,
    search_youtube,
    suggest_resource,
)
from backend.db import DAILY_LLM_LIMIT_DETAIL, init_db, reserve_daily_llm_call
from backend.exceptions import DailyLlmLimitReached

load_dotenv()

# Course generator agent turn cap. Override with AGENT_MAX_ITERATIONS.
_DEFAULT_MAX_ITERATIONS = 48


def _parse_max_iterations(raw: str | None) -> int:
    """Blank or unset uses the default turn cap."""
    text = (raw or "").strip()
    if not text:
        return _DEFAULT_MAX_ITERATIONS
    return int(text)


MAX_ITERATIONS = _parse_max_iterations(os.getenv("AGENT_MAX_ITERATIONS"))
# Output budget per model call, enough for a week's rubrics and quiz questions.
MAX_TOKENS = 4096
MODEL = "claude-haiku-4-5"
CONTEXT_FILE = Path(__file__).resolve().parent / "CONTEXT.md"


@dataclass
class AgentRunResult:
    course_id: str | None
    summary: str
    completed: bool
    cancelled: bool = False


class AskCancelled(Exception):
    """Raised when a clarifying-question wait is cancelled (timeout/stop)."""


class Agent:
    def __init__(
        self,
        user_id,
        client,
        model,
        tools=None,
        context_file=None,
        ask=None,
        course_start_date: date | None = None,
        timezone_name: str | None = None,
    ):
        self.user_id = user_id
        self.client = client
        self.model = model
        self.tools = tools if tools is not None else []
        self.ask = ask if ask is not None else ask_user
        self.course_start_date = course_start_date or date.today()
        try:
            self.due_tz = ZoneInfo(timezone_name) if timezone_name else UTC
        except (ZoneInfoNotFoundError, ValueError):
            self.due_tz = UTC

        self.system_prompt = ""
        if context_file:
            with open(context_file, "r") as context:
                self.system_prompt = context.read()

        self.responses = []

    def process_tool_call(self, tool_name: str, tool_input: dict):
        match tool_name:
            case "create_course":
                return create_course(
                    tool_input,
                    self.user_id,
                    start_date=self.course_start_date,
                )
            case "create_week":
                return create_week(tool_input)
            case "create_assignment":
                return create_assignment(tool_input, tz=self.due_tz)
            case "create_quiz":
                return create_quiz(tool_input)
            case "find_resources":
                return find_resources(tool_input)
            case "search_youtube":
                return search_youtube(tool_input)
            case "suggest_resource":
                return suggest_resource(tool_input, self.user_id)
            case "attach_resources":
                return attach_resources(tool_input, self.user_id)
            case "ask_user":
                return self.ask(tool_input)
            case _:
                return f"Unknown tool: {tool_name}", True

    def make_call(self, messages):
        if type(self.client) is Anthropic:
            message = self.client.messages.create(
                max_tokens=MAX_TOKENS,
                messages=messages,
                tools=self.tools,
                model=self.model,
                system=self.system_prompt,
            )
        else:
            raise ValueError("Model couldn't be matched to client")

        self.responses.append(message)
        return self.responses[-1]


def _stop_requested(should_stop: Callable[[], bool] | None) -> bool:
    return bool(should_stop and should_stop())


def _question_from_ask_input(tool_input: object) -> str:
    if isinstance(tool_input, dict):
        return str(tool_input.get("question") or "").strip()
    return ""


def _resolve_ask_answers(
    ask_blocks: list,
    *,
    agent: Agent,
    on_ask: Callable[[list[str]], list[str]] | None,
) -> dict[str, tuple[str, bool]]:
    """Answer every ask_user in a turn together so the UI can show one box."""
    if not ask_blocks:
        return {}

    questions = [
        _question_from_ask_input(block.input) or "(no question provided)"
        for block in ask_blocks
    ]

    if on_ask is not None:
        answers = on_ask(questions)
        if len(answers) != len(questions):
            raise ValueError(
                f"on_ask returned {len(answers)} answers for {len(questions)} questions"
            )
        return {
            block.id: (str(answer), False)
            for block, answer in zip(ask_blocks, answers, strict=True)
        }

    resolved: dict[str, tuple[str, bool]] = {}
    for block, question in zip(ask_blocks, questions, strict=True):
        result, is_error = agent.ask({"question": question})
        resolved[block.id] = (str(result), is_error)
    return resolved


def run_agent(user_id: UUID, task: str, **kwargs) -> AgentRunResult:
    messages: list[dict] = [{"role": "user", "content": task}]
    on_progress: Callable[[str], None] | None = kwargs.get("on_progress")
    on_course_created: Callable[[str], None] | None = kwargs.get("on_course_created")
    should_stop: Callable[[], bool] | None = kwargs.get("should_stop")
    on_ask: Callable[[list[str]], list[str]] | None = kwargs.get("on_ask")
    agent = Agent(
        user_id=user_id,
        client=kwargs["client"],
        model=kwargs["model"],
        tools=TOOLS,
        context_file=CONTEXT_FILE,
        ask=kwargs.get("ask"),
        course_start_date=kwargs.get("course_start_date"),
        timezone_name=kwargs.get("timezone_name"),
    )

    course_id = None
    summary_parts: list[str] = []
    completed = False

    for iteration in range(MAX_ITERATIONS):
        if _stop_requested(should_stop):
            print("Agent stopped")
            return AgentRunResult(
                course_id=course_id,
                summary="\n".join(summary_parts),
                completed=False,
                cancelled=True,
            )

        print(f"\n--- Turn {iteration + 1} ---")
        if on_progress:
            on_progress(f"Turn {iteration + 1}")

        response = agent.make_call(messages)

        ask_blocks = [
            block
            for block in response.content
            if block.type == "tool_use" and block.name == "ask_user"
        ]
        try:
            ask_answers = _resolve_ask_answers(ask_blocks, agent=agent, on_ask=on_ask)
        except AskCancelled:
            print("Agent stopped while waiting for clarifying answers")
            return AgentRunResult(
                course_id=course_id,
                summary="\n".join(summary_parts),
                completed=False,
                cancelled=True,
            )

        tool_results = []
        has_tool_use = False
        for block in response.content:
            if block.type == "text":
                print(f"Claude: {block.text}")
                if block.text and block.text.strip():
                    summary_parts.append(block.text.strip())
            elif block.type == "tool_use":
                if _stop_requested(should_stop):
                    print("Agent stopped")
                    return AgentRunResult(
                        course_id=course_id,
                        summary="\n".join(summary_parts),
                        completed=False,
                        cancelled=True,
                    )
                has_tool_use = True
                print(f"Using tool: {block.name}")
                print(f"Input: {block.input}")
                if on_progress:
                    on_progress(f"Using {block.name}")

                if block.name == "ask_user":
                    result, is_error = ask_answers[block.id]
                else:
                    result, is_error = agent.process_tool_call(block.name, block.input)
                print(f"Result: {result}")

                if (
                    block.name == "create_course"
                    and not is_error
                    and isinstance(result, dict)
                    and result.get("course_id")
                    and course_id is None
                ):
                    course_id = str(result["course_id"])
                    if on_course_created:
                        on_course_created(course_id)

                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": str(result),
                        "is_error": is_error,
                    }
                )

        messages.append({"role": "assistant", "content": response.content})

        if not has_tool_use:
            print("Agent complete")
            completed = True
            break

        if tool_results:
            messages.append({"role": "user", "content": tool_results})

    summary = "\n".join(summary_parts)
    return AgentRunResult(course_id=course_id, summary=summary, completed=completed)


def learner_brief(
    goal: str, level: str, time_available: str, timezone_name: str
) -> str:
    """The facts CONTEXT.md would otherwise collect with ask_user."""
    try:
        now = datetime.now(ZoneInfo(timezone_name))
        clock = now.isoformat(timespec="minutes")
    except (ZoneInfoNotFoundError, ValueError):
        now = datetime.now(UTC)
        clock = (
            f"{now.isoformat(timespec='minutes')} "
            f"(could not resolve timezone {timezone_name}; use that name for due-date offsets)"
        )

    return (
        f"Goal: {goal}\n"
        f"Level: {level}\n"
        f"Time available: {time_available}\n"
        f"Timezone: {timezone_name}\n"
        f"Current date and time: {clock}\n"
    )


def run_generation(
    *,
    user_id: UUID,
    goal: str,
    level: str,
    time_available: str,
    timezone_name: str,
    on_progress: Callable[[str], None] | None = None,
    on_course_created: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_ask: Callable[[list[str]], list[str]] | None = None,
) -> AgentRunResult:
    """Run one course build without reading from the terminal.

    The brief is what the CLI collects through ask_user: goal, level, time
    available, timezone, and the current date. Prefer not calling ask_user for
    those fields. When on_ask is provided (HTTP generate job), further
    clarifying questions pause for the user instead of ending the job. Without
    on_ask, ask_user is answered from the same brief.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")

    brief = learner_brief(goal, level, time_available, timezone_name)
    try:
        course_start_date = datetime.now(ZoneInfo(timezone_name)).date()
    except (ZoneInfoNotFoundError, ValueError):
        course_start_date = datetime.now(UTC).date()
    task = (
        "Build a complete course for this learner. "
        "The brief already includes their goal, level, time available, timezone, "
        "and the current date. Start creating the course. "
        "Do not call ask_user for information that is in the brief.\n\n"
        f"{brief}"
    )

    def answer_from_brief(tool_input: dict) -> tuple[str, bool]:
        question = ""
        if isinstance(tool_input, dict):
            question = str(tool_input.get("question") or "")
        prefix = "That information was already provided. Continue building from this brief.\n"
        if question:
            prefix += f"Question: {question}\n"
        return prefix + brief, False

    client = Anthropic(api_key=api_key)
    return run_agent(
        user_id=user_id,
        task=task,
        model=MODEL,
        client=client,
        ask=answer_from_brief,
        on_ask=on_ask,
        on_progress=on_progress,
        on_course_created=on_course_created,
        should_stop=should_stop,
        course_start_date=course_start_date,
        timezone_name=timezone_name,
    )


def main(user_id: UUID | None = None):
    if not user_id:
        user_id = UUID("00000000-0000-0000-0000-000000000001")

    task = input("> ")
    try:
        reserve_daily_llm_call(user_id)
    except DailyLlmLimitReached:
        raise SystemExit(DAILY_LLM_LIMIT_DETAIL) from None
    client = Anthropic(
        api_key=os.getenv("ANTHROPIC_API_KEY"),
    )
    run_agent(user_id=user_id, task=task, model=MODEL, client=client)


if __name__ == "__main__":
    init_db()
    main()

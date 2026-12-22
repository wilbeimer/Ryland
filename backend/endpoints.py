import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Annotated
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials

from agent.agent_loop import MAX_ITERATIONS, AskCancelled, run_generation
from backend.auth import (
    bearer_scheme,
    confirm_email_token,
    end_session,
    enforce_invite_code,
    get_current_user,
    issue_password_reset_token,
    issue_verification_token,
    password_reset_link,
    reset_password_with_token,
    start_session,
    verification_link,
)
from backend.course_dates import DEFAULT_COURSE_COLOR, due_datetime_for_assignment
from backend.db import (
    DAILY_LLM_LIMIT_DETAIL,
    account_within_restore_window,
    add_assignment_to_db,
    add_course_to_db,
    add_quiz_to_db,
    add_submission_to_db,
    add_week_to_db,
    create_account,
    delete_course_from_db,
    get_assignment_detail,
    get_assignments,
    get_calendar_weeks,
    get_courses,
    get_owned_assignment,
    get_owned_course,
    get_owned_week,
    get_quiz,
    get_submissions,
    get_user_by_email,
    get_user_by_username,
    get_week_schedule_context,
    get_weeks,
    init_db,
    reserve_daily_llm_call,
    restore_account,
    soft_delete_account,
    update_course_color,
    update_user_password,
)
from backend.exceptions import (
    DailyLlmLimitReached,
    DuplicateEmailError,
    DuplicateUsernameError,
    DuplicateWeekError,
    InvalidAssignmentError,
    InvalidCourseError,
    InvalidQuizError,
    InvalidSubmissionError,
    InvalidWeekError,
)
from backend.mail import send_password_reset_email, send_verification_email
from backend.models import (
    Assignment,
    AssignmentDetailOut,
    AssignmentOut,
    CalendarWeekOut,
    Course,
    CourseOut,
    CourseResourceWeekOut,
    DeleteAccountRequest,
    ForgotPasswordOut,
    ForgotPasswordRequest,
    GenerateAnswersRequest,
    GenerateCourseRequest,
    GenerateJobOut,
    PendingResourceOut,
    PublicQuizOut,
    Quiz,
    RequestAddAssignment,
    RequestAddCourse,
    RequestAddQuiz,
    RequestAddSubmission,
    RequestAddWeek,
    RequestPatchCourse,
    ResetPasswordOut,
    ResetPasswordRequest,
    SignInOut,
    SignInRequest,
    SignUpOut,
    SignUpRequest,
    Submission,
    User,
    UserOut,
    VerifyEmailOut,
    VerifyEmailRequest,
    Week,
    WeekOut,
)
from backend.passwords import hash_password, is_password_hash, verify_password
from backend.rate_limit import enforce_auth_rate_limit
from backend.resources import (
    list_pending_resources,
    recheck_stale_assignment_resources,
    recheck_stale_course_resources,
    resources_for_course,
    set_pending_resource_status,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


load_dotenv()

app = FastAPI(lifespan=lifespan)
logger = logging.getLogger(__name__)

_DEFAULT_CORS_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
)


def _browser_origin(value: str) -> str | None:
    cleaned = value.strip().rstrip("/")
    return cleaned or None


def allowed_origins() -> list[str]:
    """Browser origins allowed to call the API.

    ``CORS_ORIGINS`` is a comma-separated list. ``APP_PUBLIC_URL`` is included
    when set, without a trailing slash. When neither is set, local Vite
    origins stay allowed.
    """
    configured: list[str] = []
    raw = os.getenv("CORS_ORIGINS")
    if raw and raw.strip():
        configured.extend(
            origin
            for origin in (_browser_origin(part) for part in raw.split(","))
            if origin
        )
    public = _browser_origin(os.getenv("APP_PUBLIC_URL", ""))
    if public and public not in configured:
        configured.append(public)
    if not configured:
        return list(_DEFAULT_CORS_ORIGINS)
    return configured


app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@dataclass
class GenerationJob:
    job_id: UUID
    user_id: UUID
    status: str
    detail: str | None = None
    course_id: UUID | None = None
    error: str | None = None
    questions: list[str] | None = None
    pending_answers: list[str] | None = None
    started_at: float = field(default_factory=time.monotonic)
    # Time spent in awaiting_input is excluded from the 15-minute agent clock.
    awaiting_elapsed: float = 0.0
    awaiting_since: float | None = None
    finished_at: float | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    worker_done: threading.Event = field(default_factory=threading.Event)
    input_ready: threading.Event = field(default_factory=threading.Event)


# One uvicorn process. A local page polls these; a restart drops them.
# Finished jobs expire after the TTL, and only the newest cap is kept.
# A timed-out build is asked to stop. It keeps the 409 until that worker exits.
_FINISHED_JOB_TTL_SECONDS = 30 * 60
_MAX_FINISHED_JOBS = 20
_ACTIVE_JOB_TIMEOUT_SECONDS = 15 * 60
# Abandoned clarifying waits get their own limit (agent clock is paused meanwhile).
_AWAITING_INPUT_TIMEOUT_SECONDS = 60 * 60
_ACTIVE_STATUSES = {"pending", "running", "awaiting_input"}
_TERMINAL_STATUSES = {"succeeded", "failed", "incomplete"}
_DETAIL_LIMIT = 2000
_ERROR_LIMIT = 500
_jobs: dict[UUID, GenerationJob] = {}
_jobs_lock = threading.Lock()


def _clip(text: str | None, limit: int) -> str | None:
    if not text:
        return None
    return text[:limit]


def _evict_finished_jobs() -> None:
    """Drop expired or overflow finished jobs. Caller holds _jobs_lock."""
    now = time.monotonic()
    expired = [
        job_id
        for job_id, job in _jobs.items()
        if job.finished_at is not None
        and now - job.finished_at >= _FINISHED_JOB_TTL_SECONDS
    ]
    for job_id in expired:
        del _jobs[job_id]

    finished = [
        job_id for job_id, job in _jobs.items() if job.status in _TERMINAL_STATUSES
    ]
    overflow = len(finished) - _MAX_FINISHED_JOBS
    if overflow <= 0:
        return
    finished.sort(key=lambda job_id: _jobs[job_id].finished_at or 0)
    for job_id in finished[:overflow]:
        del _jobs[job_id]


def _timeout_message() -> str:
    minutes = _ACTIVE_JOB_TIMEOUT_SECONDS // 60
    unit = "minute" if minutes == 1 else "minutes"
    return (
        f"Course generation timed out after {minutes} {unit} before it finished. "
        "Start a new build to try again."
    )


def _awaiting_timeout_message() -> str:
    minutes = _AWAITING_INPUT_TIMEOUT_SECONDS // 60
    unit = "minute" if minutes == 1 else "minutes"
    return (
        f"Waited too long for clarifying answers ({minutes} {unit}). "
        "Start a new build to try again."
    )


def _agent_elapsed(job: GenerationJob, now: float) -> float:
    """Wall time since start, minus time spent waiting on clarifying answers."""
    paused = job.awaiting_elapsed
    if job.awaiting_since is not None:
        paused += max(0.0, now - job.awaiting_since)
    return max(0.0, now - job.started_at - paused)


def _cancel_stale_jobs() -> None:
    """Ask timed-out workers to stop. Caller holds _jobs_lock.

    The job stays active until the worker notices and exits, so a new build
    cannot overlap it. Time spent in awaiting_input does not count toward the
    agent timeout; abandoned waits use a separate longer limit.
    """
    now = time.monotonic()
    for job in _jobs.values():
        if job.status not in _ACTIVE_STATUSES or job.cancel.is_set():
            continue
        if job.status == "awaiting_input" and job.awaiting_since is not None:
            if now - job.awaiting_since >= _AWAITING_INPUT_TIMEOUT_SECONDS:
                job.cancel.set()
                job.detail = "Stopping the build after waiting too long for answers."
                job.input_ready.set()
            continue
        if _agent_elapsed(job, now) < _ACTIVE_JOB_TIMEOUT_SECONDS:
            continue
        job.cancel.set()
        job.detail = "Stopping the build after the timeout."
        job.input_ready.set()


def _blocks_new_build(job: GenerationJob, user_id: UUID) -> bool:
    return job.user_id == user_id and not job.worker_done.is_set()


def _update_job(job_id: UUID, *, mark_done: bool = False, **fields) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        terminal = fields.get("status") in _TERMINAL_STATUSES
        # A cancel is in progress. Ignore progress writes, but keep the final status.
        if job.finished_at is None and (terminal or not job.cancel.is_set()):
            for key, value in fields.items():
                setattr(job, key, value)
            if job.status in _TERMINAL_STATUSES:
                job.finished_at = time.monotonic()
        if mark_done:
            job.worker_done.set()


def _job_should_stop(job_id: UUID) -> bool:
    with _jobs_lock:
        job = _jobs.get(job_id)
        return job is None or job.cancel.is_set()


def _fail_timed_out_job(
    job_id: UUID, course_id: str | None, summary: str | None
) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        waited_too_long = bool(
            job
            and (
                "waiting too long for answers" in (job.detail or "")
                or (
                    job.awaiting_since is not None
                    and time.monotonic() - job.awaiting_since
                    >= _AWAITING_INPUT_TIMEOUT_SECONDS
                )
            )
        )
        if job is not None and job.detail and job.detail.strip():
            detail = job.detail.strip()
        else:
            detail = "Stopping the build after the timeout."
    if summary and summary.strip():
        detail = summary.strip()
    error = _awaiting_timeout_message() if waited_too_long else _timeout_message()
    _update_job(
        job_id,
        status="failed",
        course_id=UUID(str(course_id)) if course_id else None,
        error=_clip(error, _ERROR_LIMIT),
        detail=_clip(detail, _DETAIL_LIMIT),
        mark_done=True,
    )


def _snapshot_job(job_id: UUID) -> GenerationJob | None:
    with _jobs_lock:
        _cancel_stale_jobs()
        _evict_finished_jobs()
        job = _jobs.get(job_id)
        if job is None:
            return None
        return replace(job)


def _job_response(job: GenerationJob) -> GenerateJobOut:
    course = None
    if job.course_id is not None:
        for row in get_courses(job.user_id):
            if str(row["id"]) == str(job.course_id):
                course = CourseOut.model_validate(row)
                break
    questions = (
        list(job.questions)
        if job.status == "awaiting_input" and job.questions
        else None
    )
    return GenerateJobOut(
        job_id=job.job_id,
        status=job.status,
        detail=job.detail,
        course_id=job.course_id,
        course=course,
        error=job.error,
        questions=questions,
    )


def _wait_for_clarifying_answers(job_id: UUID, questions: list[str]) -> list[str]:
    """Pause the worker until the client POSTs answers (or the job is cancelled)."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or job.cancel.is_set():
            raise AskCancelled()
        job.status = "awaiting_input"
        job.detail = "Waiting for your answers"
        job.questions = list(questions)
        job.pending_answers = None
        job.error = None
        job.awaiting_since = time.monotonic()
        job.input_ready.clear()
        ready = job.input_ready

    while True:
        ready.wait(timeout=0.5)
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is None or job.cancel.is_set():
                raise AskCancelled()
            if job.input_ready.is_set() and job.pending_answers is not None:
                answers = list(job.pending_answers)
                job.pending_answers = None
                job.input_ready.clear()
                if job.awaiting_since is not None:
                    job.awaiting_elapsed += max(
                        0.0, time.monotonic() - job.awaiting_since
                    )
                    job.awaiting_since = None
                if job.status == "awaiting_input":
                    job.status = "running"
                    job.detail = "Resuming course generation"
                    job.questions = None
                return answers
            ready = job.input_ready


def _run_generation_job(
    job_id: UUID, user_id: UUID, body: GenerateCourseRequest
) -> None:
    def on_progress(message: str) -> None:
        if _job_should_stop(job_id):
            return
        _update_job(
            job_id,
            status="running",
            detail=message,
            questions=None,
        )

    def on_ask(questions: list[str]) -> list[str]:
        return _wait_for_clarifying_answers(job_id, questions)

    def on_course_created(course_id: str) -> None:
        if _job_should_stop(job_id):
            return
        _update_job(job_id, course_id=UUID(str(course_id)))

    try:
        if _job_should_stop(job_id):
            _fail_timed_out_job(job_id, None, None)
            return
        _update_job(job_id, status="running", detail="Starting course generation")
        result = run_generation(
            user_id=user_id,
            goal=body.goal,
            level=body.level,
            time_available=body.time_available,
            timezone_name=body.timezone,
            on_progress=on_progress,
            on_course_created=on_course_created,
            should_stop=lambda: _job_should_stop(job_id),
            on_ask=on_ask,
        )
        if result.cancelled or _job_should_stop(job_id):
            _fail_timed_out_job(job_id, result.course_id, result.summary)
            return

        if result.course_id and not result.completed:
            message = (
                f"Generation hit the {MAX_ITERATIONS}-turn cap before the agent finished. "
                "The course was saved but may be missing weeks, assignments, or quizzes."
            )
            detail = f"{message}\n{result.summary}" if result.summary else message
            _update_job(
                job_id,
                status="incomplete",
                course_id=UUID(str(result.course_id)),
                detail=_clip(detail, _DETAIL_LIMIT),
                error=None,
                mark_done=True,
            )
            return

        if result.course_id:
            _update_job(
                job_id,
                status="succeeded",
                course_id=UUID(str(result.course_id)),
                detail=_clip(result.summary or "Course created", _DETAIL_LIMIT),
                error=None,
                mark_done=True,
            )
            return

        if result.completed:
            error = "The agent finished without creating a course"
        else:
            error = (
                f"Generation hit the {MAX_ITERATIONS}-turn cap before creating a course"
            )
        _update_job(
            job_id,
            status="failed",
            error=_clip(error, _ERROR_LIMIT),
            detail=_clip(result.summary, _DETAIL_LIMIT),
            mark_done=True,
        )
    except Exception as exc:
        logger.exception("Course generation failed for job %s", job_id)
        if _job_should_stop(job_id):
            _fail_timed_out_job(job_id, None, None)
            return
        _update_job(
            job_id,
            status="failed",
            error=_clip(str(exc) or "Course generation failed", _ERROR_LIMIT),
            mark_done=True,
        )
    finally:
        _update_job(job_id, mark_done=True)


def _admin_usernames() -> set[str]:
    raw = os.getenv("RYLAND_ADMIN_USERNAMES", "")
    return {part.strip().casefold() for part in raw.split(",") if part.strip()}


def _is_admin(user: User) -> bool:
    username = (user.username or "").strip().casefold()
    return bool(username) and username in _admin_usernames()


def _user_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username or "",
        email=user.email,
        email_verified=user.email_verified,
        is_admin=_is_admin(user),
    )


def _require_admin(user: Annotated[User, Depends(get_current_user)]) -> User:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


# AUTH
@app.post("/auth/signup", response_model=SignUpOut, status_code=201)
def sign_up(body: SignUpRequest, request: Request):
    enforce_auth_rate_limit(request, "signup")
    enforce_invite_code(body.invite_code)
    try:
        user_id = create_account(
            user_id=uuid4(),
            username=body.username,
            email=body.email,
            password_hash=hash_password(body.password.get_secret_value()),
        )
    except DuplicateUsernameError as exc:
        raise HTTPException(
            status_code=409, detail="That username is already taken"
        ) from exc
    except DuplicateEmailError as exc:
        raise HTTPException(
            status_code=409, detail="That email is already registered"
        ) from exc
    token = issue_verification_token(user_id)
    delivery = send_verification_email(body.email, verification_link(token))
    return SignUpOut(
        id=user_id,
        username=body.username,
        email=body.email,
        email_verified=False,
        delivery=delivery,
    )


@app.post("/auth/resend", response_model=SignUpOut)
def resend_verification(body: SignInRequest, request: Request):
    enforce_auth_rate_limit(request, "resend")
    user = get_user_by_username(body.username)
    password = body.password.get_secret_value()
    stored = user.password.get_secret_value() if user is not None else None
    if user is None or stored is None or not verify_password(password, stored):
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    if user.email_verified:
        raise HTTPException(status_code=400, detail="This account is already confirmed")
    if not user.username:
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    token = issue_verification_token(user.id)
    delivery = send_verification_email(user.email, verification_link(token))
    return SignUpOut(
        id=user.id,
        username=user.username,
        email=user.email,
        email_verified=False,
        delivery=delivery,
    )


@app.post("/auth/verify", response_model=VerifyEmailOut)
def verify_email(body: VerifyEmailRequest):
    if not confirm_email_token(body.token):
        raise HTTPException(
            status_code=400,
            detail="This verification link is invalid or has expired",
        )
    return VerifyEmailOut(email_verified=True)


@app.post("/auth/signin", response_model=SignInOut)
def sign_in(body: SignInRequest, request: Request):
    enforce_auth_rate_limit(request, "signin")
    user = get_user_by_username(body.username)
    password = body.password.get_secret_value()
    stored = user.password.get_secret_value() if user is not None else None
    if user is None or stored is None or not verify_password(password, stored):
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    if not is_password_hash(stored):
        update_user_password(user.id, hash_password(password))
    if not user.email_verified or not user.username:
        raise HTTPException(
            status_code=403, detail="Confirm your email before signing in"
        )
    restored = False
    if user.deleted_at is not None:
        if not account_within_restore_window(user.deleted_at):
            raise HTTPException(
                status_code=401,
                detail="This account can no longer be restored",
            )
        restore_account(user.id)
        restored = True
    token = start_session(user.id)
    return SignInOut(token=token, user=_user_out(user), restored=restored)


@app.post("/auth/signout", status_code=204)
def sign_out(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
):
    if credentials is not None and credentials.credentials:
        end_session(credentials.credentials)
    return Response(status_code=204)


@app.get("/auth/me", response_model=UserOut)
def read_me(user: Annotated[User, Depends(get_current_user)]):
    return _user_out(user)


@app.get("/admin/resources", response_model=list[PendingResourceOut])
def list_admin_resources(
    user: Annotated[User, Depends(_require_admin)],
    status: str = "pending",
):
    if status != "pending":
        raise HTTPException(
            status_code=400, detail="Only pending resources can be listed"
        )
    return list_pending_resources()


@app.post("/admin/resources/{resource_id}/approve")
def approve_resource(
    user: Annotated[User, Depends(_require_admin)],
    resource_id: UUID,
):
    if not set_pending_resource_status(str(resource_id), "approved"):
        raise HTTPException(status_code=404, detail="Pending resource not found")
    return {"id": str(resource_id), "status": "approved"}


@app.post("/admin/resources/{resource_id}/reject")
def reject_resource(
    user: Annotated[User, Depends(_require_admin)],
    resource_id: UUID,
):
    if not set_pending_resource_status(str(resource_id), "rejected"):
        raise HTTPException(status_code=404, detail="Pending resource not found")
    return {"id": str(resource_id), "status": "rejected"}


@app.delete("/auth/account", status_code=204)
def delete_account(
    user: Annotated[User, Depends(get_current_user)],
    body: DeleteAccountRequest,
):
    password = body.password.get_secret_value()
    stored = user.password.get_secret_value()
    if not stored or not verify_password(password, stored):
        raise HTTPException(status_code=401, detail="Incorrect password")
    soft_delete_account(user.id)
    return Response(status_code=204)


_FORGOT_PASSWORD_DETAIL = "If an account exists, we sent an email"


@app.post("/auth/forgot", response_model=ForgotPasswordOut)
def forgot_password(
    body: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    request: Request,
):
    enforce_auth_rate_limit(request, "forgot")
    user = get_user_by_email(body.email)
    if (
        user is not None
        and user.email_verified
        and user.username
        and (user.deleted_at is None or account_within_restore_window(user.deleted_at))
    ):
        token = issue_password_reset_token(user.id)
        if token is not None:
            background_tasks.add_task(
                send_password_reset_email,
                user.email,
                user.username,
                password_reset_link(token),
            )
    return ForgotPasswordOut(detail=_FORGOT_PASSWORD_DETAIL)


@app.post("/auth/reset", response_model=ResetPasswordOut)
def reset_password(body: ResetPasswordRequest, request: Request):
    enforce_auth_rate_limit(request, "reset")
    if not reset_password_with_token(body.token, body.password.get_secret_value()):
        raise HTTPException(
            status_code=400,
            detail="This reset link is invalid or has expired",
        )
    return ResetPasswordOut()


# COURSES
@app.get("/courses", response_model=list[CourseOut])
def list_courses(user: Annotated[User, Depends(get_current_user)]):
    return get_courses(user.id)


@app.post("/courses", status_code=201)
def add_course(
    user: Annotated[User, Depends(get_current_user)], course: RequestAddCourse
):
    course_id = uuid4()
    payload = course.model_dump()
    payload["start_date"] = payload.get("start_date") or date.today()
    payload["color"] = payload.get("color") or DEFAULT_COURSE_COLOR
    valid_course = Course(
        **payload,
        id=course_id,
        user_id=user.id,
    )

    try:
        course_id = add_course_to_db(course=valid_course)
    except InvalidCourseError:
        logger.exception("Constraint violation creating course")
        raise HTTPException(status_code=422, detail="Invalid course data")
    return {"id": course_id}


@app.patch("/courses/{course_id}", response_model=CourseOut)
def patch_course(
    user: Annotated[User, Depends(get_current_user)],
    course_id: UUID,
    body: RequestPatchCourse,
):
    get_owned_course(course_id, user.id)
    updated = update_course_color(course_id, user.id, body.color)
    if updated is None:
        raise HTTPException(status_code=404, detail="Course not found")
    return updated


@app.delete("/courses/{course_id}", status_code=204)
def delete_course(
    user: Annotated[User, Depends(get_current_user)],
    course_id: UUID,
):
    get_owned_course(course_id, user.id)
    with _jobs_lock:
        for job in _jobs.values():
            if job.course_id == course_id and not job.worker_done.is_set():
                raise HTTPException(
                    status_code=409,
                    detail="Course is still being generated and cannot be deleted yet",
                )
    if not delete_course_from_db(course_id, user.id):
        raise HTTPException(status_code=404, detail="Course not found")
    return Response(status_code=204)


@app.post("/courses/generate", status_code=202, response_model=GenerateJobOut)
def start_course_generation(
    user: Annotated[User, Depends(get_current_user)],
    body: GenerateCourseRequest,
    response: Response,
):
    job = GenerationJob(
        job_id=uuid4(),
        user_id=user.id,
        status="pending",
        detail="Queued",
        started_at=time.monotonic(),
    )
    with _jobs_lock:
        _cancel_stale_jobs()
        _evict_finished_jobs()
        active = next(
            (
                existing
                for existing in _jobs.values()
                if _blocks_new_build(existing, user.id)
            ),
            None,
        )
        if active is not None:
            raise HTTPException(
                status_code=409,
                detail=f"A course build is already in progress: {active.job_id}",
            )
        # One count per generation request. Later model turns share that count.
        try:
            reserve_daily_llm_call(user.id)
        except DailyLlmLimitReached as exc:
            raise HTTPException(status_code=429, detail=DAILY_LLM_LIMIT_DETAIL) from exc
        _jobs[job.job_id] = job
        snapshot = replace(job)
    response.headers["Location"] = f"/courses/generate/{job.job_id}"
    threading.Thread(
        target=_run_generation_job,
        args=(job.job_id, user.id, body),
        name=f"generate-{job.job_id}",
        daemon=True,
    ).start()
    return _job_response(snapshot)


@app.get("/courses/generate/{job_id}", response_model=GenerateJobOut)
def get_course_generation(
    user: Annotated[User, Depends(get_current_user)],
    job_id: UUID,
):
    job = _snapshot_job(job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(status_code=404, detail="Generation job not found")
    return _job_response(job)


@app.post(
    "/courses/generate/{job_id}/answers",
    response_model=GenerateJobOut,
)
def submit_generation_answers(
    user: Annotated[User, Depends(get_current_user)],
    job_id: UUID,
    body: GenerateAnswersRequest,
):
    with _jobs_lock:
        _cancel_stale_jobs()
        _evict_finished_jobs()
        job = _jobs.get(job_id)
        if job is None or job.user_id != user.id:
            raise HTTPException(status_code=404, detail="Generation job not found")
        if job.status != "awaiting_input" or not job.questions:
            raise HTTPException(
                status_code=409,
                detail="This build is not waiting for clarifying answers",
            )
        if len(body.answers) != len(job.questions):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Expected {len(job.questions)} answers, "
                    f"got {len(body.answers)}"
                ),
            )
        job.pending_answers = list(body.answers)
        # Flip off awaiting_input immediately so polls hide the clarifying box.
        if job.awaiting_since is not None:
            job.awaiting_elapsed += max(0.0, time.monotonic() - job.awaiting_since)
            job.awaiting_since = None
        job.status = "running"
        job.detail = "Resuming course generation"
        job.questions = None
        job.input_ready.set()
        snapshot = replace(job)
    return _job_response(snapshot)


# CALENDAR
@app.get("/calendar/weeks", response_model=list[CalendarWeekOut])
def list_calendar_weeks(
    user: Annotated[User, Depends(get_current_user)],
    timezone: Annotated[
        str,
        Query(
            description="IANA timezone used to bucket due dates into calendar weeks",
        ),
    ] = "UTC",
):
    """Assignments across all courses, grouped by ISO week of due_date."""
    try:
        display_tz = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(
            status_code=422,
            detail="timezone must be an IANA timezone name, for example America/New_York",
        )
    return get_calendar_weeks(user.id, tz=display_tz)


# WEEKS
@app.get("/courses/{course_id}/weeks", response_model=list[WeekOut])
def list_weeks(user: Annotated[User, Depends(get_current_user)], course_id: UUID):
    if not get_owned_course(course_id, user.id):
        raise HTTPException(401, "Access denied to course")
    return get_weeks(course_id=course_id)


@app.get(
    "/courses/{course_id}/resources",
    response_model=list[CourseResourceWeekOut],
)
def list_course_resources(
    user: Annotated[User, Depends(get_current_user)],
    course_id: UUID,
    background_tasks: BackgroundTasks,
):
    get_owned_course(course_id, user.id)
    background_tasks.add_task(recheck_stale_course_resources, course_id)
    return resources_for_course(course_id)


@app.post("/courses/{course_id}/weeks", status_code=201)
def add_week(
    user: Annotated[User, Depends(get_current_user)],
    course_id: UUID,
    week: RequestAddWeek,
):
    if not get_owned_course(course_id=course_id, user_id=user.id):
        raise HTTPException(401, "Access denied to course")
    week_id = uuid4()
    valid_week = Week(
        **week.model_dump(),
        id=week_id,
        course_id=course_id,
    )
    try:
        week_id = add_week_to_db(week=valid_week)
    except DuplicateWeekError:
        logger.exception("Duplicate week constrain violation creating week")
        raise HTTPException(status_code=409, detail="Week already exists")
    except InvalidWeekError:
        logger.exception("Constraint violation creating week")
        raise HTTPException(status_code=422, detail="Invalid week data")
    return {"id": week_id}


# ASSIGNMENTS
@app.get("/weeks/{week_id}/assignments", response_model=list[AssignmentOut])
def list_assignments(user: Annotated[User, Depends(get_current_user)], week_id: UUID):
    if not get_owned_week(week_id=week_id, user_id=user.id):
        raise HTTPException(401, "Access denied to week")
    return get_assignments(week_id=week_id)


@app.post("/weeks/{week_id}/assignments", status_code=201)
def add_assignment(
    user: Annotated[User, Depends(get_current_user)],
    week_id: UUID,
    assignment: RequestAddAssignment,
):
    if not get_owned_week(week_id=week_id, user_id=user.id):
        raise HTTPException(401, "Access denied to week")
    schedule = get_week_schedule_context(week_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail="Week not found")
    assignment_id = uuid4()
    due_date = due_datetime_for_assignment(
        schedule["start_date"],
        schedule["week_number"],
        assignment.type,
        assignment.due_date,
    )
    valid_assignment = Assignment(
        id=assignment_id,
        week_id=week_id,
        type=assignment.type,
        name=assignment.name,
        description=assignment.description,
        rubric=assignment.rubric,
        due_date=due_date,
    )
    try:
        assignment_id = add_assignment_to_db(assignment=valid_assignment)
    except InvalidAssignmentError:
        logger.exception("Constraint violation creating assignment")
        raise HTTPException(status_code=422, detail="Invalid assignment data")
    return {"id": assignment_id}


# ASSIGNMENTS (by id)
@app.get("/assignments/{assignment_id}", response_model=AssignmentDetailOut)
def get_assignment(
    user: Annotated[User, Depends(get_current_user)],
    assignment_id: UUID,
    background_tasks: BackgroundTasks,
):
    detail = get_assignment_detail(assignment_id=assignment_id, user_id=user.id)
    background_tasks.add_task(recheck_stale_assignment_resources, assignment_id)
    return detail


# SUBMISSIONS
@app.post(
    "/assignments/{assignment_id}/submissions",
    status_code=201,
    response_model=Submission,
)
def add_submission(
    user: Annotated[User, Depends(get_current_user)],
    assignment_id: UUID,
    body: RequestAddSubmission,
):
    get_owned_assignment(assignment_id=assignment_id, user_id=user.id)
    submission = Submission(
        id=uuid4(),
        assignment_id=assignment_id,
        submission_time=datetime.now(UTC),
        content={"text": body.text},
        grade=None,
    )
    try:
        add_submission_to_db(submission)
    except InvalidSubmissionError:
        logger.exception("Constraint violation creating submission")
        raise HTTPException(status_code=422, detail="Invalid submission data")
    return submission


@app.get(
    "/assignments/{assignment_id}/submissions",
    response_model=list[Submission],
)
def list_submissions(
    user: Annotated[User, Depends(get_current_user)],
    assignment_id: UUID,
):
    get_owned_assignment(assignment_id=assignment_id, user_id=user.id)
    return get_submissions(assignment_id)


# QUIZZES
@app.get("/assignments/{assignment_id}/quiz", response_model=PublicQuizOut)
def list_quiz(user: Annotated[User, Depends(get_current_user)], assignment_id: UUID):
    if not get_owned_assignment(assignment_id=assignment_id, user_id=user.id):
        raise HTTPException(401, "Access denied to assignment")
    return get_quiz(assignment_id=assignment_id)


@app.post("/assignments/{assignment_id}/quiz", status_code=201)
def add_quiz(
    user: Annotated[User, Depends(get_current_user)],
    assignment_id: UUID,
    quiz: RequestAddQuiz,
):
    if not get_owned_assignment(assignment_id=assignment_id, user_id=user.id):
        raise HTTPException(401, "Access denied to assignment")
    quiz_id = uuid4()
    valid_quiz = Quiz(
        **quiz.model_dump(),
        id=quiz_id,
        assignment_id=assignment_id,
    )
    try:
        quiz_id = add_quiz_to_db(quiz=valid_quiz)
    except InvalidQuizError:
        logger.exception("Constraint violation creating quiz")
        raise HTTPException(status_code=422, detail="Invalid quiz data")
    return {"id": quiz_id}

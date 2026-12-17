import pytest

from backend.auth import get_current_user
from backend.db import get_user_by_id
from backend.endpoints import app
from backend.rate_limit import reset_auth_rate_limits

SEEDED_USER_ID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def clear_cost_guard_env(monkeypatch):
    """Keep invite and daily-cap env from a developer .env out of the suite."""
    monkeypatch.delenv("RYLAND_INVITE_CODE", raising=False)
    monkeypatch.delenv("RYLAND_DAILY_GENERATIONS_PER_USER", raising=False)
    monkeypatch.delenv("RYLAND_DAILY_GENERATIONS_TOTAL", raising=False)


@pytest.fixture(autouse=True)
def isolate_auth_rate_limit(monkeypatch):
    """Drop developer rate-limit settings and counters between tests."""
    monkeypatch.delenv("AUTH_RATE_LIMIT", raising=False)
    monkeypatch.delenv("AUTH_RATE_WINDOW_SECONDS", raising=False)
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    reset_auth_rate_limits()
    yield
    reset_auth_rate_limits()


@pytest.fixture(autouse=True)
def act_as_seed_user():
    """Keep existing API tests on the seeded user without a session token.

    Auth tests depend on this fixture and then remove the override.
    """

    def _user():
        return get_user_by_id(SEEDED_USER_ID)

    app.dependency_overrides[get_current_user] = _user
    yield
    app.dependency_overrides.pop(get_current_user, None)

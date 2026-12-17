"""Brevo HTTPS mail. No network: httpx.post is mocked."""

import html
import logging

import httpx
import pytest

from backend.mail import send_password_reset_email, send_verification_email

_API_KEY = "xkeysib-test-secret"
_VERIFY_URL = "http://localhost:5173/verify-email?token=abc"
_RESET_URL = "http://localhost:5173/reset-password?token=abc"


class _Response:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


def _smtp_must_not_run(*args, **kwargs):
    raise AssertionError("SMTP used")


@pytest.fixture
def brevo_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BREVO_API_KEY", _API_KEY)
    monkeypatch.setenv("SMTP_FROM", "verified@example.com")
    monkeypatch.setenv("SMTP_USER", "other@example.com")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr("backend.mail._smtp_send", _smtp_must_not_run)


def test_brevo_request_uses_transactional_api(brevo_env, monkeypatch):
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        captured["timeout"] = timeout
        return _Response(201, '{"messageId":"<id@brevo>"}')

    monkeypatch.setattr("backend.mail.httpx.post", fake_post)

    result = send_verification_email("Ada@Example.com", _VERIFY_URL)

    assert result == "sent"
    assert captured["url"] == "https://api.brevo.com/v3/smtp/email"
    assert captured["headers"]["api-key"] == _API_KEY
    assert captured["headers"]["accept"] == "application/json"
    assert captured["headers"]["content-type"] == "application/json"
    assert captured["timeout"] == 10.0
    assert captured["json"]["sender"] == {
        "email": "verified@example.com",
        "name": "Ryland",
    }
    assert captured["json"]["to"] == [{"email": "Ada@Example.com"}]
    assert captured["json"]["subject"] == "Verify your Ryland account"
    assert _VERIFY_URL in captured["json"]["textContent"]
    assert captured["json"]["htmlContent"] == html.escape(
        captured["json"]["textContent"]
    ).replace("\n", "<br>")


def test_brevo_errors_are_logged_without_the_api_key(
    brevo_env, monkeypatch, caplog, capsys
):
    def reject(url, headers=None, json=None, timeout=None):
        return _Response(401, f'{{"message":"bad {_API_KEY}"}}')

    monkeypatch.setattr("backend.mail.httpx.post", reject)
    caplog.set_level(logging.ERROR, logger="backend.mail")

    result = send_verification_email("ada@example.com", _VERIFY_URL)

    assert result == "logged"
    assert _API_KEY not in caplog.text
    assert "[redacted]" in caplog.text
    assert "HTTP 401" in caplog.text
    assert _VERIFY_URL in capsys.readouterr().out

    def offline(url, headers=None, json=None, timeout=None):
        raise httpx.ConnectError(_API_KEY)

    monkeypatch.setattr("backend.mail.httpx.post", offline)
    caplog.clear()

    result = send_password_reset_email("ada@example.com", "ada", _RESET_URL)

    assert result == "logged"
    assert _API_KEY not in caplog.text
    assert "[redacted]" in caplog.text
    assert _RESET_URL not in capsys.readouterr().out

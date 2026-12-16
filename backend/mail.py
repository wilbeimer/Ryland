import html
import logging
import os
import smtplib
from email.message import EmailMessage
from typing import Literal

import httpx

logger = logging.getLogger(__name__)

_BREVO_EMAIL_URL = "https://api.brevo.com/v3/smtp/email"
_BREVO_TIMEOUT_SECONDS = 10.0
_BREVO_SENDER_NAME = "Ryland"
_BREVO_ERROR_BODY_LIMIT = 300


def send_verification_email(
    to_email: str, verify_url: str
) -> Literal["sent", "logged"]:
    """Email a verification link.

    Uses Brevo when ``BREVO_API_KEY`` is set, otherwise SMTP when
    ``SMTP_HOST`` is set. Returns ``sent`` when the message is accepted.
    When neither provider is configured, or the send fails, the link is
    printed to the console and this returns ``logged``. A Brevo key with
    no From address is logged without the link and returns ``logged``.
    """
    body = (
        "Confirm your Ryland account by opening this link:\n\n"
        f"{verify_url}\n\n"
        "This link expires in 24 hours. "
        "If you did not create an account, you can ignore this email.\n"
    )
    return _deliver(
        to_email,
        "Verify your Ryland account",
        body,
        unconfigured_line=f"Ryland verification link for {to_email}: {verify_url}",
        log_line_on_failure=True,
    )


def send_password_reset_email(
    to_email: str, username: str, reset_url: str
) -> Literal["sent", "logged"]:
    """Email a password reset link.

    The message includes the account username. The link is printed only when
    mail is not configured. A configured provider that fails to send is logged
    without the link.
    """
    body = (
        f"Your Ryland username is {username}.\n\n"
        "Reset your password by opening this link:\n\n"
        f"{reset_url}\n\n"
        "This link expires in 1 hour. "
        "If you did not ask to reset your password, you can ignore this email.\n"
    )
    return _deliver(
        to_email,
        "Reset your Ryland password",
        body,
        unconfigured_line=(
            f"Ryland password reset for {to_email} (username {username}): {reset_url}"
        ),
        log_line_on_failure=False,
    )


def _deliver(
    to_email: str,
    subject: str,
    body: str,
    *,
    unconfigured_line: str,
    log_line_on_failure: bool,
) -> Literal["sent", "logged"]:
    sender = _sender_address()
    api_key = os.getenv("BREVO_API_KEY", "").strip()
    if api_key:
        if not sender:
            logger.error(
                "BREVO_API_KEY is set but SMTP_FROM and SMTP_USER are empty; "
                "mail not sent to %s",
                to_email,
            )
            return "logged"
        try:
            _brevo_send(api_key, sender, to_email, subject, body)
        except _DeliveryError as exc:
            logger.error("Brevo send failed for %s: %s", to_email, exc)
            if log_line_on_failure:
                _log_line(unconfigured_line)
            return "logged"
        return "sent"

    host = os.getenv("SMTP_HOST", "").strip()
    if not host or not sender:
        _log_line(unconfigured_line)
        return "logged"

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = to_email
    message.set_content(body)
    try:
        _smtp_send(host, _smtp_port(), sender, message)
    except Exception:
        logger.exception("SMTP send failed for %s", to_email)
        if log_line_on_failure:
            _log_line(unconfigured_line)
        return "logged"
    return "sent"


class _DeliveryError(Exception):
    """A Brevo send failed. The message is safe to log."""


def _brevo_send(
    api_key: str, sender: str, to_email: str, subject: str, body: str
) -> None:
    try:
        response = httpx.post(
            _BREVO_EMAIL_URL,
            headers={
                "api-key": api_key,
                "accept": "application/json",
                "content-type": "application/json",
            },
            json={
                "sender": {"email": sender, "name": _BREVO_SENDER_NAME},
                "to": [{"email": to_email}],
                "subject": subject,
                "textContent": body,
                "htmlContent": html.escape(body).replace("\n", "<br>"),
            },
            timeout=_BREVO_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise _DeliveryError(_redact(str(exc), api_key)) from None
    if 200 <= response.status_code < 300:
        return
    snippet = " ".join(_redact(response.text, api_key).split())
    raise _DeliveryError(
        f"HTTP {response.status_code}: {snippet[:_BREVO_ERROR_BODY_LIMIT]}"
    )


def _redact(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[redacted]")
    return text


def _sender_address() -> str:
    return os.getenv("SMTP_FROM", "").strip() or os.getenv("SMTP_USER", "").strip()


def _log_line(line: str) -> None:
    # Printed, not only logged: uvicorn's default config does not always
    # show this module's logger, and local dev needs the link on the console.
    print(line, flush=True)


def _smtp_port() -> int:
    raw = os.getenv("SMTP_PORT", "587").strip() or "587"
    try:
        return int(raw)
    except ValueError:
        return 587


def _smtp_send(host: str, port: int, sender: str, message: EmailMessage) -> None:
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
            if user and password:
                smtp.login(user, password)
            smtp.send_message(message)
        return
    with smtplib.SMTP(host, port, timeout=30) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        if user and password:
            smtp.login(user, password)
        smtp.send_message(message, from_addr=sender)

"""Email adapter. Dev/test default: log the token; production: set EMAIL_SMTP_URL."""

from __future__ import annotations

import logging

from src.core.config import get_settings

logger = logging.getLogger("vasoolkaro.email")


def send_credentials_email(email: str, password: str | None, *, temporary: bool = False) -> None:
    """Send initial/temporary account credentials. Never logs or returns the secret."""
    if not password:
        return
    settings = get_settings()
    if not settings.email_smtp_url:
        logger.info("account credentials generated for %s (no SMTP configured; credentials not logged)", email)
        return
    import smtplib  # noqa: PLC0415
    from email.message import EmailMessage  # noqa: PLC0415
    from urllib.parse import urlparse  # noqa: PLC0415

    parsed = urlparse(settings.email_smtp_url)
    msg = EmailMessage()
    msg["From"] = settings.email_from
    msg["To"] = email
    msg["Subject"] = "Your VasoolKaro account credentials"
    kind = "temporary password (you must change it at next sign-in)" if temporary else "initial password"
    msg.set_content(f"Your VasoolKaro account has been created. {kind}:\n\n{password}\n")
    with smtplib.SMTP(parsed.hostname or "localhost", parsed.port or 587) as smtp:
        if parsed.scheme == "smtps":
            smtp.starttls()
        user = parsed.username
        pwd = parsed.password
        if user and pwd:
            smtp.login(user, pwd)
        smtp.send_message(msg)


def send_recovery_email(email: str, raw_token: str | None) -> None:
    settings = get_settings()
    if raw_token is None:
        return
    if not settings.email_smtp_url:
        # Dev/test adapter: never expose the token through the API or logs.
        logger.info("password recovery requested for %s (no SMTP configured; token not logged)", email)
        return
    # Production SMTP adapter (clean interface; configure EMAIL_SMTP_URL).
    import smtplib  # noqa: PLC0415
    from email.message import EmailMessage  # noqa: PLC0415
    from urllib.parse import urlparse  # noqa: PLC0415

    parsed = urlparse(settings.email_smtp_url)
    msg = EmailMessage()
    msg["From"] = settings.email_from
    msg["To"] = email
    msg["Subject"] = "Reset your VasoolKaro password"
    msg.set_content(f"Use this one-time token to reset your password (valid 1 hour):\n\n{raw_token}\n")
    with smtplib.SMTP(parsed.hostname or "localhost", parsed.port or 587) as smtp:
        if parsed.scheme == "smtps":
            smtp.starttls()
        user = parsed.username
        pwd = parsed.password
        if user and pwd:
            smtp.login(user, pwd)
        smtp.send_message(msg)

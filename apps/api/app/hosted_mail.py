"""Transactional mail for hosted sign-up, sent only through explicitly configured SMTP."""
from __future__ import annotations

from email.message import EmailMessage
import smtplib
import ssl
from typing import Protocol

from app.core.config import Settings


class HostedMailer(Protocol):
    def send_verification_code(self, *, email: str, code: str, ttl_minutes: int) -> None: ...


def verification_message(
    *, sender: str, recipient: str, code: str, ttl_minutes: int, app_name: str
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = f"{app_name} 注册验证码"
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(
        "你好，\n\n"
        f"你正在注册 {app_name}，验证码是：\n\n"
        f"    {code}\n\n"
        f"验证码 {ttl_minutes} 分钟内有效，只能使用一次。请不要把它告诉任何人。\n"
        "如果这不是你本人的操作，忽略这封邮件即可，不会有账号被创建。\n\n"
        f"Your {app_name} verification code is {code}. "
        f"It expires in {ttl_minutes} minutes and can be used once.\n",
        cte="base64",
    )
    return message


class SmtpMailer:
    def __init__(self, settings: Settings) -> None:
        self._host = settings.smtp_host.strip()
        self._port = settings.smtp_port
        self._security = settings.smtp_security
        self._username = settings.smtp_username.strip()
        self._password = settings.smtp_password
        self._sender = settings.smtp_from.strip()
        self._timeout = settings.smtp_timeout_seconds
        self._app_name = settings.app_name

    def send_verification_code(self, *, email: str, code: str, ttl_minutes: int) -> None:
        message = verification_message(
            sender=self._sender,
            recipient=email,
            code=code,
            ttl_minutes=ttl_minutes,
            app_name=self._app_name,
        )
        if self._security == "ssl":
            client = smtplib.SMTP_SSL(
                self._host, self._port, timeout=self._timeout, context=ssl.create_default_context()
            )
        else:
            client = smtplib.SMTP(self._host, self._port, timeout=self._timeout)
        with client:
            if self._security == "starttls":
                client.starttls(context=ssl.create_default_context())
            if self._username:
                client.login(self._username, self._password)
            client.send_message(message)


def build_mailer(settings: Settings) -> HostedMailer | None:
    """Return the sign-up mailer, or None when hosted registration is not configured."""
    if not (settings.hosted_enabled and settings.hosted_registration_enabled):
        return None
    if settings.hosted_registration_method != 'email_code' or not settings.smtp_host.strip() or not settings.smtp_from.strip():
        return None
    return SmtpMailer(settings)

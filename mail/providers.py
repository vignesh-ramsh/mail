"""mail.providers — pluggable delivery backends.

One `Provider` protocol + a registry keyed by `MailAccount.provider`.
Only "smtp" ships today, deliberately — the registry/protocol IS the
"multi-provider support" feature; a second provider is "write the
class, register it, add the SELECT option on MailAccount.provider",
never a redesign.

`Message`/`Attachment` are the provider-agnostic envelope every
provider's `send()` takes — built once by `mail._delivery.deliver_email`
with real attachment bytes already resolved (never crosses a queue
itself, see `_delivery.py`'s own docstring)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate
from typing import Protocol

import aiosmtplib

from ._accounts import DEFAULT_HOST, DEFAULT_PORT

logger = logging.getLogger("mail")


@dataclass
class Attachment:
    filename: str
    content: bytes
    mimetype: str | None = None


@dataclass
class Message:
    to: list[str]
    subject: str
    text_body: str
    html_body: str | None = None
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    message_id: str | None = None  # the same at every try, so that a mail server can tell a repeat
    recipients: list[str] | None = None  # who gets it this time; None: everybody in to, cc and bcc


class TemporaryFailure(Exception):
    """The email was not sent, but the same email may well be accepted later. Any other error is final."""


class Provider(Protocol):
    """`send()` gives the addresses that were refused for now while others got the email: only they are tried again.
    It raises TemporaryFailure when nobody got it and it is worth another try."""

    async def send(
        self,
        message: Message,
        *,
        from_email: str,
        from_name: str | None,
        config: dict,
        credential: str | None,
    ) -> list[str]: ...


class SMTPProvider:
    async def send(
        self,
        message: Message,
        *,
        from_email: str,
        from_name: str | None,
        config: dict,
        credential: str | None,
    ) -> list[str]:
        email_msg = EmailMessage()
        email_msg["Date"] = formatdate()
        if message.message_id:
            email_msg["Message-ID"] = message.message_id
        email_msg["Subject"] = message.subject
        email_msg["From"] = f"{from_name} <{from_email}>" if from_name else from_email
        email_msg["To"] = ", ".join(message.to)
        if message.cc:
            email_msg["Cc"] = ", ".join(message.cc)
        # Bcc deliberately gets no header at all (that's the whole point of
        # "blind") — those addresses only ever reach the SMTP envelope, via
        # `recipients=` below, never the message itself.
        email_msg.set_content(message.text_body)
        if message.html_body:
            email_msg.add_alternative(message.html_body, subtype="html")
        for att in message.attachments:
            mimetype = att.mimetype or "application/octet-stream"
            maintype, _, subtype = mimetype.partition("/")
            email_msg.add_attachment(
                att.content,
                maintype=maintype,
                subtype=subtype or "octet-stream",
                filename=att.filename,
            )

        recipients = message.recipients
        if recipients is None:
            recipients = [*message.to, *message.cc, *message.bcc]
        host, port = config.get("host", DEFAULT_HOST), int(config.get("port", DEFAULT_PORT))
        use_tls = config.get("use_tls", False)
        try:
            refused, _answer = await aiosmtplib.send(
                email_msg,
                sender=from_email,
                recipients=recipients,
                hostname=host,
                port=port,
                username=config.get("username"),
                password=credential,
                start_tls=config.get("starttls", not use_tls),  # a connection is encrypted in one of the two ways
                use_tls=use_tls,
            )
        except Exception as exc:
            if _is_temporary(exc):
                raise TemporaryFailure(f"{host}:{port} did not take the email: {type(exc).__name__}: {exc}") from exc
            raise
        for address, answer in refused.items():
            logger.log(
                logging.WARNING if answer.code < 500 else logging.ERROR, f"{host}:{port} refused {address}: {answer.code} {answer.message}"
            )
        return [address for address, answer in refused.items() if answer.code < 500]


def _is_temporary(exc: Exception) -> bool:
    """A mail server answers 4xx for "not now" (busy, a new sender it wants to see twice) and 5xx for "never" (no such
    mailbox, a wrong password). No answer at all, or a lost connection, may be different next time."""
    if isinstance(exc, aiosmtplib.SMTPRecipientsRefused):
        return any(one.code < 500 for one in exc.recipients)
    if isinstance(exc, aiosmtplib.SMTPResponseException):
        return exc.code < 500
    return isinstance(exc, (ConnectionError, TimeoutError))


PROVIDERS: dict[str, Provider] = {"smtp": SMTPProvider()}

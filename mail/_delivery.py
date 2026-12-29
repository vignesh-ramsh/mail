"""mail._delivery — the ad hoc background function `arc.mail.send()`
hands to `arc.relay.enqueue()` (docs/arc.MD §3.15's ad hoc dispatch
path: no `@arc.relay.task` decorator, no `tasks/` directory convention
— those are for work known ahead of time, and this needs a live
account row plus real network I/O). Deliberately outside api/hooks/
tasks/: nothing scans this module, nothing calls `deliver_email`
directly except `enqueue()` itself (durably via a `lineup` worker, or
in-process as the fallback when `lineup` isn't installed) — and per
`lineup.check_resolvable()`'s requirement, it must stay a plain,
module-level, re-importable function: no lambda, no closure, no method.

Only file METADATA (`filename`/`source`/`mimetype`) crosses the queue
for an attachment — never raw bytes, so a large attachment never
bloats the Redis payload `enqueue()` carries. This is the one place
that resolves real content, exactly once, right before sending: a
local path is read off disk, a URL is fetched over HTTP. The ACCOUNT
row is re-fetched here (by name only), so a credential rotated between
enqueue and delivery is picked up automatically. Template CONTENT, by
contrast, is rendered at send()-call time (mail/__init__._render) and
crosses the queue as finished subject/body strings — a template edit
takes effect from the next send() call onward, not retroactively for
jobs already sitting in the queue.
"""

from __future__ import annotations

import arc

from . import _accounts, _attachments
from .providers import PROVIDERS, Message, TemporaryFailure

#: How many seconds to wait before each further try of an email the mail server did not take for now. The last one is
#: a good hour after the first.
PAUSES = (60, 300, 900, 3600)

# The queue every outgoing email is enqueued on. A named constant (rather
# than the literal at each enqueue() call) because mail's register() must
# declare THIS SAME queue to relay: mail only ever reaches it through an ad
# hoc arc.relay.enqueue(..., queue=MAIL_QUEUE), which a freshly booted
# worker would otherwise never learn exists — see
# BackgroundJobsMixin.declare_queue's own docstring for the failure it
# prevents. One constant means the declaration and the enqueue can't drift.
MAIL_QUEUE = "mail"


class MailDeliveryError(RuntimeError):
    pass


async def deliver_email(
    account_name: str,
    to: list[str],
    cc: list[str],
    bcc: list[str],
    subject: str,
    text_body: str,
    html_body: str | None,
    attachments: list[dict],
    *,
    message_id: str | None = None,
    recipients: list[str] | None = None,
    retry: bool = True,
) -> None:
    """Sends one email. When the mail server can't take it now, the job runs again after each of PAUSES (`retry`);
    an error that would come back every time, such as a wrong password, fails it at once.

    `recipients`: only these get it, out of to, cc and bcc; the others already have it."""
    account = await _accounts.find(account_name)  # in memory (mail._accounts), not a query per email
    if account is None:
        raise MailDeliveryError(f"mail account '{account_name}' no longer exists")
    if not account["enabled"]:
        raise MailDeliveryError(f"mail account '{account_name}' is disabled")

    provider = PROVIDERS.get(account["provider"])
    if provider is None:
        raise MailDeliveryError(
            f"mail account '{account_name}' has unknown provider '{account['provider']}'"
        )

    credential = None
    if account.get("secret_ref"):
        if not _accounts.usable_secret(account["secret_ref"]):  # written before the rule, or with SQL typed by hand
            raise MailDeliveryError(
                f"mail account '{account_name}' names the secret {account['secret_ref']!r}: it must start with "
                f"{_accounts.SECRET_PREFIX}"
            )
        credential = arc.settings.get(account["secret_ref"], reveal=True)

    try:
        resolved_attachments = [await _attachments.load(meta) for meta in attachments]
    except (arc.http.Unreachable, arc.http.TimedOut) as exc:
        if not retry:
            raise
        raise arc.relay.RetryLater(f"an attachment could not be fetched: {exc}", after=PAUSES) from exc

    message = Message(
        to=to,
        cc=cc,
        bcc=bcc,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        attachments=resolved_attachments,
        message_id=message_id,
        recipients=recipients,
    )
    try:
        refused_for_now = await provider.send(
            message,
            from_email=account["from_email"],
            from_name=account.get("from_name"),
            config=account.get("config") or {},
            credential=credential,
        )
    except TemporaryFailure as exc:
        if not retry:
            raise
        raise arc.relay.RetryLater(str(exc), after=PAUSES) from exc
    if refused_for_now and retry:
        # A job of its own: this one would send it to everybody again. Each such job is for fewer people, so it ends.
        arc.relay.enqueue(
            deliver_email, account_name, to, cc, bcc, subject, text_body, html_body, attachments,
            message_id=message_id, recipients=refused_for_now, queue=MAIL_QUEUE, forget_args=True,
        )  # fmt: skip

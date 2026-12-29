"""mail — ARC business plugin: multi-account, multi-provider email
delivery, with optional Jinja2-templated content, to/cc/bcc, and
metadata-only (never inline-bytes) attachments.

`MailAccount` and `MailTemplate` (mail/schemas/) are ordinary declared
schemas — both are already full CRUD in the generic Data Browser
(docs/arc.MD §3.14), so this plugin has no bespoke account/template
management API at all. `MailAccount.secret_ref` only names a settings
key, never a credential value: the actual value is set from the command
line with `arc settings set <key> <value> --secret` (`arc.settings`, §3.5;
the admin console does not handle secrets) —
mail never stores a credential itself, reusing the one encrypted store
the project already has rather than inventing a second one.

Delivery is queued through `arc.relay.enqueue()` (§3.15/§3.11) —
durable via `lineup` when installed, an honest in-process fallback
otherwise; this plugin needed no fallback logic of its own for that,
`enqueue()` already solved it. See `mail._delivery` for the actual
send-time worker function and `mail.providers` for the pluggable
delivery backends.
"""

from __future__ import annotations

from email.utils import make_msgid
from pathlib import Path
from typing import Any

import arc
import jinja2
from jinja2.sandbox import SandboxedEnvironment

from . import _accounts, _attachments
from ._attachments import AttachmentRefused  # noqa: F401 - what send() raises
from ._delivery import MAIL_QUEUE, deliver_email

CAPABILITY = "mail"

# SandboxedEnvironment, not a plain jinja2.Environment: `row["subject"]`/
# `row["text_body"]`/`row["html_body"]` below come straight out of the
# `mailtemplate` table — an ordinary declared schema with full CRUD in the
# generic Data Browser (this module's own docstring), i.e. editable by
# anyone with Superuser, not trusted source the way a template file on
# disk would be. A plain Environment lets template syntax reach through
# attribute access into `__globals__` (the textbook `{{
# cycler.__init__.__globals__.os.popen(...) }}` SSTI payload) — the
# sandbox blocks exactly that, at the cost of nothing a legitimate
# subject/body template ever needed.
#
# Two environments, not one: autoescape=False for the plain-text
# subject/text_body (escaping `&`/`<`/`>` there would corrupt it — see the
# "text" env below), but html_body genuinely needs autoescape=True — this
# module's `context` values are not staff-authored, e.g. forgot_password
# passes the CALLER-supplied `email` straight through, so an unescaped
# `{{ email }}` in an HTML template is a live HTML-injection path into
# whatever the recipient's mail client renders.

class _Missing(jinja2.Undefined):
    """A name the template uses and `context` does not have. Written into the email it is an error, not an empty place: a
    password reset email without its link is no use to anybody. `{% if name %}` and `{{ name | default("") }}` may still
    ask for it, so a template can have optional values."""

    __slots__ = ()
    __str__ = __iter__ = __len__ = jinja2.Undefined._fail_with_undefined_error


_jinja_env = SandboxedEnvironment(autoescape=False, undefined=_Missing)
_jinja_env_html = SandboxedEnvironment(autoescape=True, undefined=_Missing)


class MailError(RuntimeError):
    pass


class AccountNotFoundError(MailError, LookupError):
    pass


class TemplateNotFoundError(MailError, LookupError):
    pass


class TemplateValueError(MailError, ValueError):
    """A template needs a value that `context` does not have."""


class MailProvider:
    async def send(
        self,
        to: list[str],
        *,
        account: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        # Exactly one of these two groups — see the ValueError below for why.
        subject: str | None = None,
        text_body: str | None = None,
        html_body: str | None = None,
        template: str | None = None,
        context: dict[str, Any] | None = None,
        _from_terminal: bool = False,  # `arc mail send-test` only
    ) -> None:
        """Fire-and-forget, same posture as `arc.relay.enqueue()` itself
        (durable-fire-and-forget when `lineup` is installed, volatile
        otherwise) — but this awaits the returned Task rather than
        discarding it: in the durable path that only waits for the quick
        Redis handoff, while in the fallback path (no `lineup`) it's the
        difference between the send actually being attempted before this
        call returns versus a detached task that might never run before
        the process exits. A synchronous `check_resolvable()` failure
        inside `enqueue()` itself still surfaces immediately either way.

        Inside a write (a hook that has not committed yet) it does not wait
        at all: the mail is released when the write commits, and waiting for
        that from inside the write would hang the request. A hand-off failure
        there is logged by relay, not raised here. Use an `after_commit`
        hook to send mail only once the data is durable.

        A mail server that does not answer, or says "not now", is tried
        again four times within about an hour and a half
        (`mail._delivery.PAUSES`); no error is raised here for it.

        `attachments`, if given: a list of dicts, each with `file` (the id
        of a filer file) or `source` (a public `http(s)://` URL, or a path
        in one of the `mail_attachment_folders`), and optionally `filename`
        and `mimetype`. The worker reads the bytes, right before sending.
        One that may not be attached is refused here (`AttachmentRefused`,
        `arc.http.Refused`), so all of these are safe with what a user
        typed (see `mail._attachments`). A private file somebody else
        uploaded needs `"checked": True`: your code has checked that this
        user may read it.
        """
        has_direct = subject is not None or text_body is not None or html_body is not None
        if bool(template) == has_direct:
            raise ValueError(
                "arc.mail.send() needs exactly one of: `template` (+ optional "
                "`context`), or direct `subject`/`text_body`/`html_body` — got "
                + ("both" if template else "neither")
                + "."
            )

        for name, addresses in (("to", to), ("cc", cc), ("bcc", bcc)):
            if isinstance(addresses, str):  # it would be taken letter by letter
                raise TypeError(f"arc.mail.send(): `{name}` must be a list of addresses: [{addresses!r}]")

        account_row = await self._resolve_account(account)

        if template:
            subject, text_body, html_body = await self._render(template, context or {})

        att_meta = await _attachments.accept(attachments, from_terminal=_from_terminal)

        task = arc.relay.enqueue(
            deliver_email,
            account_row["name"],
            to,
            cc or [],
            bcc or [],
            subject,
            text_body,
            html_body,
            att_meta,
            message_id=make_msgid(domain=account_row["from_email"].rpartition("@")[2].strip("> ") or "localhost"),
            retry=not _from_terminal,  # somebody is testing the account: the answer, not a try an hour later
            queue=MAIL_QUEUE,
            forget_args=True,  # the job log is no place to keep emails: a reset link, somebody's payslip
        )
        if arc.relay.in_write_transaction():
            # Called from a hook, inside a write that has not committed:
            # the job is released only when that write commits, so waiting
            # for it here would wait on the very write this call is part of
            # (the request would hang). Return now; relay still logs it if
            # the hand-off later fails.
            return
        await task

    async def health(self) -> dict:
        """The standard report (admin/_health.py describes it): how many mail accounts and templates are set up,
        and whether there is an account that can send."""
        try:
            rows = await arc.relay.sql(
                "SELECT "
                '(SELECT count(*) FROM "mailaccount") AS accounts, '
                '(SELECT count(*) FROM "mailaccount" WHERE enabled) AS enabled, '
                '(SELECT count(*) FROM "mailaccount" WHERE enabled AND is_default) AS defaults, '
                '(SELECT count(*) FROM "mailtemplate") AS templates'
            )
            row = rows[0]
        except Exception as exc:  # noqa: BLE001 - a database that does not answer is the finding, shown on the page
            return {
                "ok": False,
                "error": str(exc),
                "checks": [{"label": "Mail settings", "status": "down", "detail": str(exc)}],
            }
        row = row or {}
        accounts, enabled, defaults = (int(row.get(k) or 0) for k in ("accounts", "enabled", "defaults"))
        if not accounts:
            check = {"label": "Mail accounts", "status": "warning", "detail": "None configured: nothing can be sent"}
        elif not enabled:
            check = {"label": "Mail accounts", "status": "warning", "detail": "All are switched off: nothing can be sent"}
        elif not defaults:
            check = {"label": "Mail accounts", "status": "warning", "detail": "No enabled default account: a send must name one"}
        else:
            check = {"label": "Mail accounts", "status": "ok", "detail": f"{enabled} enabled, with a default"}
        return {
            "ok": True,
            "checks": [check],
            "metrics": [
                {"label": "Mail accounts", "value": accounts, "hint": "Configured, enabled or not"},
                {"label": "Enabled accounts", "value": enabled},
                {"label": "Templates", "value": int(row.get("templates") or 0)},
            ],
        }

    async def _resolve_account(self, name: str | None) -> dict:
        row = await _accounts.find(name)  # in memory (mail._accounts), not a query per email
        if row is None:
            raise AccountNotFoundError(
                f"no mail account named '{name}'"
                if name
                else "no default mail account is configured"
            )
        return row

    async def _render(
        self, template_name: str, context: dict[str, Any]
    ) -> tuple[str, str, str | None]:
        rows = await arc.relay.list(
            "mailtemplate",
            fields=["subject", "text_body", "html_body"],
            filters={"name": {"eq": template_name}},
            limit=1,
        )
        if not rows:
            raise TemplateNotFoundError(f"no mail template named '{template_name}'")
        row = rows[0]
        done: dict[str, str | None] = {}
        for part, env in (("subject", _jinja_env), ("text_body", _jinja_env), ("html_body", _jinja_env_html)):
            try:
                done[part] = env.from_string(row[part]).render(**context) if row[part] else None
            except jinja2.UndefinedError as exc:
                raise TemplateValueError(
                    f"mail template '{template_name}', {part}: {exc.message}. Give it in `context`, or write "
                    f'{{{{ name | default("") }}}} in the template if the email may go out without it.'
                ) from exc
        return done["subject"] or "", done["text_body"] or "", done["html_body"]


def register(kernel: Any) -> None:
    pgdb = kernel.get("pgdb")
    pgdb.register_model(Path(__file__).parent.parent / "schemas")
    pgdb.register_patches(Path(__file__).parent.parent / "patches")

    relay = kernel.get("relay")
    relay.register_hooks(Path(__file__).parent.parent / "hooks")
    relay.register_api(Path(__file__).parent.parent / "api")
    relay.register_tasks(Path(__file__).parent.parent / "tasks")
    # Without this, a worker booted with no explicit --queues has no "mail"
    # queue to consume (nothing pre-declares one), so queued emails sit in
    # Redis forever with no error. No-op when lineup isn't installed.
    relay.declare_queue(MAIL_QUEUE)

    # Every mail account is kept in memory (mail._accounts); a write in any process on this server tells the others.
    arc.events.declare(
        _accounts.CHANGED_EVENT,
        doc="A mail account (MailAccount) was created, changed or deleted. Broadcast to every process on this "
        "server that runs the process bridge; each reads the accounts again in the background.",
    )
    _attachments.declare(kernel)
    _accounts.accounts.reset()  # a new boot may be on another database (tests boot several): nothing carries over
    _accounts.accounts.subscribe()

    kernel.export(
        CAPABILITY, MailProvider(), requires=["pgdb", "relay"], optional_requires=["lineup", "filer"]
    )

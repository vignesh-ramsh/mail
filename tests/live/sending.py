"""Emails, from arc.mail.send to a mail server on this machine: what may be attached, and which secret an account may use.
The connection guard refuses what it does not know here (see arc.testing), so the mail server being reached is a check too."""

import asyncio
import base64
import email
import email.policy
import os
from pathlib import Path

import arc
from arc.testing import http_client, lineup_worker, run_arc, run_checks, until
from mail import AttachmentRefused, _accounts, _attachments
from relay.ambient import _call_context
from relay.shapes import CallContext

received = []  # (user name and password given, message)


async def mail_server(reader, writer):
    async def say(line):
        writer.write(line.encode() + b"\r\n")
        await writer.drain()

    login = None
    await say("220 test")
    try:
        while line := (await reader.readline()).decode().strip():
            command = line.split(" ")[0].upper()
            if command == "EHLO":
                await say("250-test\r\n250 AUTH PLAIN")
            elif command == "AUTH":
                login = base64.b64decode(line.split(" ")[2]).decode().split("\0")[1:]
                await say("235 ok")
            elif command == "DATA":
                await say("354 go")
                content = (await reader.readuntil(b"\r\n.\r\n"))[:-3]
                received.append((login, email.message_from_bytes(content, policy=email.policy.default)))
                await say("250 ok")
            else:
                await say("221 bye" if command == "QUIT" else "250 ok")
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def web_server(reader, writer):
    web_server.calls += 1
    writer.close()


web_server.calls = 0


async def send(*attachments, **options):
    await arc.mail.send(["to@example.com"], subject="S", text_body="T", attachments=list(attachments), **options)


async def refusal(call):
    try:
        await call
    except Exception as error:  # noqa: BLE001 - which one it is, is what is checked
        return error
    return None


def as_user(address, *roles):
    return _call_context.set(CallContext(request_id="r", user=address, roles=roles))


async def attachments(check, web_port):
    allowed, elsewhere = Path("allowed").resolve(), Path("elsewhere").resolve()
    allowed.mkdir(), elsewhere.mkdir()
    (allowed / "terms.txt").write_text("terms")
    (elsewhere / "secret.txt").write_text("secret")
    (allowed / "link.txt").symlink_to(elsewhere / "secret.txt")

    got = await refusal(send({"source": str(allowed / "terms.txt")}))
    check("no folder is allowed until one is set", isinstance(got, AttachmentRefused), repr(got))
    arc.settings.set("mail_attachment_folders", f"{allowed},{Path('.').resolve() / '.arc'}", operator=True)
    for name, path in {
        "another folder": elsewhere / "secret.txt", "a link out of the folder": allowed / "link.txt",
        "..": f"{allowed}/../elsewhere/secret.txt", "a folder that starts the same": f"{allowed}2/x", "/etc/passwd": "/etc/passwd",
        "ARC's own folder, though it was listed": Path(".arc/arc.toml").resolve(),
    }.items():  # fmt: skip
        got = await refusal(send({"source": str(path)}))
        check(f"path refused: {name}", isinstance(got, AttachmentRefused), repr(got))
    for url in (f"http://127.0.0.1:{web_port}/", f"http://localhost:{web_port}/", "http://169.254.169.254/", "file:///etc/passwd", "ftp://a.example/"):
        got = await refusal(send({"source": url}))
        check(f"address refused: {url}", isinstance(got, arc.http.Refused), repr(got))
        # one that got into the queue some other way (or whose name changed since) is refused by the worker too
        got = await refusal(_attachments.load({"filename": "x", "source": url}))
        check(f"address refused by the worker: {url}", isinstance(got, arc.http.Refused), repr(got))
    got = await refusal(_attachments.load({"filename": "x", "source": str(allowed / "link.txt")}))
    check("a file replaced by a link is refused by the worker", isinstance(got, AttachmentRefused), repr(got))
    got = await refusal(send({"source": str(elsewhere / "secret.txt"), "from_terminal": True}))
    check("a caller can't say it is the terminal", isinstance(got, AttachmentRefused), repr(got))
    check("nothing was fetched from inside", web_server.calls == 0, web_server.calls)
    for given in ({}, {"file": "x", "source": "y"}):
        check(f"needs one of file and source: {given}", isinstance(await refusal(send(given)), ValueError))

    # files kept by filer
    token = as_user("ann@example.com")
    file = await arc.filer.upload(b"mine", filename="mine.txt", content_type="text/plain", private=True)
    public = await arc.filer.upload(b"public", filename="public.txt", content_type="text/plain", private=False)
    _call_context.reset(token)
    theirs, everyones = {"file": file["file_id"]}, {"file": public["file_id"]}
    for who, context, one, allowed_to in (
        ("the uploader", ("ann@example.com",), theirs, True), ("another user", ("bob@example.com",), theirs, False),
        ("another user, checked by the code", ("bob@example.com",), {**theirs, "checked": True}, True),
        ("another user, 'checked' as text", ("bob@example.com",), {**theirs, "checked": "true"}, False),
        ("a Superuser", ("root@example.com", "Superuser"), theirs, True), ("a visitor", (None,), theirs, False),
        ("a visitor, a public file", (None,), everyones, True), ("a file that is not there", ("ann@example.com",), {"file": "nope"}, False),
    ):  # fmt: skip
        token = as_user(*context)
        got = await refusal(_attachments.accept([one]))
        _call_context.reset(token)
        check(f"a private file, {who}: {'allowed' if allowed_to else 'refused'}", (got is None) == allowed_to and (allowed_to or isinstance(got, AttachmentRefused)), repr(got))
    check("a private file, a scheduled job: allowed", await refusal(_attachments.accept([theirs])) is None)
    await arc.pgdb.execute("UPDATE filerfile SET status = 'infected' WHERE file_id = $1", public["file_id"])
    check("an infected file is refused", isinstance(await refusal(send(everyones)), AttachmentRefused))

    (allowed / "big.txt").write_bytes(b"x" * (1024 * 1024 + 1))
    arc.settings.set("mail_attachment_max_mb", 1)
    got = await refusal(_attachments.load({"filename": "b", "source": str(allowed / "big.txt")}))
    check("too large a file is refused", isinstance(got, AttachmentRefused), repr(got))

    with lineup_worker():
        await send(theirs, {"source": str(allowed / "terms.txt"), "filename": "Terms.txt"})
        await until(lambda: asyncio.sleep(0, received), lambda got: len(got) == 1)
        parts = {p.get_filename(): p.get_content().strip() for _, m in received for p in m.iter_attachments()}
        check("a worker sends a stored file and an allowed one", parts == {"mine.txt": "mine", "Terms.txt": "terms"}, (parts, Path("worker.log").read_text()[-1500:]))
        code, output = await run_arc("mail", "send-test", "--to", "a@example.com", "--subject", "S", "--text", "T", "--attach", "elsewhere/secret.txt")
        await until(lambda: asyncio.sleep(0, received), lambda got: len(got) == 2)
        parts = {p.get_filename(): p.get_content().strip() for _, m in received[1:] for p in m.iter_attachments()}
        check("arc mail send-test attaches any file", (code, parts) == (0, {"secret.txt": "secret"}), (code, output, parts))


async def templates(check):
    await arc.relay.save("mailtemplate", {
        "name": "reset", "subject": "Hello {{ name }}", "text_body": "{% if note %}Note: {{ note }} {% endif %}{{ link }}{{ end | default('.') }}",
        "html_body": "<a href='{{ link }}'>{% for x in things %}{{ x }}{% endfor %}</a>",
    })  # fmt: skip
    full = {"name": "Ann", "link": "https://x.example/<1>", "things": ["a", "b"]}

    async def render(**context):
        return await arc.mail._render("reset", context)

    got = await render(**full)
    check("a template with all it needs", got == ("Hello Ann", "https://x.example/<1>.", "<a href='https://x.example/&lt;1&gt;'>ab</a>"), got)
    check("and an optional value", (await render(**full, note="n"))[1].startswith("Note: n "))
    for name, part in (("name", "subject"), ("link", "text_body"), ("things", "html_body")):
        got = await refusal(render(**{k: v for k, v in full.items() if k != name}))
        check(f"without {name}: an error that names it", all(w in str(got) for w in ("'reset'", part, f"'{name}' is undefined")), repr(got))
    before = await arc.pgdb.fetch_val("SELECT count(*) FROM _job_log")
    got = await refusal(arc.mail.send(["to@example.com"], template="reset", context={"name": "Ann"}))
    after = await arc.pgdb.fetch_val("SELECT count(*) FROM _job_log")
    check("and nothing is sent", isinstance(got, ValueError) and before == after, repr(got))

    await arc.pgdb.execute("UPDATE mailtemplate SET name = 'password_reset'")  # does not use the name `reset_url`
    arc.settings.set("authn_public_url", "https://x.example")
    await arc.relay.save("_users", {"username": "ann", "email": "ann@example.com", "password_hash": "x", "status": "Active", "has_roles": []})
    async with http_client() as client:
        answer = await client.post("/forgot-password", json={"email": "ann@example.com"})
    check("a reset template with other names: not set up, no crash", answer.status_code == 501, answer.text)


async def job_log(check):
    """What the job log holds of an email, before and after it is sent."""
    async def row():
        return (await arc.pgdb.fetch("SELECT status, payload FROM _job_log WHERE task_name LIKE '%deliver_email' ORDER BY queued_at DESC LIMIT 1"))[0]

    await arc.mail.send(["to@example.com"], subject="S", text_body="https://x.example/secret-link")
    waiting = await row()
    check("a waiting email is in the job log, or it could not be sent", "secret-link" in str(waiting["payload"]), waiting)
    with lineup_worker():
        sent = await until(row, lambda r: r["status"] == "success")
    check("once sent, it is not", sent["status"] == "success" and "secret-link" not in str(sent) and sent["payload"].get("qualname") == "deliver_email", sent)


async def account_secrets(check):
    from mail._delivery import deliver_email

    arc.settings.declare("mail_main_password", secret=True, type=str)  # as a secret from the environment must be
    await deliver_email("main", ["to@example.com"], [], [], "S", "T", None, [])
    check("the account's password is sent to its server", received[-1][0] == ["user", "the-password"], received[-1][0])

    row = await arc.relay.get("mailaccount", {"name": "main"}, ["id"])
    for name in ("pgdb_dsn", "redix_url", "MAIL_x", "xmail_y"):
        got = await refusal(arc.relay.save("mailaccount", {"id": row["id"], "secret_ref": name}))
        check(f"an account can't use the secret {name}", getattr(got, "http_status", None) == 400, repr(got))
    await arc.relay.save("mailaccount", {"id": row["id"], "from_name": "New name"})
    check("other changes are not in the way", (await arc.relay.get("mailaccount", row["id"], ["secret_ref"]))["secret_ref"] == "mail_main_password")

    await arc.pgdb.execute("UPDATE mailaccount SET secret_ref = 'pgdb_dsn'")  # written without the check
    _accounts.changed()
    before = len(received)
    got = await refusal(deliver_email("main", ["to@example.com"], [], [], "S", "T", None, []))
    check("and it is not sent when one does", "must start with mail_" in str(got) and len(received) == before, repr(got))


async def dry_run(check):
    """A GET call sends nothing; the same call with POST does."""

    async def tell(subject):
        await arc.mail.send(["to@example.com"], subject=subject, text_body="T")
        return {}

    arc.relay.whitelist(roles=["Guest"])(tell)
    path = "/api/v1/" + next(w.name for w in arc.relay.whitelisted() if w.fn is tell)
    async with http_client() as client:
        status = [(await client.get(path, params={"subject": "by GET"})).status_code]
        status.append((await client.post(path, json={"subject": "by POST"})).status_code)
    with lineup_worker():
        await until(lambda: asyncio.sleep(0, received), lambda got: any(m["subject"] == "by POST" for _, m in got))
    got = status, [m["subject"] for _, m in received if m["subject"].startswith("by ")]
    check("a GET sends no email, a POST does", got == ([200, 200], ["by POST"]), got)


async def main(check):
    server = await asyncio.start_server(mail_server, "127.0.0.1", 0)
    web = await asyncio.start_server(web_server, "127.0.0.1", 0)
    os.environ["ARC_SECRET_MAIL_MAIN_PASSWORD"] = "the-password"
    await arc.relay.save("mailaccount", {
        "name": "main", "provider": "smtp", "from_email": "from@example.com", "is_default": True, "enabled": True,
        "secret_ref": "mail_main_password",
        "config": {"host": "localhost", "port": server.sockets[0].getsockname()[1], "username": "user", "starttls": False},
    })  # fmt: skip
    check("the guard is on", arc.guard.mode() == "block")
    await attachments(check, web.sockets[0].getsockname()[1])
    await templates(check)
    await job_log(check)
    await dry_run(check)
    await account_secrets(check)


run_checks(main)

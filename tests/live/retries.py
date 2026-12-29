"""An email the mail server does not take: when it is tried again, by whom it is then received, and when it has failed."""

import asyncio

import arc
from arc.testing import run_arc, run_checks
from mail import _accounts, _delivery, deliver_email

received = []  # (recipients, message id, "To" line)
answers = {}  # command, or address of a recipient: what to answer the next times


async def mail_server(reader, writer):
    async def say(line):
        writer.write(line.encode() + b"\r\n")
        await writer.drain()

    def answer(what, usual="250 ok"):
        return answers[what].pop(0) if answers.get(what) else usual

    people = []
    try:
        await say(answer("connect", "220 test"))
        while line := (await reader.readline()).decode().strip():
            command = line.split(" ")[0].split(":")[0].upper()
            if command == "RCPT":
                address = line.split("<")[1].split(">")[0]
                reply = answer(address)
                people += [address] if reply.startswith("250") else []
                await say(reply)
            elif command == "DATA":
                await say("354 go")
                content = (await reader.readuntil(b"\r\n.\r\n")).decode()
                reply = answer("DATA")
                if reply == "hang up":
                    return
                if reply.startswith("250"):
                    lines = dict(line.split(": ", 1) for line in content.split("\r\n\r\n")[0].splitlines() if ": " in line)
                    received.append((people, lines["Message-ID"], lines["To"]))
                await say(reply)
            else:
                await say("221 bye" if command == "QUIT" else answer(command))
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def send(*to, **options):
    received.clear()
    await arc.pgdb.execute("DELETE FROM _job_log")
    await arc.mail.send(list(to), subject="S", text_body="T", **options)


async def run_jobs():
    while await arc.lineup._reap_and_run_stale():  # no worker here: this process runs them
        pass
    rows = await arc.pgdb.fetch("SELECT status, error, payload FROM _job_log ORDER BY queued_at")
    return [(row["status"], row["payload"].get("retries", 0)) for row in rows], [row["error"] for row in rows]


async def main(check):
    server = await asyncio.start_server(mail_server, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def account(name, **values):
        config = {"host": "localhost", "port": port, "starttls": False} | values.pop("config", {})
        await arc.relay.save("mailaccount", {"name": name, "provider": "smtp", "from_email": "from@example.com", "enabled": True, **values, "config": config})

    await account("main", is_default=True)
    arc.settings.set("lineup_requeue_grace_seconds", 0)
    check("the pauses", _delivery.PAUSES == (60, 300, 900, 3600), _delivery.PAUSES)

    answers["connect"] = ["421 busy"]
    await send("ann@example.com")
    got, errors = await run_jobs()
    row = (await arc.pgdb.fetch("SELECT lease_expires_at - now() AS pause FROM _job_log"))[0]
    check("a busy mail server: tried again in a minute", (got, received, 50 < row["pause"].total_seconds() <= 60) == ([("Queued", 1)], [], True), (got, row))
    check("and the job says why", "421" in (errors[0] or "") and "localhost" in errors[0], errors)

    _delivery.PAUSES = (0, 0, 0)
    for name, what, reply in (
        ("a connection that is refused by the server", "connect", "421 busy"), ("a mailbox that is busy", "ann@example.com", "450 later"),
        ("a message that is not taken for now", "DATA", "451 later"), ("a lost connection", "DATA", "hang up"),
    ):  # fmt: skip
        answers[what] = [reply, reply]
        await send("ann@example.com")
        got, errors = await run_jobs()
        check(f"{name}: sent at the third try", (got, [people for people, *_ in received], errors) == ([("success", 2)], [["ann@example.com"]], [None]), (got, received, errors))

    for name, what, reply in (("no such mailbox", "ann@example.com", "550 unknown"), ("a message that is refused", "DATA", "554 spam")):
        answers[what] = [reply]
        await send("ann@example.com")
        got, errors = await run_jobs()
        check(f"{name}: failed at once", (got, received) == ([("failed", 0)], []) and reply.split()[0] in errors[0], (got, errors))

    answers["ann@example.com"] = ["450 later"] * 4
    await send("ann@example.com")
    got, errors = await run_jobs()
    check("four tries, no more", (got, received, answers["ann@example.com"]) == ([("failed", 3)], [], []) and "450" in errors[0], (got, errors))

    answers["bob@example.com"] = ["450 later"] * 2
    answers["cid@example.com"] = ["550 unknown"]
    await send("ann@example.com", cc=["bob@example.com"], bcc=["cid@example.com"])
    got, errors = await run_jobs()
    people = [who for who, *_ in received]
    check("one of three is busy: only that one is tried again", (people, got) == ([["ann@example.com"], ["bob@example.com"]], [("success", 0), ("success", 1)]), (people, got, errors))
    check("with the same message id and address lines", len({(id, to) for _, id, to in received}) == 1 and received[0][2] == "ann@example.com" and "@example.com>" in received[0][1], received)

    answers["connect"] = ["421 busy"]
    received.clear()
    code, output = 0, ""
    try:
        await deliver_email("main", ["ann@example.com"], [], [], "S", "T", None, [], retry=False)
    except Exception as error:  # noqa: BLE001 - which one it is, is what is checked
        code, output = type(error).__name__, str(error)
    check("a test from the terminal is not tried again", (code, "421" in output) == ("TemporaryFailure", True), (code, output))
    code, output = await run_arc("mail", "send-test", "--to", "a@example.com", "--subject", "S", "--text", "T")
    retry = await arc.pgdb.fetch_val("SELECT payload->'kwargs'->>'retry' FROM _job_log ORDER BY queued_at DESC LIMIT 1")
    check("arc mail send-test asks for that", (code, retry) == (0, "false"), (code, retry, output))

    try:
        await arc.mail.send("ann@example.com", subject="S", text_body="T")
        got = None
    except TypeError as error:
        got = str(error)
    check("an address that is not in a list is refused", "must be a list" in (got or ""), got)

    await account("a-switched-off", is_default=True, enabled=False)
    _accounts.changed()
    check("the default account is one that is switched on", (await _accounts.find(None))["name"] == "main")


run_checks(main)

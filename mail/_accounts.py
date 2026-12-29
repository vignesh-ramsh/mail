"""mail._accounts
--------------
Every `MailAccount` row, in memory, so a send (`arc.mail.send`, the delivery job) finds its account without a
query. A write (hooks/MailAccount.py) reads them again in that process at once, and in every other process on this
server within about half a second (the `mail.accounts.changed` broadcast); a change no hook saw (SQL typed by
hand) is picked up within a minute. An account asked for by name that is not in memory is looked for once more
before the send is refused: it may have been made a moment ago in another process.

The rows hold only the NAME of the secret setting (`secret_ref`): the credential itself is read from arc.settings
at the moment of sending, as before.
"""

from __future__ import annotations

from typing import Any

import arc
from arc.inmemory import InMemoryCopy

# An account may name only a secret meant for it. Without this limit whoever may edit accounts could point one at a mail
# server of their own and name `pgdb_dsn` (or any other secret) as its password, and the secret would be sent there.
SECRET_PREFIX = "mail_"

CHANGED_EVENT = "mail.accounts.changed"

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 587

#: An account not in memory is looked for in the database again unless the copy was read less than this long ago.
_MISS_REREAD_SECONDS = 1.0


async def _read_all() -> dict[str, dict[str, Any]]:
    rows = await arc.relay.list("mailaccount", fields=arc.relay.all_columns("mailaccount"), limit=None)
    arc.guard.allow("mail", [_server(row) for row in rows if row["enabled"]])
    return {row["name"]: row for row in sorted(rows, key=lambda row: row["name"])}


def _server(row: dict[str, Any]) -> tuple[Any, Any]:
    """The mail server of an account, for the connection guard (arc.guard): it may well be on this machine."""
    config = row.get("config")
    config = config if isinstance(config, dict) else {}
    return config.get("host", DEFAULT_HOST), config.get("port", DEFAULT_PORT)


def usable_secret(name: str) -> bool:
    return name.startswith(SECRET_PREFIX)


accounts: InMemoryCopy[dict[str, dict[str, Any]]] = InMemoryCopy(
    "mail accounts", _read_all, changed_event=CHANGED_EVENT
)


def _find(loaded: dict[str, dict[str, Any]], name: str | None) -> dict[str, Any] | None:
    if name:
        return loaded.get(name)
    # the default account: the first marked is_default, by name, and one that is switched off only when there is no
    # other (delivery then says that it is disabled)
    defaults = [row for row in loaded.values() if row.get("is_default")]
    return next((row for row in defaults if row.get("enabled")), defaults[0] if defaults else None)


async def find(name: str | None) -> dict[str, Any] | None:
    """The account called `name`, or the default one when `name` is empty; None when there is none. A copy: change
    it freely."""
    row = _find(await accounts.get(), name)
    if row is None:
        row = _find(await accounts.get_fresh(_MISS_REREAD_SECONDS), name)
    return dict(row) if row is not None else None


def changed() -> None:
    """An account was written: read them again here, and tell the other processes."""
    accounts.changed()

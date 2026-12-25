"""hooks/MailAccount.py - an account may only name a secret that is meant for one (`mail_...`). And once a mail account is created, changed or deleted and the change is committed, the
accounts are read again, in this process and (by the `mail.accounts.changed` broadcast) in every other one on this
server (mail._accounts).
"""

import arc
from mail import _accounts


@arc.relay.validate
async def check_the_secret(ctx):
    name = str(ctx.payload.get("secret_ref") or "").strip()
    if name and not _accounts.usable_secret(name):
        arc.relay.throw(
            f"A mail account's secret must be named {_accounts.SECRET_PREFIX}<something>, for example "
            f"{_accounts.SECRET_PREFIX}news_password.",
            code="invalid_mail_account",
        )


@arc.relay.after_commit
async def read_the_accounts_again(ctx):
    _accounts.changed()

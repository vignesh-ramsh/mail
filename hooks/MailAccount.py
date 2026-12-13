"""hooks/MailAccount.py - once a mail account is created, changed or deleted and the change is committed, the
accounts are read again, in this process and (by the `mail.accounts.changed` broadcast) in every other one on this
server (mail._accounts).
"""

import arc
from mail import _accounts


@arc.relay.after_commit
async def read_the_accounts_again(ctx):
    _accounts.changed()

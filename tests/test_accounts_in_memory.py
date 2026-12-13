"""Mail accounts are kept in memory (mail._accounts): a send finds its account without a query."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import arc
from mail import AccountNotFoundError, MailProvider, _accounts

NEWS = {"id": "1", "name": "news", "provider": "smtp", "from_email": "news@example.com", "enabled": True,
        "is_default": False, "secret_ref": "mail_news_password"}
OPS = {"id": "2", "name": "ops", "provider": "smtp", "from_email": "ops@example.com", "enabled": True,
       "is_default": True, "secret_ref": ""}


class Table:
    def __init__(self, *rows):
        self.rows = list(rows)
        self.reads = 0

    async def list(self, table, **kwargs):
        assert table == "mailaccount"
        self.reads += 1
        return [dict(r) for r in self.rows]


@pytest.fixture
def table(monkeypatch):
    table = Table(NEWS, OPS)
    monkeypatch.setattr(arc, "relay", SimpleNamespace(list=table.list, all_columns=lambda _: []), raising=False)
    _accounts.accounts.reset()
    yield table
    _accounts.accounts.reset()


async def test_accounts_by_name_and_the_default_come_from_one_read(table):
    mail = MailProvider()
    for _ in range(50):
        assert (await mail._resolve_account("news"))["from_email"] == "news@example.com"
        assert (await mail._resolve_account(None))["name"] == "ops"
    assert table.reads == 1


async def test_a_change_is_used_once_the_accounts_are_read_again(table):
    assert (await _accounts.find("news"))["enabled"]
    table.rows = [{**NEWS, "enabled": False}, OPS]
    _accounts.accounts.changed(broadcast=False)
    assert not (await _accounts.find("news"))["enabled"]


async def test_an_account_made_a_moment_ago_elsewhere_is_found_and_a_missing_one_is_refused(table):
    await _accounts.find("news")
    table.rows.append({**NEWS, "id": "3", "name": "billing"})
    _accounts.accounts._read_at -= _accounts._MISS_REREAD_SECONDS
    assert (await _accounts.find("billing"))["name"] == "billing"
    with pytest.raises(AccountNotFoundError):
        await MailProvider()._resolve_account("nobody")


async def test_a_caller_that_changes_the_row_does_not_change_the_copy(table):
    row = await _accounts.find("news")
    row["enabled"] = False
    assert (await _accounts.find("news"))["enabled"]


async def test_the_delivery_job_refuses_an_account_that_was_deleted_or_switched_off(table):
    from mail._delivery import MailDeliveryError, deliver_email

    table.rows = [{**NEWS, "enabled": False}]
    with pytest.raises(MailDeliveryError, match="disabled"):
        await deliver_email("news", ["a@example.com"], [], [], "s", "t", None, [])
    with pytest.raises(MailDeliveryError, match="no longer exists"):
        await deliver_email("ops", ["a@example.com"], [], [], "s", "t", None, [])

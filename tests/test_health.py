"""mail's health(): account and template counts, and whether anything can be sent."""

import asyncio
from types import SimpleNamespace

import arc

from mail import MailProvider


def _relay(monkeypatch, *, row=None, error=None):
    async def sql_one(statement, *params):
        if error:
            raise error
        return row

    monkeypatch.setattr(arc, "relay", SimpleNamespace(sql_one=sql_one), raising=False)


def _health(monkeypatch, **row):
    _relay(monkeypatch, row={"accounts": 0, "enabled": 0, "defaults": 0, "templates": 0, **row})
    return asyncio.run(MailProvider().health())


def test_counts_are_reported_and_a_working_default_account_is_healthy(monkeypatch):
    report = _health(monkeypatch, accounts=3, enabled=2, defaults=1, templates=5)
    assert {m["label"]: m["value"] for m in report["metrics"]} == {"Mail accounts": 3, "Enabled accounts": 2, "Templates": 5}
    assert report["checks"][0]["status"] == "ok" and report["ok"] is True


def test_no_account_a_warning_not_a_failure(monkeypatch):
    report = _health(monkeypatch, templates=2)
    assert report["checks"][0]["status"] == "warning" and "nothing can be sent" in report["checks"][0]["detail"]
    assert report["ok"] is True


def test_accounts_that_are_all_off_or_have_no_default_are_warnings(monkeypatch):
    assert "switched off" in _health(monkeypatch, accounts=2)["checks"][0]["detail"]
    assert "No enabled default" in _health(monkeypatch, accounts=2, enabled=2)["checks"][0]["detail"]


def test_a_database_that_fails_makes_the_card_down(monkeypatch):
    _relay(monkeypatch, error=RuntimeError("no database"))
    report = asyncio.run(MailProvider().health())
    assert report["ok"] is False and report["checks"][0]["status"] == "down"

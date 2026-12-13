from __future__ import annotations

from datetime import date

import pytest
from rest_framework.test import APIClient

from ledger import services
from ledger.services import EntryInput, LineInput

ACCOUNTS = [
    ("1000", "Cash", "asset", False),
    ("1100", "Accounts Receivable", "asset", False),
    ("1510", "Accumulated Depreciation", "asset", True),
    ("2000", "Accounts Payable", "liability", False),
    ("3000", "Owner's Capital", "equity", False),
    ("3100", "Owner's Draws", "equity", True),
    ("4000", "Sales", "income", False),
    ("4900", "Sales Returns", "income", True),
    ("6100", "Rent", "expense", False),
    ("6400", "Depreciation", "expense", False),
]


@pytest.fixture
def accounts(db):
    return {
        code: services.create_account(code=code, name=name, type=t, is_contra=c, actor="test")
        for code, name, t, c in ACCOUNTS
    }


def dr(code: str, cents: int) -> LineInput:
    return LineInput(code, debit_cents=cents)


def cr(code: str, cents: int) -> LineInput:
    return LineInput(code, credit_cents=cents)


def entry(when: date, *lines: LineInput, memo: str = "test entry") -> EntryInput:
    return EntryInput(entry_date=when, memo=memo, lines=list(lines))


@pytest.fixture
def post(accounts):
    """post(date, *lines, key=None) -> JournalEntry, with an auto-generated idempotency key."""
    counter = iter(range(1, 1_000_000))

    def _post(when: date, *lines: LineInput, key: str | None = None, memo: str = "test entry"):
        result = services.post_entry(
            entry(when, *lines, memo=memo), idempotency_key=key or f"k{next(counter)}", actor="t"
        )
        return result.entry

    return _post


@pytest.fixture
def user(db, django_user_model):
    return django_user_model.objects.create_user("alice", password="pw")


@pytest.fixture
def api(user):
    client = APIClient()
    client.force_authenticate(user)
    return client

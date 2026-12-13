from datetime import date

import pytest

from ledger import reports, services
from ledger.models import AuditEvent, JournalEntry

from .conftest import cr, dr

D = date(2025, 3, 1)


def test_reversal_mirrors_lines_and_leaves_original_untouched(post):
    original = post(D, dr("6100", 3800_00), cr("1000", 3000_00), cr("2000", 800_00), memo="Rent")
    result = services.reverse_entry(original.pk, entry_date=date(2025, 3, 5), actor="t")
    rev = result.entry
    assert result.created
    assert rev.reverses_id == original.pk
    assert rev.memo == f"Reversal of #{original.pk}: Rent"
    got = sorted((ln.account.code, ln.debit_cents, ln.credit_cents) for ln in rev.lines.all())
    assert got == [("1000", 3000_00, 0), ("2000", 800_00, 0), ("6100", 0, 3800_00)]
    original.refresh_from_db()
    assert original.memo == "Rent" and original.reversed_by == rev
    # net effect on every account is zero
    assert all(v == 0 for v in reports.account_balances(date(2025, 12, 31)).values())
    assert AuditEvent.objects.filter(action="entry.reversed", object_id=original.pk).exists()


def test_reversal_of_closed_period_entry_lands_in_open_period(post):
    original = post(date(2025, 1, 10), dr("6100", 500), cr("1000", 500))
    services.close_period(date(2025, 1, 31), actor="t")
    with pytest.raises(services.PeriodClosed):
        services.reverse_entry(original.pk, entry_date=date(2025, 1, 31), actor="t")
    rev = services.reverse_entry(original.pk, entry_date=date(2025, 2, 1), actor="t").entry
    assert rev.entry_date == date(2025, 2, 1)
    # January's books are unchanged; February carries the correction
    assert reports.income_statement(date(2025, 1, 1), date(2025, 1, 31)).net_income_cents == -500
    assert reports.income_statement(date(2025, 2, 1), date(2025, 2, 28)).net_income_cents == 500


def test_cannot_reverse_twice(post):
    e = post(D, dr("6100", 1), cr("1000", 1))
    services.reverse_entry(e.pk, entry_date=D, actor="t", idempotency_key="a")
    with pytest.raises(services.AlreadyReversed):
        services.reverse_entry(e.pk, entry_date=D, actor="t", idempotency_key="b")


def test_reversal_is_idempotent_by_default_key(post):
    e = post(D, dr("6100", 1), cr("1000", 1))
    first = services.reverse_entry(e.pk, entry_date=D, actor="t")
    again = services.reverse_entry(e.pk, entry_date=D, actor="t")
    assert first.created and not again.created and first.entry.pk == again.entry.pk
    # same default key, different date: the clearer error wins
    with pytest.raises(services.AlreadyReversed):
        services.reverse_entry(e.pk, entry_date=date(2025, 3, 2), actor="t")
    # a key already used by an unrelated entry is a plain idempotency conflict
    other = services.post_entry(
        services.EntryInput(D, "x", [dr("6100", 2), cr("1000", 2)]),
        idempotency_key="used",
        actor="t",
    ).entry
    with pytest.raises(services.IdempotencyConflict):
        services.reverse_entry(other.pk, entry_date=D, actor="t", idempotency_key="used")


def test_cannot_reverse_a_reversal(post):
    e = post(D, dr("6100", 1), cr("1000", 1))
    rev = services.reverse_entry(e.pk, entry_date=D, actor="t").entry
    with pytest.raises(services.ValidationError, match="cannot itself be reversed"):
        services.reverse_entry(rev.pk, entry_date=D, actor="t")


def test_reversal_cannot_predate_original(post):
    e = post(D, dr("6100", 1), cr("1000", 1))
    with pytest.raises(services.ValidationError, match="before the entry"):
        services.reverse_entry(e.pk, entry_date=date(2025, 2, 28), actor="t")


def test_reverse_missing_entry(accounts):
    with pytest.raises(services.ValidationError, match="does not exist"):
        services.reverse_entry(999_999, entry_date=D, actor="t")
    assert not JournalEntry.objects.exists()

from datetime import date

import pytest

from ledger import services
from ledger.models import Account, AuditEvent, JournalEntry, JournalLine, NormalBalance
from ledger.services import EntryInput, LineInput

from .conftest import cr, dr, entry

D = date(2025, 3, 1)


def test_post_balanced_entry(post):
    e = post(D, dr("6100", 3800_00), cr("1000", 3800_00), memo="Rent")
    assert e.lines.count() == 2
    assert sum(ln.debit_cents for ln in e.lines.all()) == 3800_00
    assert sum(ln.credit_cents for ln in e.lines.all()) == 3800_00
    assert AuditEvent.objects.filter(action="entry.posted", object_id=e.pk).exists()


def test_compound_entry_with_many_lines(post):
    e = post(D, dr("1000", 900), dr("6100", 100), cr("4000", 600), cr("2000", 400))
    assert e.lines.count() == 4


def test_line_side_and_amount_helpers(post):
    e = post(D, dr("6100", 5), cr("1000", 5))
    debit, credit = e.lines.order_by("id")
    assert (debit.side, debit.amount_cents) == ("debit", 5)
    assert (credit.side, credit.amount_cents) == ("credit", 5)
    assert str(e).startswith(f"#{e.pk} 2025-03-01")


@pytest.mark.parametrize(
    ("lines", "error", "match"),
    [
        ([dr("6100", 100)], services.ValidationError, "at least two"),
        ([dr("6100", 100), cr("1000", 99)], services.UnbalancedEntry, "does not balance"),
        ([dr("6100", 100), dr("1000", 100)], services.UnbalancedEntry, "does not balance"),
        ([LineInput("6100", 100, 100), cr("1000", 100)], services.ValidationError, "either"),
        ([LineInput("6100"), cr("1000", 0)], services.ValidationError, "either"),
        ([dr("6100", -100), cr("1000", -100)], services.ValidationError, "positive"),
        ([dr("9999", 100), cr("1000", 100)], services.ValidationError, "Unknown account"),
    ],
)
def test_domain_rejects_invalid_entries(accounts, lines, error, match):
    with pytest.raises(error, match=match):
        services.post_entry(entry(D, *lines), idempotency_key="x", actor="t")
    assert not JournalEntry.objects.exists()


def test_rejects_inactive_account(accounts):
    services.update_account(accounts["6100"], actor="t", is_active=False)
    with pytest.raises(services.ValidationError, match="Inactive"):
        services.post_entry(entry(D, dr("6100", 1), cr("1000", 1)), idempotency_key="x", actor="t")


def test_rejects_too_many_lines(accounts):
    lines = [dr("6100", 1)] * 250 + [cr("1000", 1)] * 251
    with pytest.raises(services.ValidationError, match="at most"):
        services.post_entry(entry(D, *lines), idempotency_key="x", actor="t")


@pytest.mark.parametrize("key", ["", "k" * 129])
def test_requires_reasonable_idempotency_key(accounts, key):
    with pytest.raises(services.ValidationError, match="idempotency key"):
        services.post_entry(entry(D, dr("6100", 1), cr("1000", 1)), idempotency_key=key, actor="t")


def test_requires_memo(accounts):
    data = EntryInput(D, "   ", [dr("6100", 1), cr("1000", 1)])
    with pytest.raises(services.ValidationError, match="Memo"):
        services.post_entry(data, idempotency_key="x", actor="t")


class TestIdempotency:
    def test_same_key_same_payload_replays(self, accounts):
        data = entry(D, dr("6100", 100), cr("1000", 100))
        first = services.post_entry(data, idempotency_key="abc", actor="t")
        second = services.post_entry(data, idempotency_key="abc", actor="t")
        assert first.created and not second.created
        assert first.entry.pk == second.entry.pk
        assert JournalEntry.objects.count() == 1
        assert JournalLine.objects.count() == 2
        assert AuditEvent.objects.filter(action="entry.posted").count() == 1

    def test_same_key_different_payload_conflicts(self, accounts):
        services.post_entry(
            entry(D, dr("6100", 100), cr("1000", 100)), idempotency_key="abc", actor="t"
        )
        with pytest.raises(services.IdempotencyConflict):
            services.post_entry(
                entry(D, dr("6100", 101), cr("1000", 101)), idempotency_key="abc", actor="t"
            )
        assert JournalEntry.objects.count() == 1

    def test_hash_covers_every_field(self):
        base = EntryInput(D, "m", [dr("1", 1), cr("2", 1)], reference="r")
        variants = [
            EntryInput(date(2025, 3, 2), "m", base.lines, reference="r"),
            EntryInput(D, "m2", base.lines, reference="r"),
            EntryInput(D, "m", base.lines, reference="r2"),
            EntryInput(D, "m", [dr("1", 1), cr("3", 1)], reference="r"),
            EntryInput(D, "m", [LineInput("1", 1, memo="x"), cr("2", 1)], reference="r"),
        ]
        hashes = {v.canonical_hash() for v in variants}
        assert base.canonical_hash() not in hashes
        assert len(hashes) == len(variants)

    def test_replay_works_after_period_is_closed(self, accounts):
        data = entry(D, dr("6100", 100), cr("1000", 100))
        first = services.post_entry(data, idempotency_key="abc", actor="t")
        services.close_period(date(2025, 3, 31), actor="t")
        again = services.post_entry(data, idempotency_key="abc", actor="t")
        assert again.entry.pk == first.entry.pk and not again.created


class TestAccounts:
    @pytest.mark.parametrize(
        ("type_", "contra", "normal"),
        [
            ("asset", False, "debit"),
            ("asset", True, "credit"),
            ("expense", False, "debit"),
            ("liability", False, "credit"),
            ("equity", True, "debit"),
            ("income", False, "credit"),
            ("income", True, "debit"),
        ],
    )
    def test_normal_balance_derived_from_type(self, db, type_, contra, normal):
        a = services.create_account(code="X1", name="x", type=type_, is_contra=contra, actor="t")
        assert a.normal_balance == NormalBalance(normal)
        assert str(a) == "X1 x"

    def test_update_name_and_active_is_audited(self, accounts):
        a = services.update_account(accounts["6100"], actor="t", name="Shop Rent", is_active=False)
        a.refresh_from_db()
        assert (a.name, a.is_active) == ("Shop Rent", False)
        ev = AuditEvent.objects.get(action="account.updated")
        assert ev.data == {"name": ["Rent", "Shop Rent"], "is_active": [True, False]}

    def test_noop_update_writes_no_audit(self, accounts):
        services.update_account(accounts["6100"], actor="t", name="Rent")
        assert not AuditEvent.objects.filter(action="account.updated").exists()

    def test_account_with_postings_cannot_be_deleted(self, post):
        from django.db.models import ProtectedError

        post(D, dr("6100", 1), cr("1000", 1))
        with pytest.raises(ProtectedError):
            Account.objects.get(code="6100").delete()


def test_model_strings(post):
    e = post(D, dr("6100", 5), cr("1000", 5))
    line = e.lines.order_by("id").first()
    assert str(line) == f"debit 5 to account {line.account_id}"
    close = services.close_period(date(2025, 3, 31), actor="t")
    assert str(close) == "Closed through 2025-03-31"
    ev = AuditEvent.objects.get(action="period.closed")
    assert str(ev) == f"period.closed period#{close.pk} by t"

"""The database enforces the ledger invariants on its own, even for raw SQL that skips Django."""

from datetime import date

import pytest
from django.db import IntegrityError, connection, transaction

from ledger import services
from ledger.models import AuditEvent, JournalEntry, PeriodClose

from .conftest import cr, dr

D = date(2025, 3, 1)


def sql(statement: str, params=None):
    with connection.cursor() as cur:
        cur.execute(statement, params or [])
        return cur.fetchone() if cur.description else None


def raw_entry(entry_date=D, key="raw") -> int:
    return int(
        sql(
            "INSERT INTO ledger_journalentry (entry_date, memo, reference, idempotency_key, "
            "request_hash, posted_at, posted_by) VALUES (%s, 'raw', '', %s, '', now(), 'sql') "
            "RETURNING id",
            [entry_date, key],
        )[0]
    )


def raw_line(entry_id: int, account_id: int, debit: int, credit: int) -> None:
    sql(
        "INSERT INTO ledger_journalline (entry_id, account_id, debit_cents, credit_cents, memo) "
        "VALUES (%s, %s, %s, %s, '')",
        [entry_id, account_id, debit, credit],
    )


def check_now():
    sql("SET CONSTRAINTS ALL IMMEDIATE")


def test_raw_balanced_entry_is_accepted(accounts):
    with transaction.atomic():
        eid = raw_entry()
        raw_line(eid, accounts["6100"].pk, 500, 0)
        raw_line(eid, accounts["1000"].pk, 0, 500)
        check_now()
    assert JournalEntry.objects.filter(pk=eid).exists()


def test_raw_unbalanced_entry_is_rejected(accounts):
    with pytest.raises(IntegrityError, match="unbalanced"), transaction.atomic():
        eid = raw_entry()
        raw_line(eid, accounts["6100"].pk, 500, 0)
        raw_line(eid, accounts["1000"].pk, 0, 499)
        check_now()


def test_raw_entry_without_lines_is_rejected(accounts):
    with pytest.raises(IntegrityError, match="at least 2"), transaction.atomic():
        raw_entry()
        check_now()


def test_raw_single_line_is_rejected(accounts):
    with pytest.raises(IntegrityError, match="at least 2"), transaction.atomic():
        eid = raw_entry()
        raw_line(eid, accounts["6100"].pk, 500, 0)
        check_now()


def test_appending_unbalanced_line_to_posted_entry_is_rejected(post, accounts):
    e = post(D, dr("6100", 100), cr("1000", 100))
    with pytest.raises(IntegrityError, match="unbalanced"), transaction.atomic():
        raw_line(e.pk, accounts["6100"].pk, 1, 0)
        check_now()


@pytest.mark.parametrize(("debit", "credit"), [(100, 100), (0, 0), (-5, 0), (0, -5), (-5, 5)])
def test_line_must_be_debit_xor_credit(accounts, debit, credit):
    with pytest.raises(IntegrityError, match="line_is_debit_xor_credit"), transaction.atomic():
        eid = raw_entry()
        raw_line(eid, accounts["6100"].pk, debit, credit)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE ledger_journalentry SET memo = 'edited'",
        "DELETE FROM ledger_journalentry",
        "UPDATE ledger_journalline SET debit_cents = debit_cents * 2",
        "DELETE FROM ledger_journalline",
        "UPDATE ledger_auditevent SET actor = 'mallory'",
        "DELETE FROM ledger_auditevent",
    ],
)
def test_posted_rows_are_append_only(post, statement):
    post(D, dr("6100", 100), cr("1000", 100))
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        sql(statement)


def test_orm_update_is_blocked_too(post):
    e = post(D, dr("6100", 100), cr("1000", 100))
    e.memo = "edited"
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        e.save()


def test_period_close_rows_are_append_only(accounts):
    services.close_period(date(2025, 1, 31), actor="t")
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        PeriodClose.objects.update(closed_through=date(2024, 1, 1))
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        PeriodClose.objects.all().delete()


def test_raw_insert_into_closed_period_is_rejected(accounts):
    services.close_period(date(2025, 3, 31), actor="t")
    with pytest.raises(IntegrityError, match="period is closed"), transaction.atomic():
        raw_entry(entry_date=date(2025, 3, 31))


def test_raw_line_on_closed_entry_is_rejected(post, accounts):
    e = post(D, dr("6100", 100), cr("1000", 100))
    services.close_period(date(2025, 3, 31), actor="t")
    with pytest.raises(IntegrityError, match="period is closed"), transaction.atomic():
        raw_line(e.pk, accounts["6100"].pk, 1, 0)


def test_raw_close_cannot_move_backwards(accounts):
    services.close_period(date(2025, 3, 31), actor="t")
    with pytest.raises(IntegrityError, match="must be later"), transaction.atomic():
        sql(
            "INSERT INTO ledger_periodclose (closed_through, closed_at, closed_by, note) "
            "VALUES ('2025-02-28', now(), 'sql', '')"
        )


def test_account_type_is_fixed_once_posted(post, accounts):
    post(D, dr("6100", 100), cr("1000", 100))
    with (
        pytest.raises(IntegrityError, match="type and normal balance are fixed"),
        transaction.atomic(),
    ):
        sql(
            "UPDATE ledger_account SET type = 'asset', normal_balance = 'debit' WHERE code = '6100'"
        )
    # renaming is fine
    sql("UPDATE ledger_account SET name = 'Shop rent' WHERE code = '6100'")


def test_account_type_can_change_before_any_postings(accounts):
    sql("UPDATE ledger_account SET type = 'asset' WHERE code = '6100'")


def test_inconsistent_normal_balance_is_rejected(accounts):
    with (
        pytest.raises(IntegrityError, match="account_normal_balance_matches_type"),
        transaction.atomic(),
    ):
        sql("UPDATE ledger_account SET normal_balance = 'credit' WHERE code = '6100'")


def test_entry_cannot_reverse_itself(post):
    with pytest.raises(IntegrityError), transaction.atomic():
        eid = raw_entry()
        sql("UPDATE ledger_journalentry SET reverses_id = id WHERE id = %s", [eid])


def test_audit_log_written_in_same_transaction(accounts):
    """If posting fails at the DB, the audit row rolls back with it."""
    before = AuditEvent.objects.count()
    with pytest.raises(services.UnbalancedEntry):
        services.post_entry(
            services.EntryInput(D, "m", [dr("6100", 1), cr("1000", 2)]),
            idempotency_key="x",
            actor="t",
        )
    assert AuditEvent.objects.count() == before


def test_service_surfaces_db_balance_check_even_if_domain_check_is_skipped(accounts, monkeypatch):
    """Belt and braces: with the Python validation stubbed out, Postgres still says no,
    inside the service call (not later at COMMIT)."""
    by_code = {a.code: a for a in accounts.values()}
    monkeypatch.setattr(services, "validate_lines", lambda lines: by_code)
    with pytest.raises(IntegrityError, match="unbalanced"), transaction.atomic():
        services.post_entry(
            services.EntryInput(D, "m", [dr("6100", 1), cr("1000", 2)]),
            idempotency_key="x",
            actor="t",
        )


def test_two_posts_in_one_outer_transaction(accounts):
    """Regression: SET CONSTRAINTS lasts for the transaction, so the service must restore
    DEFERRED after checking, or the second entry row is checked before its lines exist."""
    with transaction.atomic():
        for key in ("a", "b", "c"):
            services.post_entry(
                services.EntryInput(D, "m", [dr("6100", 1), cr("1000", 1)]),
                idempotency_key=key,
                actor="t",
            )
    assert JournalEntry.objects.count() == 3

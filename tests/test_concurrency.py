"""Real concurrency against Postgres: separate threads, separate connections, real commits."""

import threading
import time
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from django.db import connection, transaction

from ledger import reports, services
from ledger.models import AuditEvent, JournalEntry, JournalLine

from .conftest import ACCOUNTS, cr, dr, entry

pytestmark = pytest.mark.django_db(transaction=True)
D = date(2025, 3, 1)


@pytest.fixture
def chart(transactional_db):
    for code, name, t, c in ACCOUNTS:
        services.create_account(code=code, name=name, type=t, is_contra=c, actor="t")


def run_concurrently(fn: Callable[[int], object], n: int) -> list[Any]:
    """Run fn(i) in n threads released at the same moment. Returns results or exceptions."""
    barrier = threading.Barrier(n)
    results: list[Any] = [None] * n

    def worker(i: int) -> None:
        try:
            barrier.wait()
            results[i] = fn(i)
        except Exception as exc:
            results[i] = exc
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def test_same_idempotency_key_posts_exactly_once(chart):
    data = entry(D, dr("6100", 100), cr("1000", 100))
    results = run_concurrently(
        lambda i: services.post_entry(data, idempotency_key="race", actor=f"w{i}"), 10
    )
    assert all(isinstance(r, services.PostResult) for r in results), results
    assert sum(r.created for r in results) == 1
    assert len({r.entry.pk for r in results}) == 1
    assert JournalEntry.objects.count() == 1
    assert JournalLine.objects.count() == 2
    assert AuditEvent.objects.filter(action="entry.posted").count() == 1


def test_different_keys_post_in_parallel(chart):
    results = run_concurrently(
        lambda i: services.post_entry(
            entry(D, dr("6100", 100 + i), cr("1000", 100 + i)), idempotency_key=f"k{i}", actor="t"
        ),
        12,
    )
    assert all(isinstance(r, services.PostResult) and r.created for r in results), results
    assert JournalEntry.objects.count() == 12
    assert reports.trial_balance(D).balanced


def test_concurrent_reversals_with_distinct_keys_only_one_wins(chart):
    e = services.post_entry(
        entry(D, dr("6100", 100), cr("1000", 100)), idempotency_key="o", actor="t"
    ).entry
    results = run_concurrently(
        lambda i: services.reverse_entry(e.pk, entry_date=D, actor="t", idempotency_key=f"r{i}"),
        6,
    )
    wins = [r for r in results if isinstance(r, services.PostResult)]
    losses = [r for r in results if isinstance(r, services.AlreadyReversed)]
    assert len(wins) == 1 and len(losses) == 5, results
    assert JournalEntry.objects.filter(reverses=e).count() == 1


def test_concurrent_reversals_with_default_key_replay(chart):
    e = services.post_entry(
        entry(D, dr("6100", 100), cr("1000", 100)), idempotency_key="o", actor="t"
    ).entry
    results = run_concurrently(lambda i: services.reverse_entry(e.pk, entry_date=D, actor="t"), 6)
    assert all(isinstance(r, services.PostResult) for r in results), results
    assert sum(r.created for r in results) == 1
    assert JournalEntry.objects.filter(reverses=e).count() == 1


def test_close_waits_for_in_flight_post_and_blocks_later_ones(chart):
    """A post holds the shared ledger lock; close needs it exclusively, so it waits for the post
    to commit. Once the close commits, posts into the closed range fail."""
    post_started = threading.Event()
    release_post = threading.Event()
    close_done = threading.Event()
    errors: list[BaseException] = []

    def slow_post() -> None:
        try:
            with transaction.atomic():
                services.post_entry(
                    entry(D, dr("6100", 100), cr("1000", 100)), idempotency_key="slow", actor="t"
                )
                post_started.set()
                release_post.wait(10)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            connection.close()

    def closer() -> None:
        try:
            post_started.wait(10)
            services.close_period(date(2025, 3, 31), actor="t")
            close_done.set()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            connection.close()

    t1, t2 = threading.Thread(target=slow_post), threading.Thread(target=closer)
    t1.start()
    t2.start()
    assert post_started.wait(10)
    time.sleep(0.5)
    assert not close_done.is_set(), "close must wait for the in-flight post"
    release_post.set()
    t1.join(10)
    t2.join(10)
    assert not errors, errors
    assert close_done.is_set()
    assert JournalEntry.objects.filter(idempotency_key="slow").exists()
    with pytest.raises(services.PeriodClosed):
        services.post_entry(
            entry(D, dr("6100", 1), cr("1000", 1)), idempotency_key="late", actor="t"
        )


def test_one_sided_raw_insert_fails_at_commit(chart):
    """Without SET CONSTRAINTS IMMEDIATE, the deferred trigger fires at COMMIT and rolls the
    whole transaction back."""
    from django.db import IntegrityError

    with (
        pytest.raises(IntegrityError, match="at least 2"),
        transaction.atomic(),
        connection.cursor() as cur,
    ):
        cur.execute(
            "INSERT INTO ledger_journalentry (entry_date, memo, reference, idempotency_key, "
            "request_hash, posted_at, posted_by) VALUES ('2025-03-01', 'raw', '', 'raw', '', "
            "now(), 'sql') RETURNING id"
        )
        eid = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO ledger_journalline (entry_id, account_id, debit_cents, credit_cents, "
            "memo) SELECT %s, id, 500, 0, '' FROM ledger_account WHERE code = '6100'",
            [eid],
        )
    assert not JournalEntry.objects.exists()

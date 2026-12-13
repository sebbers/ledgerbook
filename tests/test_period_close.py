from datetime import date

import pytest

from ledger import services
from ledger.models import AuditEvent, PeriodClose

from .conftest import cr, dr


def test_close_locks_dates_on_and_before(post):
    post(date(2025, 1, 15), dr("6100", 100), cr("1000", 100))
    services.close_period(date(2025, 1, 31), actor="t", note="January")
    for blocked in (date(2025, 1, 31), date(2025, 1, 1), date(2024, 12, 31)):
        with pytest.raises(services.PeriodClosed):
            post(blocked, dr("6100", 1), cr("1000", 1))
    post(date(2025, 2, 1), dr("6100", 1), cr("1000", 1))  # first open day is fine
    assert services.closed_through() == date(2025, 1, 31)


def test_close_only_moves_forward(accounts):
    services.close_period(date(2025, 3, 31), actor="t")
    for earlier in (date(2025, 3, 31), date(2025, 2, 28)):
        with pytest.raises(services.PeriodClosed, match="must be later"):
            services.close_period(earlier, actor="t")
    services.close_period(date(2025, 4, 30), actor="t")
    assert services.closed_through() == date(2025, 4, 30)
    assert PeriodClose.objects.count() == 2


def test_close_is_audited(accounts):
    c = services.close_period(date(2025, 1, 31), actor="bob", note="Jan")
    ev = AuditEvent.objects.get(action="period.closed")
    assert (ev.actor, ev.object_id, ev.data["closed_through"]) == ("bob", c.pk, "2025-01-31")


def test_nothing_closed_initially(db):
    assert services.closed_through() is None

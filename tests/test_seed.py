from datetime import date

from django.core.management import call_command

from ledger import reports
from ledger.models import Account, JournalEntry, PeriodClose
from ledger.seed import CHART_OF_ACCOUNTS, build_plan


def test_plan_is_deterministic_and_balanced():
    a, b = build_plan(2025), build_plan(2025)
    assert [k for k, _ in a.entries] == [k for k, _ in b.entries]
    assert len({k for k, _ in a.entries}) == len(a.entries)  # keys are unique
    for _, e in a.entries:
        assert sum(ln.debit_cents for ln in e.lines) == sum(ln.credit_cents for ln in e.lines)
        assert all((ln.debit_cents > 0) != (ln.credit_cents > 0) for ln in e.lines)
        assert e.entry_date.year == 2025


def test_seed_command_builds_a_year_that_ties_out(db, capsys):
    call_command("seed_demo", "--year", "2025")
    out = capsys.readouterr().out
    assert "closed through: 2025-11-30" in out
    assert Account.objects.count() == len(CHART_OF_ACCOUNTS)
    n = JournalEntry.objects.count()
    assert n > 500

    tb = reports.trial_balance(date(2025, 12, 31))
    bs = reports.balance_sheet(date(2025, 12, 31))
    pl = reports.income_statement(date(2025, 1, 1), date(2025, 12, 31))
    assert tb.balanced and bs.balanced
    assert pl.income.total_cents > 0 and pl.expense.total_cents > 0
    for month_end in (date(2025, m, 28) for m in range(1, 13)):
        assert reports.balance_sheet(month_end).balanced
    cash = Account.objects.get(code="1000")
    led = reports.account_ledger(cash.pk, date(2025, 1, 1), date(2025, 12, 31))
    assert min(r["balance_cents"] for r in led.rows) >= 0, "seeded cash never goes negative"

    # second run replays every entry
    call_command("seed_demo", "--year", "2025")
    assert "entries created: 0" in capsys.readouterr().out
    assert JournalEntry.objects.count() == n
    assert PeriodClose.objects.count() == 1


def test_seed_without_close_or_user(db, django_user_model):
    call_command("seed_demo", "--no-close", "--no-demo-user")
    assert not PeriodClose.objects.exists()
    assert not django_user_model.objects.filter(username="demo").exists()


def test_seed_creates_demo_login_when_asked(db, django_user_model):
    from ledger.seed import seed

    result = seed(2025, close_through=None, demo_user=True)
    assert result.closed_through is None and result.reversals == 1
    user = django_user_model.objects.get(username="demo")
    assert user.check_password("demo") and user.is_superuser


def test_seed_command_mentions_demo_login_in_debug(db, capsys, settings, monkeypatch):
    import ledger.management.commands.seed_demo as cmd

    settings.DEBUG = True
    monkeypatch.setattr(cmd, "seed", lambda *a, **k: _FakeResult())
    call_command("seed_demo", "--no-close")
    assert "demo / demo" in capsys.readouterr().out


class _FakeResult:
    accounts_created = entries_created = entries_replayed = reversals = 0
    closed_through = None

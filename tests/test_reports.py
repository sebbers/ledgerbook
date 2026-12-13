import random
from datetime import date, timedelta

import pytest

from ledger import reports, services
from ledger.models import Account

from .conftest import ACCOUNTS, cr, dr, entry


@pytest.fixture
def small_business(post):
    """A tiny, hand-checkable set of books."""
    post(date(2025, 1, 1), dr("1000", 10_000_00), cr("3000", 10_000_00), memo="Capital")
    post(
        date(2025, 1, 5),
        dr("1000", 2_000_00),
        dr("1100", 500_00),
        cr("4000", 2_500_00),
        memo="Sales",
    )
    post(date(2025, 1, 10), dr("4900", 100_00), cr("1000", 100_00), memo="Refund")
    post(date(2025, 1, 31), dr("6100", 1_200_00), cr("2000", 1_200_00), memo="Rent on account")
    post(date(2025, 1, 31), dr("6400", 50_00), cr("1510", 50_00), memo="Depreciation")
    post(date(2025, 2, 1), dr("3100", 300_00), cr("1000", 300_00), memo="Draw")
    post(date(2025, 2, 15), dr("1000", 400_00), cr("4000", 400_00), memo="Feb sales")


def test_trial_balance(small_business):
    tb = reports.trial_balance(date(2025, 1, 31))
    rows = {r["code"]: (r["debit_cents"], r["credit_cents"]) for r in tb.rows}
    assert rows == {
        "1000": (11_900_00, 0),
        "1100": (500_00, 0),
        "1510": (0, 50_00),
        "2000": (0, 1_200_00),
        "3000": (0, 10_000_00),
        "4000": (0, 2_500_00),
        "4900": (100_00, 0),
        "6100": (1_200_00, 0),
        "6400": (50_00, 0),
    }
    assert tb.total_debits == tb.total_credits == 13_750_00
    assert tb.balanced
    assert [r["code"] for r in tb.rows] == sorted(rows)


def test_trial_balance_empty_ledger(accounts):
    tb = reports.trial_balance(date(2025, 1, 31))
    assert tb.rows == [] and tb.total_debits == tb.total_credits == 0 and tb.balanced


def test_income_statement(small_business):
    pl = reports.income_statement(date(2025, 1, 1), date(2025, 1, 31))
    assert [(r["code"], r["amount_cents"]) for r in pl.income.rows] == [
        ("4000", 2_500_00),
        ("4900", -100_00),  # contra income shows negative in its section
    ]
    assert pl.income.total_cents == 2_400_00
    assert [(r["code"], r["amount_cents"]) for r in pl.expense.rows] == [
        ("6100", 1_200_00),
        ("6400", 50_00),
    ]
    assert pl.expense.total_cents == 1_250_00
    assert pl.net_income_cents == 1_150_00
    feb = reports.income_statement(date(2025, 2, 1), date(2025, 2, 28))
    assert feb.net_income_cents == 400_00 and feb.expense.total_cents == 0


def test_income_statement_empty_range(small_business):
    pl = reports.income_statement(date(2030, 1, 1), date(2030, 12, 31))
    assert pl.income.rows == [] and pl.net_income_cents == 0


def test_balance_sheet_ties_out(small_business):
    bs = reports.balance_sheet(date(2025, 2, 28))
    assets = {r["code"]: r["amount_cents"] for r in bs.assets.rows}
    assert assets == {"1000": 12_000_00, "1100": 500_00, "1510": -50_00}
    assert bs.assets.total_cents == 12_450_00
    assert bs.liabilities.total_cents == 1_200_00
    equity = {r["name"]: r["amount_cents"] for r in bs.equity.rows}
    assert equity == {
        "Owner's Capital": 10_000_00,
        "Owner's Draws": -300_00,
        reports.RETAINED_EARNINGS_LABEL: 1_550_00,
    }
    assert bs.equity.total_cents == 11_250_00
    assert bs.balanced
    assert bs.assets.total_cents == bs.liabilities_and_equity_cents


def test_balance_sheet_before_any_activity(small_business):
    bs = reports.balance_sheet(date(2024, 12, 31))
    assert bs.assets.total_cents == 0 and bs.balanced


def test_account_ledger_running_balance(small_business, accounts):
    led = reports.account_ledger(accounts["1000"].pk, date(2025, 1, 6), date(2025, 2, 28))
    assert led.opening_cents == 12_000_00  # capital + Jan 5 cash sales
    assert [(r["memo"], r["balance_cents"]) for r in led.rows] == [
        ("Refund", 11_900_00),
        ("Draw", 11_600_00),
        ("Feb sales", 12_000_00),
    ]
    assert led.closing_cents == 12_000_00
    # credit-normal account runs in the credit direction
    ap = reports.account_ledger(accounts["2000"].pk, date(2025, 1, 1), date(2025, 12, 31))
    assert [r["balance_cents"] for r in ap.rows] == [1_200_00]


def test_account_ledger_empty_range(small_business, accounts):
    led = reports.account_ledger(accounts["1000"].pk, date(2025, 3, 1), date(2025, 3, 31))
    assert led.rows == [] and led.opening_cents == led.closing_cents == 12_000_00


def test_monthly_net_income_includes_empty_months(small_business):
    months = reports.monthly_net_income(date(2025, 1, 1), date(2025, 4, 30))
    assert [(m["month"].month, m["net_cents"]) for m in months] == [
        (1, 1_150_00),
        (2, 400_00),
        (3, 0),
        (4, 0),
    ]
    assert months[0]["income_cents"] == 2_400_00 and months[0]["expense_cents"] == 1_250_00


def test_account_balances_normal_direction(small_business, accounts):
    bal = reports.account_balances(date(2025, 12, 31))
    assert bal[accounts["1000"].pk] == 12_000_00
    assert bal[accounts["4000"].pk] == 2_900_00
    assert bal[accounts["1510"].pk] == 50_00  # contra asset: credit-normal, positive


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_random_books_always_tie_out(accounts, seed):
    """Property check: for any set of balanced entries, every report agrees with every other."""
    rng = random.Random(seed)
    codes = [c for c, *_ in ACCOUNTS]
    start = date(2025, 1, 1)
    for i in range(120):
        n_debits, n_credits = rng.randint(1, 3), rng.randint(1, 3)
        amounts = [rng.randint(1, 500_000) for _ in range(n_debits)]
        total = sum(amounts)
        cuts = sorted(rng.sample(range(1, total), n_credits - 1)) if total > n_credits else []
        credits = [b - a for a, b in zip([0, *cuts], [*cuts, total], strict=True)]
        lines = [dr(rng.choice(codes), a) for a in amounts]
        lines += [cr(rng.choice(codes), a) for a in credits if a > 0]
        if len(lines) < 2:
            continue
        when = start + timedelta(days=rng.randrange(365))
        services.post_entry(entry(when, *lines), idempotency_key=f"r{seed}-{i}", actor="t")

    for as_of in (date(2025, 3, 31), date(2025, 8, 15), date(2025, 12, 31)):
        tb = reports.trial_balance(as_of)
        bs = reports.balance_sheet(as_of)
        pl = reports.income_statement(date.min, as_of)
        assert tb.balanced, as_of
        assert bs.balanced, as_of
        retained = next(r for r in bs.equity.rows if r["code"] == "")
        assert retained["amount_cents"] == pl.net_income_cents
        # sum of monthly P&L equals the P&L for the year
    months = reports.monthly_net_income(start, date(2025, 12, 31))
    assert (
        sum(m["net_cents"] for m in months)
        == reports.income_statement(start, date(2025, 12, 31)).net_income_cents
    )
    assert Account.objects.count() == len(ACCOUNTS)

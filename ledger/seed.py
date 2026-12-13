"""Generate a realistic year of books for a fictional bicycle repair shop.

Deterministic (seeded RNG) and idempotent: every entry carries an idempotency key derived from
its position in the year, so running the seed twice replays instead of double-posting.
"""

from __future__ import annotations

import calendar
import random
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction

from . import services
from .models import Account
from .money import allocate, apply_rate
from .services import EntryInput, LineInput

ACTOR = "seed"

# (code, name, type, is_contra)
CHART_OF_ACCOUNTS: list[tuple[str, str, str, bool]] = [
    ("1000", "Operating Cash", "asset", False),
    ("1100", "Accounts Receivable", "asset", False),
    ("1200", "Parts Inventory", "asset", False),
    ("1300", "Prepaid Insurance", "asset", False),
    ("1500", "Shop Equipment", "asset", False),
    ("1510", "Accumulated Depreciation", "asset", True),
    ("2000", "Accounts Payable", "liability", False),
    ("2100", "Sales Tax Payable", "liability", False),
    ("2200", "Payroll Liabilities", "liability", False),
    ("2500", "Equipment Loan", "liability", False),
    ("3000", "Owner's Capital", "equity", False),
    ("3100", "Owner's Draws", "equity", True),
    ("4000", "Repair Labor Revenue", "income", False),
    ("4100", "Parts & Accessories Sales", "income", False),
    ("4900", "Sales Returns & Discounts", "income", True),
    ("5000", "Cost of Parts Sold", "expense", False),
    ("6000", "Wages", "expense", False),
    ("6010", "Payroll Taxes", "expense", False),
    ("6100", "Rent", "expense", False),
    ("6200", "Utilities", "expense", False),
    ("6300", "Insurance", "expense", False),
    ("6400", "Depreciation", "expense", False),
    ("6500", "Card Processing Fees", "expense", False),
    ("6600", "Marketing", "expense", False),
    ("6700", "Interest Expense", "expense", False),
    ("6800", "Software & Subscriptions", "expense", False),
]

SALES_TAX_RATE = Decimal("9.25")  # percent, on parts only (labor is not taxed here)
CARD_FEE_RATE = Decimal("2.9")
PAYROLL_TAX_RATE = Decimal("7.65")
WITHHOLDING_RATE = Decimal("18")
LOAN_RATE_ANNUAL = Decimal("7.2")
COGS_RATIO = Decimal("48")  # parts cost as % of parts revenue
FLEET_CUSTOMERS = ["Northside Courier Co-op", "Riverbend Bike Share", "Campus Cycle Program"]


def d(amount: str) -> int:
    """Dollars string -> cents, for readability of the constants below."""
    return int(Decimal(amount) * 100)


@dataclass
class Plan:
    """Collects entries for the year, each with a stable idempotency key."""

    year: int
    rng: random.Random
    entries: list[tuple[str, EntryInput]] = field(default_factory=list)

    def add(self, key: str, when: date, memo: str, lines: list[LineInput], ref: str = "") -> None:
        self.entries.append((f"seed:{self.year}:{key}", EntryInput(when, memo, lines, ref)))


def dr(code: str, cents: int, memo: str = "") -> LineInput:
    return LineInput(code, debit_cents=cents, memo=memo)


def cr(code: str, cents: int, memo: str = "") -> LineInput:
    return LineInput(code, credit_cents=cents, memo=memo)


def _days(year: int) -> Iterator[date]:
    day = date(year, 1, 1)
    while day.year == year:
        yield day
        day += timedelta(days=1)


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def build_plan(year: int, seed: int = 2025) -> Plan:
    p = Plan(year, random.Random(seed))
    rng = p.rng

    # --- opening: owner capital, equipment on a loan, annual insurance ------------------------
    p.add(
        "open:capital",
        date(year, 1, 1),
        "Owner capital contribution",
        [dr("1000", d("55000")), cr("3000", d("55000"))],
    )
    equipment, loan = d("36000"), d("24000")
    p.add(
        "open:equipment",
        date(year, 1, 3),
        "Purchase shop equipment (truing stands, tools)",
        [dr("1500", equipment), cr("1000", equipment - loan), cr("2500", loan)],
        ref="PO-1001",
    )
    p.add(
        "open:insurance",
        date(year, 1, 5),
        "Annual liability insurance premium",
        [dr("1300", d("4200")), cr("1000", d("4200"))],
        ref="POL-2291",
    )
    p.add(
        "open:inventory",
        date(year, 1, 6),
        "Opening parts inventory",
        [dr("1200", d("9500")), cr("2000", d("9500"))],
        ref="INV-QBP-0001",
    )
    p.add(
        "open:inventory-pay",
        date(year, 2, 5),
        "Pay opening inventory invoice",
        [dr("2000", d("9500")), cr("1000", d("9500"))],
        ref="INV-QBP-0001",
    )

    # --- daily counter sales ------------------------------------------------------------------
    season = {
        1: 0.55,
        2: 0.6,
        3: 0.85,
        4: 1.1,
        5: 1.3,
        6: 1.4,
        7: 1.45,
        8: 1.35,
        9: 1.15,
        10: 0.95,
        11: 0.7,
        12: 0.75,
    }
    sales_tax_by_quarter = [0, 0, 0, 0]
    parts_sold_by_month: dict[int, int] = {}
    for day in _days(year):
        if day.weekday() == 0:  # closed Mondays
            continue
        factor = season[day.month] * (1.25 if day.weekday() >= 5 else 1.0)
        labor = int(rng.gauss(52000, 9000) * factor)
        parts = int(rng.gauss(61000, 12000) * factor)
        labor, parts = max(labor, 5000), max(parts, 4000)
        tax = apply_rate(parts, SALES_TAX_RATE)
        gross = labor + parts + tax
        fee = apply_rate(gross, CARD_FEE_RATE)
        sales_tax_by_quarter[(day.month - 1) // 3] += tax
        parts_sold_by_month[day.month] = parts_sold_by_month.get(day.month, 0) + parts
        p.add(
            f"sales:{day}",
            day,
            "Daily counter sales (card batch)",
            [
                dr("1000", gross - fee, "net card deposit"),
                dr("6500", fee),
                cr("4000", labor),
                cr("4100", parts),
                cr("2100", tax),
            ],
            ref=f"Z-{day:%Y%m%d}",
        )

        if rng.random() < 0.06:
            refund = rng.randrange(2000, 15000)
            # split the refund between the revenue reduction and the tax it carried
            base, tax_part = allocate(refund, [10000, int(SALES_TAX_RATE * 100)])
            p.add(
                f"refund:{day}",
                day,
                "Customer refund / comeback discount",
                [dr("4900", base), dr("2100", tax_part), cr("1000", refund)],
            )

    # --- monthly cycle ------------------------------------------------------------------------
    loan_balance = loan
    monthly_rate = LOAN_RATE_ANNUAL / 100 / 12
    loan_payment = d("745")
    depreciation = equipment // 60  # 5-year straight line
    for month in range(1, 13):
        first, last = date(year, month, 1), _month_end(year, month)
        p.add(
            f"rent:{month}",
            first,
            f"Shop rent {first:%B}",
            [dr("6100", d("3800")), cr("1000", d("3800"))],
            ref=f"LEASE-{month:02d}",
        )
        util = d("310") + rng.randrange(-4000, 9000)
        p.add(
            f"util:{month}",
            date(year, month, 12),
            "Electric, water, internet",
            [dr("6200", util), cr("1000", util)],
        )
        p.add(
            f"software:{month}",
            date(year, month, 3),
            "POS and bookkeeping subscriptions",
            [dr("6800", d("189")), cr("1000", d("189"))],
        )
        p.add(
            f"insurance:{month}",
            last,
            "Insurance expense (1/12 of prepaid)",
            [dr("6300", d("350")), cr("1300", d("350"))],
        )
        p.add(
            f"depr:{month}",
            last,
            "Monthly depreciation, shop equipment",
            [dr("6400", depreciation), cr("1510", depreciation)],
        )

        interest = apply_rate(loan_balance, monthly_rate * 100)
        principal = min(loan_payment - interest, loan_balance)
        loan_balance -= principal
        p.add(
            f"loan:{month}",
            date(year, month, 15),
            "Equipment loan payment",
            [dr("2500", principal), dr("6700", interest), cr("1000", principal + interest)],
            ref=f"LN-{month:02d}",
        )

        # inventory restock on account, paid ~3 weeks later
        restock = d("2600") + apply_rate(
            parts_sold_by_month.get(month, 0), COGS_RATIO * Decimal("0.9")
        )
        p.add(
            f"restock:{month}",
            date(year, month, 8),
            "Parts restock from distributor",
            [dr("1200", restock), cr("2000", restock)],
            ref=f"QBP-{year}{month:02d}",
        )
        pay_day = min(date(year, month, 8) + timedelta(days=21), date(year, 12, 31))
        p.add(
            f"ap-pay:{month}",
            pay_day,
            "Pay distributor invoice",
            [dr("2000", restock), cr("1000", restock)],
            ref=f"QBP-{year}{month:02d}",
        )

        cogs = apply_rate(parts_sold_by_month.get(month, 0), COGS_RATIO)
        p.add(
            f"cogs:{month}",
            last,
            "Cost of parts sold (monthly inventory count)",
            [dr("5000", cogs), cr("1200", cogs)],
        )

        # fleet service invoices on 30-day terms
        for i, customer in enumerate(FLEET_CUSTOMERS):
            if rng.random() < 0.7:
                amount = rng.randrange(80000, 260000)
                inv_date = date(year, month, 20 + i)
                ref = f"INV-{year}{month:02d}{i + 1}"
                p.add(
                    f"fleet:{month}:{i}",
                    inv_date,
                    f"Fleet service invoice - {customer}",
                    [dr("1100", amount), cr("4000", amount)],
                    ref=ref,
                )
                paid = inv_date + timedelta(days=rng.randrange(18, 40))
                if paid.year == year:
                    p.add(
                        f"fleet-pay:{month}:{i}",
                        paid,
                        f"Payment received - {customer}",
                        [dr("1000", amount), cr("1100", amount)],
                        ref=ref,
                    )

        if month in (3, 5, 9, 11):
            mkt = rng.randrange(40000, 120000)
            p.add(
                f"marketing:{month}",
                date(year, month, 10),
                "Local ads and event sponsorship",
                [dr("6600", mkt), cr("1000", mkt)],
            )

        draw = d("2500")
        p.add(f"draw:{month}", last, "Owner draw", [dr("3100", draw), cr("1000", draw)])

        # sales tax for the previous quarter is remitted in the first month of the next one
        if month in (1, 4, 7, 10) and month > 1:
            q = (month - 1) // 3 - 1
            p.add(
                f"salestax:{q + 1}",
                date(year, month, 25),
                f"Remit Q{q + 1} sales tax",
                [dr("2100", sales_tax_by_quarter[q]), cr("1000", sales_tax_by_quarter[q])],
            )

    # --- biweekly payroll ---------------------------------------------------------------------
    pay_date = date(year, 1, 9)
    accrued_by_month: dict[int, int] = {}
    n = 0
    while pay_date.year == year:
        n += 1
        gross = d("6400") + (d("1800") if 4 <= pay_date.month <= 9 else 0)
        withheld = apply_rate(gross, WITHHOLDING_RATE)
        employer_tax = apply_rate(gross, PAYROLL_TAX_RATE)
        p.add(
            f"payroll:{n}",
            pay_date,
            f"Payroll run {n}",
            [
                dr("6000", gross),
                dr("6010", employer_tax),
                cr("1000", gross - withheld, "net pay"),
                cr("2200", withheld + employer_tax, "withholding + employer taxes"),
            ],
            ref=f"PR-{n:02d}",
        )
        accrued_by_month[pay_date.month] = (
            accrued_by_month.get(pay_date.month, 0) + withheld + employer_tax
        )
        pay_date += timedelta(days=14)
    for month, amount in accrued_by_month.items():
        if month < 12:
            p.add(
                f"payroll-remit:{month}",
                date(year, month + 1, 10),
                "Remit payroll taxes",
                [dr("2200", amount), cr("1000", amount)],
            )

    p.entries.sort(key=lambda item: (item[1].entry_date, item[0]))
    return p


@dataclass
class SeedResult:
    accounts_created: int
    entries_created: int
    entries_replayed: int
    reversals: int
    closed_through: date | None


def seed(year: int, *, close_through: date | None, demo_user: bool) -> SeedResult:
    created_accounts = 0
    with transaction.atomic():
        existing = set(Account.objects.values_list("code", flat=True))
        for code, name, type_, contra in CHART_OF_ACCOUNTS:
            if code not in existing:
                services.create_account(
                    code=code, name=name, type=type_, is_contra=contra, actor=ACTOR
                )
                created_accounts += 1

    plan = build_plan(year)
    created = replayed = 0
    locked = services.closed_through()
    # On a re-run, entries in closed periods are replays: post_entry checks the idempotency
    # key before the period lock, so it returns the existing entry instead of failing.
    for key, entry in plan.entries:
        result = services.post_entry(entry, idempotency_key=key, actor=ACTOR)
        created += result.created
        replayed += not result.created

    # A realistic correction: a duplicated utility bill, reversed a few days later.
    reversals = 0
    dup_key = f"seed:{year}:util-duplicate"
    dup = services.post_entry(
        EntryInput(
            date(year, 6, 12),
            "Electric, water, internet (duplicate import)",
            [dr("6200", d("342.18")), cr("1000", d("342.18"))],
        ),
        idempotency_key=dup_key,
        actor=ACTOR,
    )
    rev = services.reverse_entry(
        dup.entry.pk,
        entry_date=date(year, 6, 14),
        actor=ACTOR,
        memo="Reverse duplicated utility bill",
        idempotency_key=f"{dup_key}:reversal",
    )
    reversals += rev.created

    if close_through is not None and (locked is None or close_through > locked):
        services.close_period(close_through, actor=ACTOR, note="Seed: month-end close")
    if demo_user:
        user_model = get_user_model()
        if not user_model.objects.filter(username="demo").exists():
            user_model.objects.create_superuser("demo", "", "demo")
    return SeedResult(created_accounts, created, replayed, reversals, services.closed_through())

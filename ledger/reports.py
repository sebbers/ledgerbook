"""Financial reports, computed in Postgres with aggregates, GROUPING SETS and window functions.

Python only shapes the rows; every sum, subtotal and running balance comes from SQL.
Sign conventions:
* Trial balance shows each account's net balance in a debit or a credit column.
* P&L shows income as credits - debits and expenses as debits - credits, so a contra
  account (e.g. sales returns) shows as a negative inside its section.
* Balance sheet shows assets as debits - credits; liabilities and equity as credits - debits.
  Equity includes cumulative net income ("retained earnings") because closing a period locks
  it but does not post closing entries.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from django.db import connection


def _fetch(sql: str, params: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    with connection.cursor() as cur:
        cur.execute(sql, params)
        cols = [c.name for c in cur.description or []]
        return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]


# Lines joined to their entry, filtered by date, as a reusable SQL fragment. It is a constant
# spliced into the queries below with an f-string; every value is a bound parameter, so no
# user input ever reaches the SQL text (S608 is silenced for this file in pyproject.toml).
_LINES_BETWEEN = """
    SELECT l.account_id, l.debit_cents, l.credit_cents
      FROM ledger_journalline l
      JOIN ledger_journalentry e ON e.id = l.entry_id
     WHERE e.entry_date >= %(start)s AND e.entry_date <= %(end)s
"""


@dataclass(frozen=True)
class TrialBalance:
    as_of: date
    rows: list[dict[str, Any]]
    total_debits: int
    total_credits: int

    @property
    def balanced(self) -> bool:
        return self.total_debits == self.total_credits


def trial_balance(as_of: date) -> TrialBalance:
    sql = f"""
    WITH per_account AS (
        SELECT a.id, a.code, a.name, a.type, a.normal_balance,
               coalesce(sum(l.debit_cents), 0) - coalesce(sum(l.credit_cents), 0) AS net
          FROM ledger_account a
          LEFT JOIN ({_LINES_BETWEEN}) l ON l.account_id = a.id
         GROUP BY a.id
    )
    SELECT code, name, type, normal_balance,
           coalesce(sum(greatest(net, 0)), 0)::bigint AS debit_cents,
           coalesce(sum(greatest(-net, 0)), 0)::bigint AS credit_cents,
           grouping(code) = 1 AS is_total
      FROM per_account
     WHERE net <> 0
     GROUP BY GROUPING SETS ((code, name, type, normal_balance), ())
     ORDER BY is_total, code
    """
    rows = _fetch(sql, {"start": date.min, "end": as_of})
    total = next((r for r in rows if r["is_total"]), None)
    detail = [r for r in rows if not r["is_total"]]
    return TrialBalance(
        as_of=as_of,
        rows=detail,
        total_debits=total["debit_cents"] if total else 0,
        total_credits=total["credit_cents"] if total else 0,
    )


@dataclass(frozen=True)
class Section:
    type: str
    rows: list[dict[str, Any]]
    total_cents: int


@dataclass(frozen=True)
class IncomeStatement:
    start: date
    end: date
    income: Section
    expense: Section
    net_income_cents: int


def income_statement(start: date, end: date) -> IncomeStatement:
    sql = f"""
    WITH per_account AS (
        SELECT a.code, a.name, a.type,
               coalesce(sum(l.credit_cents), 0) - coalesce(sum(l.debit_cents), 0) AS cr_minus_dr
          FROM ledger_account a
          JOIN ({_LINES_BETWEEN}) l ON l.account_id = a.id
         WHERE a.type IN ('income', 'expense')
         GROUP BY a.id
    )
    SELECT type, code, name,
           sum(CASE WHEN type = 'income' THEN cr_minus_dr ELSE -cr_minus_dr END)::bigint
               AS amount_cents,
           sum(cr_minus_dr)::bigint AS net_cents,
           grouping(type) AS type_rollup,
           grouping(code) AS code_rollup
      FROM per_account
     GROUP BY GROUPING SETS ((type, code, name), (type), ())
     ORDER BY type_rollup, type DESC, code_rollup, code
    """
    rows = _fetch(sql, {"start": start, "end": end})
    sections: dict[str, Section] = {}
    for kind in ("income", "expense"):
        detail = [r for r in rows if r["type"] == kind and not r["code_rollup"]]
        subtotal = next(
            (r for r in rows if r["type"] == kind and r["code_rollup"] and not r["type_rollup"]),
            None,
        )
        sections[kind] = Section(kind, detail, subtotal["amount_cents"] if subtotal else 0)
    grand = next((r for r in rows if r["type_rollup"]), None)
    return IncomeStatement(
        start=start,
        end=end,
        income=sections["income"],
        expense=sections["expense"],
        net_income_cents=grand["net_cents"] if grand and grand["net_cents"] is not None else 0,
    )


@dataclass(frozen=True)
class BalanceSheet:
    as_of: date
    assets: Section
    liabilities: Section
    equity: Section

    @property
    def liabilities_and_equity_cents(self) -> int:
        return self.liabilities.total_cents + self.equity.total_cents

    @property
    def balanced(self) -> bool:
        return self.assets.total_cents == self.liabilities_and_equity_cents


RETAINED_EARNINGS_LABEL = "Retained earnings (cumulative net income)"


def balance_sheet(as_of: date) -> BalanceSheet:
    sql = f"""
    WITH per_account AS (
        SELECT a.code, a.name, a.type,
               coalesce(sum(l.credit_cents), 0) - coalesce(sum(l.debit_cents), 0) AS cr_minus_dr
          FROM ledger_account a
          LEFT JOIN ({_LINES_BETWEEN}) l ON l.account_id = a.id
         GROUP BY a.id
    ),
    sheet AS (
        SELECT type, code, name,
               CASE WHEN type = 'asset' THEN -cr_minus_dr ELSE cr_minus_dr END AS amount
          FROM per_account
         WHERE type IN ('asset', 'liability', 'equity') AND cr_minus_dr <> 0
        UNION ALL
        SELECT 'equity', '', %(re_label)s, coalesce(sum(cr_minus_dr), 0)
          FROM per_account
         WHERE type IN ('income', 'expense')
    )
    SELECT type, code, name, sum(amount)::bigint AS amount_cents, grouping(code) AS code_rollup
      FROM sheet
     GROUP BY GROUPING SETS ((type, code, name), (type))
     ORDER BY type, code_rollup, code = '', code
    """
    rows = _fetch(sql, {"start": date.min, "end": as_of, "re_label": RETAINED_EARNINGS_LABEL})

    def section(kind: str) -> Section:
        detail = [r for r in rows if r["type"] == kind and not r["code_rollup"]]
        subtotal = next((r for r in rows if r["type"] == kind and r["code_rollup"]), None)
        return Section(kind, detail, subtotal["amount_cents"] if subtotal else 0)

    return BalanceSheet(
        as_of=as_of,
        assets=section("asset"),
        liabilities=section("liability"),
        equity=section("equity"),
    )


@dataclass(frozen=True)
class AccountLedger:
    opening_cents: int
    closing_cents: int
    rows: list[dict[str, Any]]


def account_ledger(account_id: int, start: date, end: date) -> AccountLedger:
    """Every posting to one account with a running balance in the account's normal direction.

    The running balance is a window SUM over all history up to `end`; rows before `start` are
    filtered out afterwards so the first visible row already includes the opening balance.
    """
    sql = """
    WITH postings AS (
        SELECT e.id AS entry_id, e.entry_date, e.memo, e.reference, l.id AS line_id,
               l.debit_cents, l.credit_cents,
               CASE a.normal_balance
                    WHEN 'debit' THEN l.debit_cents - l.credit_cents
                    ELSE l.credit_cents - l.debit_cents END AS delta
          FROM ledger_journalline l
          JOIN ledger_journalentry e ON e.id = l.entry_id
          JOIN ledger_account a ON a.id = l.account_id
         WHERE l.account_id = %(account_id)s AND e.entry_date <= %(end)s
    ),
    running AS (
        SELECT *,
               sum(delta) OVER (ORDER BY entry_date, entry_id, line_id
                                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)::bigint
                   AS balance_cents
          FROM postings
    )
    SELECT entry_id, entry_date, memo, reference, debit_cents, credit_cents, balance_cents,
           (SELECT coalesce(sum(delta), 0) FROM postings WHERE entry_date < %(start)s)::bigint
               AS opening_cents
      FROM running
     WHERE entry_date >= %(start)s
     ORDER BY entry_date, entry_id, line_id
    """
    rows = _fetch(sql, {"account_id": account_id, "start": start, "end": end})
    if rows:
        opening = rows[0]["opening_cents"]
        closing = rows[-1]["balance_cents"]
    else:
        opening_rows = _fetch(
            """
            SELECT coalesce(sum(CASE a.normal_balance
                                    WHEN 'debit' THEN l.debit_cents - l.credit_cents
                                    ELSE l.credit_cents - l.debit_cents END), 0)::bigint AS bal
              FROM ledger_journalline l
              JOIN ledger_journalentry e ON e.id = l.entry_id
              JOIN ledger_account a ON a.id = l.account_id
             WHERE l.account_id = %(account_id)s AND e.entry_date < %(start)s
            """,
            {"account_id": account_id, "start": start},
        )
        opening = closing = opening_rows[0]["bal"]
    for r in rows:
        del r["opening_cents"]
    return AccountLedger(opening_cents=opening, closing_cents=closing, rows=rows)


def account_balances(as_of: date) -> dict[int, int]:
    """Balance of every account in its normal direction, keyed by account id."""
    rows = _fetch(
        f"""
        SELECT a.id,
               (CASE a.normal_balance WHEN 'debit' THEN 1 ELSE -1 END
                * (coalesce(sum(l.debit_cents), 0) - coalesce(sum(l.credit_cents), 0)))::bigint
                   AS balance
          FROM ledger_account a
          LEFT JOIN ({_LINES_BETWEEN}) l ON l.account_id = a.id
         GROUP BY a.id
        """,
        {"start": date.min, "end": as_of},
    )
    return {r["id"]: r["balance"] for r in rows}


def monthly_net_income(start: date, end: date) -> list[dict[str, Any]]:
    """Income, expense and net income per calendar month, including empty months."""
    return _fetch(
        """
        WITH months AS (
            SELECT generate_series(date_trunc('month', %(start)s::date),
                                   date_trunc('month', %(end)s::date),
                                   interval '1 month')::date AS month
        ),
        flows AS (
            SELECT date_trunc('month', e.entry_date)::date AS month, a.type,
                   sum(l.credit_cents - l.debit_cents) AS cr_minus_dr
              FROM ledger_journalline l
              JOIN ledger_journalentry e ON e.id = l.entry_id
              JOIN ledger_account a ON a.id = l.account_id
             WHERE a.type IN ('income', 'expense')
               AND e.entry_date BETWEEN %(start)s AND %(end)s
             GROUP BY 1, 2
        )
        SELECT m.month,
               coalesce(sum(f.cr_minus_dr) FILTER (WHERE f.type = 'income'), 0)::bigint
                   AS income_cents,
               coalesce(-sum(f.cr_minus_dr) FILTER (WHERE f.type = 'expense'), 0)::bigint
                   AS expense_cents,
               coalesce(sum(f.cr_minus_dr), 0)::bigint AS net_cents
          FROM months m
          LEFT JOIN flows f ON f.month = m.month
         GROUP BY m.month
         ORDER BY m.month
        """,
        {"start": start, "end": end},
    )

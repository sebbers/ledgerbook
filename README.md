# Ledgerbook

Small-business bookkeeping on a proper double-entry core, built with **Django 5, Django REST
Framework and PostgreSQL**.

It keeps a chart of accounts and an append-only journal. It produces a trial balance, a P&L and a
balance sheet, all computed in SQL. Postgres itself enforces the bookkeeping rules: balanced
entries, immutable history, locked periods. It does not rely on the application to get them right.

A seed command generates a realistic year for a fictional bicycle repair shop. It has about 560
entries: daily card sales with sales tax and processing fees, fleet invoices on 30-day terms,
biweekly payroll with withholding, rent, an equipment loan amortized into principal and interest,
monthly depreciation against a contra account, owner draws, a reversed duplicate bill and a
month-end close.

## Why this exists

Ledgerbook isn't based on a work problem. I built it to go deeper on Django, Django REST Framework and double-entry bookkeeping; I haven't used Django or DRF in production. The domain sits next to the payments and billing work I do at Digital Anarchy, so it was a way to learn a new framework on a problem where I could judge the results.

> **How this was built:** the code, tests and docs in this repository were written by AI coding
> agents (Claude), working from my direction on scope, design and review. I chose the domain and
> design constraints and checked the results; I did not hand-write the code.

## What's in it

| Area | Details |
| --- | --- |
| Chart of accounts | Asset / liability / equity / income / expense. Each account stores its normal balance, derived from its type. Contra accounts (accumulated depreciation, owner's draws, sales returns) flip it. A DB check constraint keeps type and normal balance consistent. |
| Journal | Entries with 2–500 lines. Each line is a debit *or* a credit in integer cents. Entries balance, and they are append-only. |
| Idempotent posting | Every post carries an idempotency key. Repeating a request replays the original entry. Reusing a key with a different payload is a `409`. |
| Reversals | Mistakes are fixed by posting a mirror-image entry, never by editing. An entry can be reversed exactly once. |
| Period close | Closing through a date locks everything on or before it. Closes only move forward. |
| Audit log | Every account change, post, reversal and close is written in the same transaction as the change. The log itself is append-only. |
| Reports | Trial balance, income statement, balance sheet and per-account ledger with running balance. Also a monthly income/expense series. |
| API | DRF endpoints for accounts, entries, reversals, periods, audit events and reports. |
| UI | Server-rendered Django templates and htmx: overview, chart of accounts, account ledgers, journal search, entry detail with a reverse button, reports, period close, audit log. |

## Design decisions

### Why double-entry

Every entry is a set of debits and credits that sum to zero. As a result, the books always
balance as a whole: assets = liabilities + equity at every point in time. Every number on a
report can also be traced back to the entries that produced it. A single-column "transactions"
table can't give you either guarantee. Instead you end up reconciling it after the fact.

### How balance is enforced: twice

1. **Domain layer** (`ledger/services.py`). `validate_lines` rejects:
   - fewer than two lines;
   - a line that is both or neither debit and credit;
   - non-positive amounts;
   - unknown or inactive accounts;
   - debits ≠ credits.

   These checks produce clean 400s.
2. **Database** (`ledger/migrations/0002_ledger_triggers.py`):
   - `CHECK` constraints:
     - a line is a debit xor a credit;
     - normal balance matches the account type.
   - A `DEFERRABLE INITIALLY DEFERRED` **constraint trigger** on entries and lines. At commit it
     requires ≥ 2 lines and `sum(debit) = sum(credit)` per entry. It is deferred because an
     entry's lines are inserted one statement after the entry itself. The service runs
     `SET CONSTRAINTS … IMMEDIATE` right after inserting, so a violation surfaces inside the
     call, then switches back to `DEFERRED` for the next post in the same transaction.
     A test caught that last detail.
   - Triggers that reject `UPDATE`/`DELETE` on entries, lines, period closes and the audit log.
   - A trigger that rejects entries (or new lines on old entries) dated inside a closed period.
   - A trigger that rejects a period close that doesn't move forward.
   - A trigger that freezes an account's type and normal balance once it has postings.

The tests cover both layers. Some go through the services. Others write raw SQL straight at the
tables, and some stub out the Python validation to prove that Postgres alone still refuses.

### Money

- **Stored as integer cents** (`bigint`), never floats.
- **API amounts are decimal strings** (`"1234.50"`). The API rejects JSON numbers and anything
  with more than two decimal places. It never rounds silently.
- **Computed amounts use an explicit rounding mode.** These are sales tax, card fees, payroll
  taxes and loan interest. `apply_rate` defaults to banker's rounding (half-even).
- **Splits use largest-remainder allocation** (`allocate`), so the parts always add up to the
  whole.
- **Single currency** (USD). Multi-currency would need a currency per line plus FX gain/loss
  accounts. That is out of scope.

### Locking and concurrency

Everything uses Postgres transaction-scoped advisory locks plus row locks:

- **Posting / reversing** take the ledger lock in *shared* mode, so posts run in parallel.
- **Closing a period** takes the ledger lock in *exclusive* mode. It waits for in-flight posts
  to commit and blocks new ones until the close commits. A post can't slip in behind a close.
- **Idempotency:** a post takes an exclusive advisory lock on `hash(idempotency_key)`. Ten
  concurrent requests with the same key create one entry and nine replays. The unique
  constraint on the key is the backstop.
- **Reversal:** a reversal takes `SELECT … FOR UPDATE` on the original entry, and
  `reverses_id` is unique. Two concurrent reversals of the same entry produce exactly one
  reversal.

`tests/test_concurrency.py` exercises all of this with real threads, real connections and real
commits.

### Reports in SQL

`ledger/reports.py` builds each report in Postgres. Python only shapes the rows.

- **Trial balance:** per-account net balance, with `GROUPING SETS` for the totals row.
- **Income statement:** `GROUPING SETS ((type, code), (type), ())` gives line items, section
  subtotals and net income in one query.
- **Balance sheet:** accounts by section. Cumulative net income appears as retained earnings,
  because closing a period locks it but doesn't post closing entries.
- **Account ledger:** running balance via `sum(...) OVER (ORDER BY entry_date, entry_id, line_id)`
  over all history. The opening balance is folded in.
- **Monthly series:** `generate_series` so empty months still appear.

Tie-out tests check:

- hand-computed books to the cent;
- for randomly generated books, at several dates:
  - the trial balance balances;
  - assets = liabilities + equity;
  - balance-sheet retained earnings equal the cumulative P&L;
  - monthly P&L sums to the annual P&L;
- the seeded year balances at every month end.

## Running it

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
# 1. Postgres 17 on localhost:5447
docker compose up -d db
# (no compose plugin? the equivalent:)
# docker run -d --name ledgerbook-db -e POSTGRES_USER=ledgerbook -e POSTGRES_PASSWORD=ledgerbook \
#   -e POSTGRES_DB=ledgerbook -p 127.0.0.1:5447:5432 postgres:17

# 2. Install, migrate, seed a year of books, run
uv sync
uv run python manage.py migrate
uv run python manage.py seed_demo          # --year 2025 --close-through 2025-11-30 by default
uv run python manage.py runserver
```

Open http://127.0.0.1:8000 and sign in as **demo / demo**. The seed creates that login only
when `DJANGO_DEBUG` is on. Run `seed_demo` again and it replays every entry instead of
duplicating them.

Connection settings come from `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`,
`POSTGRES_USER` and `POSTGRES_PASSWORD`. Set `DJANGO_SECRET_KEY` and `DJANGO_DEBUG=0` outside
local development.

### Tests and checks

```bash
uv run pytest --cov          # 173 tests against real Postgres, ~30s, 100% coverage gate
uv run ruff check . && uv run ruff format --check .
uv run mypy .                # strict, with django-stubs and drf-stubs
scripts/api_smoke.sh         # curl walkthrough of the API against a running, seeded server
```

CI (`.github/workflows/ci.yml`) runs the same steps against a Postgres 17 service container,
plus a migrations-up-to-date check and a double seed.

## API

All endpoints need authentication (HTTP Basic or session). Amounts are decimal strings.

| Method | Path | Notes |
| --- | --- | --- |
| GET, POST | `/api/accounts/` | Create derives `normal_balance` from `type` + `is_contra` |
| GET, PATCH | `/api/accounts/{id}/` | Only `name` and `is_active` change; no DELETE |
| GET | `/api/accounts/{id}/ledger/?start=&end=` | Postings with running balance |
| GET | `/api/entries/?start=&end=&account=` | Newest first, paginated |
| POST | `/api/entries/` | Requires `Idempotency-Key` header. `201` new, `200` + `Idempotent-Replayed: true` on replay, `409` on key reuse |
| GET | `/api/entries/{id}/` | No PUT/PATCH/DELETE |
| POST | `/api/entries/{id}/reverse/` | `{"entry_date": "…", "memo": "…"}`; idempotent by default |
| GET, POST | `/api/periods/` | Close through a date; `409` if not later than the last close |
| GET | `/api/audit-events/` | |
| GET | `/api/reports/trial-balance/?as_of=` | Includes `balanced` |
| GET | `/api/reports/income-statement/?start=&end=` | |
| GET | `/api/reports/balance-sheet/?as_of=` | Includes `balanced` |

```bash
curl -u demo:demo -H 'Content-Type: application/json' -H 'Idempotency-Key: stools-001' \
  -d '{"entry_date":"2025-12-15","memo":"Shop stools","lines":[
        {"account":"6800","debit":"249.99"},{"account":"1000","credit":"249.99"}]}' \
  http://127.0.0.1:8000/api/entries/
```

Domain errors come back as `{"error": "<code>", "detail": "…"}`. The codes are:

| Code | HTTP status |
| --- | --- |
| `invalid_entry` | 400 |
| `unbalanced_entry` | 400 |
| `period_closed` | 409 |
| `idempotency_key_reused` | 409 |
| `already_reversed` | 409 |

## Layout

```
config/                     settings, urls
ledger/models.py            accounts, entries, lines, period closes, audit events
ledger/migrations/0002_*    the Postgres triggers
ledger/services.py          posting, reversing, closing, locking
ledger/reports.py           SQL reports
ledger/money.py             parsing, rounding, allocation, formatting
ledger/api.py               DRF serializers and views
ledger/views.py, templates/ server-rendered UI (htmx vendored under static/)
ledger/seed.py              the sample-business year
tests/                      pytest-django, all against Postgres
```

## Not done / possible next steps

- **Year-end closing entries.** Income and expense are not zeroed into retained earnings.
  The balance sheet derives retained earnings from cumulative net income instead.
- **Reopening a closed period.** It is deliberately not supported.
- **Tenancy and roles.** It is single-tenant, and any authenticated user can post or close.
  Real use would need roles (bookkeeper vs. approver) and per-business ledgers.
- **Missing subledgers.** There are no invoices/bills, no bank-feed import and no
  reconciliation. AR and AP exist only as GL accounts.
- **Multi-currency.** Not supported.

## License

MIT

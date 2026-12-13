"""The posting layer. All writes to the ledger go through these functions.

Locking model (Postgres advisory locks, transaction-scoped, two-int key form):
* Posting and reversing take the ledger lock in SHARED mode, so posts run concurrently.
* Closing a period takes the ledger lock in EXCLUSIVE mode, so it waits for in-flight posts and
  blocks new ones until it commits. A post can therefore never slip in behind a close.
* Posting also takes an exclusive lock on hash(idempotency_key), so two requests with the same
  key serialize: the second one waits, then sees the first entry and replays it.
* Reversing locks the original entry row with SELECT ... FOR UPDATE, so two concurrent
  reversals of the same entry can't both succeed (and the unique reverses_id backs that up).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date

from django.db import IntegrityError, connection, transaction
from django.db.models import Max

from .models import (
    Account,
    AuditAction,
    AuditEvent,
    JournalEntry,
    JournalLine,
    PeriodClose,
)

LOCK_CLASS_LEDGER = 7_340_001
LOCK_CLASS_IDEMPOTENCY = 7_340_002
MAX_LINES = 500


class LedgerError(Exception):
    """Base for domain errors. Each maps to an HTTP status in the API layer."""

    status_code = 400
    code = "ledger_error"


class ValidationError(LedgerError):
    code = "invalid_entry"


class UnbalancedEntry(ValidationError):
    code = "unbalanced_entry"


class PeriodClosed(LedgerError):
    status_code = 409
    code = "period_closed"


class IdempotencyConflict(LedgerError):
    status_code = 409
    code = "idempotency_key_reused"


class AlreadyReversed(LedgerError):
    status_code = 409
    code = "already_reversed"


@dataclass(frozen=True)
class LineInput:
    account_code: str
    debit_cents: int = 0
    credit_cents: int = 0
    memo: str = ""


@dataclass(frozen=True)
class EntryInput:
    entry_date: date
    memo: str
    lines: list[LineInput]
    reference: str = ""
    extra_hash_fields: dict[str, object] = field(default_factory=dict)

    def canonical_hash(self) -> str:
        payload = {
            "entry_date": self.entry_date.isoformat(),
            "memo": self.memo,
            "reference": self.reference,
            "lines": [
                [ln.account_code, ln.debit_cents, ln.credit_cents, ln.memo] for ln in self.lines
            ],
            **self.extra_hash_fields,
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


@dataclass(frozen=True)
class PostResult:
    entry: JournalEntry
    created: bool


# --- helpers -----------------------------------------------------------------------------------


def closed_through() -> date | None:
    value: date | None = PeriodClose.objects.aggregate(d=Max("closed_through"))["d"]
    return value


def _lock_ledger(*, exclusive: bool) -> None:
    fn = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    with connection.cursor() as cur:
        cur.execute(f"SELECT {fn}(%s, 0)", [LOCK_CLASS_LEDGER])


def _lock_idempotency_key(key: str) -> None:
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", [LOCK_CLASS_IDEMPOTENCY, key])


_BALANCE_TRIGGERS = "ledger_entry_balanced, ledger_line_balanced"


def _defer_balance_check() -> None:
    with connection.cursor() as cur:
        cur.execute(f"SET CONSTRAINTS {_BALANCE_TRIGGERS} DEFERRED")


def _check_balance_now() -> None:
    """Fire the deferred balance triggers now instead of at COMMIT, so a violation surfaces
    inside the service call rather than when some outer transaction ends. Then go back to
    DEFERRED: SET CONSTRAINTS lasts for the whole transaction, and a later post in the same
    transaction must again be able to insert its entry row before its lines."""
    with connection.cursor() as cur:
        cur.execute(f"SET CONSTRAINTS {_BALANCE_TRIGGERS} IMMEDIATE")
        cur.execute(f"SET CONSTRAINTS {_BALANCE_TRIGGERS} DEFERRED")


def _audit(
    actor: str, action: AuditAction, obj_type: str, obj_id: int, data: dict[str, object]
) -> None:
    AuditEvent.objects.create(
        actor=actor, action=action, object_type=obj_type, object_id=obj_id, data=data
    )


def validate_lines(lines: list[LineInput]) -> dict[str, Account]:
    """Domain-level balance rules. Returns the accounts the lines reference, by code."""
    if len(lines) < 2:
        raise ValidationError("An entry needs at least two lines")
    if len(lines) > MAX_LINES:
        raise ValidationError(f"An entry can have at most {MAX_LINES} lines")
    for i, ln in enumerate(lines, start=1):
        if ln.debit_cents < 0 or ln.credit_cents < 0:
            raise ValidationError(f"Line {i}: amounts must be positive")
        if (ln.debit_cents > 0) == (ln.credit_cents > 0):
            raise ValidationError(f"Line {i}: must be either a debit or a credit, not both/neither")
    debits = sum(ln.debit_cents for ln in lines)
    credits = sum(ln.credit_cents for ln in lines)
    if debits != credits:
        raise UnbalancedEntry(f"Entry does not balance: debits {debits} != credits {credits} cents")

    codes = {ln.account_code for ln in lines}
    accounts = {a.code: a for a in Account.objects.filter(code__in=codes)}
    missing = sorted(codes - accounts.keys())
    if missing:
        raise ValidationError(f"Unknown account(s): {', '.join(missing)}")
    inactive = sorted(c for c, a in accounts.items() if not a.is_active)
    if inactive:
        raise ValidationError(f"Inactive account(s): {', '.join(inactive)}")
    return accounts


def _ensure_open(entry_date: date) -> None:
    locked = closed_through()
    if locked is not None and entry_date <= locked:
        raise PeriodClosed(
            f"Books are closed through {locked}; cannot post an entry dated {entry_date}"
        )


def _insert_entry(
    data: EntryInput,
    *,
    idempotency_key: str,
    request_hash: str,
    actor: str,
    reverses: JournalEntry | None = None,
) -> JournalEntry:
    accounts = validate_lines(data.lines)
    _ensure_open(data.entry_date)
    _defer_balance_check()
    entry = JournalEntry.objects.create(
        entry_date=data.entry_date,
        memo=data.memo,
        reference=data.reference,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        reverses=reverses,
        posted_by=actor,
    )
    JournalLine.objects.bulk_create(
        JournalLine(
            entry=entry,
            account=accounts[ln.account_code],
            debit_cents=ln.debit_cents,
            credit_cents=ln.credit_cents,
            memo=ln.memo,
        )
        for ln in data.lines
    )
    _check_balance_now()
    return entry


# --- public API ------------------------------------------------------------------------------


def post_entry(data: EntryInput, *, idempotency_key: str, actor: str) -> PostResult:
    """Post a balanced entry exactly once per idempotency key.

    Same key + same payload  -> returns the original entry (created=False).
    Same key + other payload -> IdempotencyConflict.
    """
    if not idempotency_key or len(idempotency_key) > 128:
        raise ValidationError("An idempotency key of 1-128 characters is required")
    if not data.memo.strip():
        raise ValidationError("Memo is required")
    request_hash = data.canonical_hash()

    with transaction.atomic():
        _lock_ledger(exclusive=False)
        _lock_idempotency_key(idempotency_key)
        existing = JournalEntry.objects.filter(idempotency_key=idempotency_key).first()
        if existing is not None:
            if existing.request_hash != request_hash:
                raise IdempotencyConflict(
                    f"Idempotency key {idempotency_key!r} was already used for a different entry"
                )
            return PostResult(existing, created=False)

        entry = _insert_entry(
            data, idempotency_key=idempotency_key, request_hash=request_hash, actor=actor
        )
        _audit(
            actor,
            AuditAction.ENTRY_POSTED,
            "entry",
            entry.pk,
            {
                "entry_date": data.entry_date.isoformat(),
                "memo": data.memo,
                "idempotency_key": idempotency_key,
                "lines": len(data.lines),
            },
        )
        return PostResult(entry, created=True)


def reverse_entry(
    entry_id: int,
    *,
    entry_date: date,
    actor: str,
    memo: str = "",
    idempotency_key: str | None = None,
) -> PostResult:
    """Post a mirror-image entry that cancels entry_id. The original is never modified."""
    key = idempotency_key or f"reverse:{entry_id}"
    with transaction.atomic():
        _lock_ledger(exclusive=False)
        _lock_idempotency_key(key)
        try:
            original = JournalEntry.objects.select_for_update().get(pk=entry_id)
        except JournalEntry.DoesNotExist as exc:
            raise ValidationError(f"Entry {entry_id} does not exist") from exc

        lines = [
            LineInput(
                account_code=ln.account.code,
                debit_cents=ln.credit_cents,
                credit_cents=ln.debit_cents,
                memo=ln.memo,
            )
            for ln in original.lines.select_related("account").order_by("id")
        ]
        data = EntryInput(
            entry_date=entry_date,
            memo=memo or f"Reversal of #{original.pk}: {original.memo}"[:255],
            reference=original.reference,
            lines=lines,
            extra_hash_fields={"reverses": original.pk},
        )
        request_hash = data.canonical_hash()

        existing = JournalEntry.objects.filter(idempotency_key=key).first()
        if existing is not None:
            if existing.request_hash == request_hash:
                return PostResult(existing, created=False)
            if existing.reverses_id == original.pk:
                raise AlreadyReversed(f"Entry {entry_id} has already been reversed")
            raise IdempotencyConflict(f"Idempotency key {key!r} was already used")
        if original.reverses_id is not None:
            raise ValidationError("A reversing entry cannot itself be reversed; post a new entry")
        if JournalEntry.objects.filter(reverses=original).exists():
            raise AlreadyReversed(f"Entry {entry_id} has already been reversed")
        if entry_date < original.entry_date:
            raise ValidationError("A reversal cannot be dated before the entry it reverses")

        try:
            with transaction.atomic():
                entry = _insert_entry(
                    data,
                    idempotency_key=key,
                    request_hash=request_hash,
                    actor=actor,
                    reverses=original,
                )
        except IntegrityError as exc:  # pragma: no cover - backstop; the row lock prevents this
            raise AlreadyReversed(f"Entry {entry_id} has already been reversed") from exc
        _audit(
            actor,
            AuditAction.ENTRY_REVERSED,
            "entry",
            original.pk,
            {"reversal_id": entry.pk, "entry_date": entry_date.isoformat()},
        )
        return PostResult(entry, created=True)


def close_period(through: date, *, actor: str, note: str = "") -> PeriodClose:
    """Lock every entry dated on or before `through`. Waits for in-flight posts to finish."""
    with transaction.atomic():
        _lock_ledger(exclusive=True)
        current = closed_through()
        if current is not None and through <= current:
            raise PeriodClosed(f"Already closed through {current}; a new close must be later")
        close = PeriodClose.objects.create(closed_through=through, closed_by=actor, note=note)
        _audit(
            actor,
            AuditAction.PERIOD_CLOSED,
            "period",
            close.pk,
            {"closed_through": through.isoformat(), "note": note},
        )
        return close


def create_account(
    *, code: str, name: str, type: str, is_contra: bool = False, actor: str
) -> Account:
    with transaction.atomic():
        account = Account(code=code, name=name, type=type, is_contra=is_contra)
        account.save()
        _audit(
            actor,
            AuditAction.ACCOUNT_CREATED,
            "account",
            account.pk,
            {"code": code, "name": name, "type": type, "is_contra": is_contra},
        )
        return account


def update_account(
    account: Account, *, actor: str, name: str | None = None, is_active: bool | None = None
) -> Account:
    """Only the name and active flag are editable; type and normal balance are fixed."""
    changes: dict[str, object] = {}
    if name is not None and name != account.name:
        changes["name"] = [account.name, name]
        account.name = name
    if is_active is not None and is_active != account.is_active:
        changes["is_active"] = [account.is_active, is_active]
        account.is_active = is_active
    if changes:
        with transaction.atomic():
            account.save(update_fields=["name", "is_active", "normal_balance"])
            _audit(actor, AuditAction.ACCOUNT_UPDATED, "account", account.pk, changes)
    return account

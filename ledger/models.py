"""Ledger data model.

Invariants (enforced in ledger/services.py and again in Postgres, see migration 0002):
* Every journal entry has at least two lines and total debits == total credits.
* Each line is either a debit or a credit, with a positive integer amount in cents.
* Posted entries and lines are never updated or deleted; mistakes are fixed by reversing.
* No entry may be dated on or before the latest period close.
* The audit log is append-only.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q


class AccountType(models.TextChoices):
    ASSET = "asset", "Asset"
    LIABILITY = "liability", "Liability"
    EQUITY = "equity", "Equity"
    INCOME = "income", "Income"
    EXPENSE = "expense", "Expense"


class NormalBalance(models.TextChoices):
    DEBIT = "debit", "Debit"
    CREDIT = "credit", "Credit"


DEBIT_NORMAL_TYPES = (AccountType.ASSET, AccountType.EXPENSE)
CREDIT_NORMAL_TYPES = (AccountType.LIABILITY, AccountType.EQUITY, AccountType.INCOME)


def normal_balance_for(account_type: str, is_contra: bool) -> NormalBalance:
    debit_normal = account_type in DEBIT_NORMAL_TYPES
    if is_contra:
        debit_normal = not debit_normal
    return NormalBalance.DEBIT if debit_normal else NormalBalance.CREDIT


class Account(models.Model):
    code = models.CharField(max_length=10, unique=True)
    name = models.CharField(max_length=120)
    type = models.CharField(max_length=10, choices=AccountType.choices)
    is_contra = models.BooleanField(
        default=False,
        help_text="Contra accounts (e.g. accumulated depreciation, owner's draws) carry the "
        "opposite normal balance of their type.",
    )
    normal_balance = models.CharField(max_length=6, choices=NormalBalance.choices, editable=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["code"]
        constraints = [
            models.CheckConstraint(
                name="account_normal_balance_matches_type",
                condition=(
                    Q(type__in=DEBIT_NORMAL_TYPES, is_contra=False, normal_balance="debit")
                    | Q(type__in=DEBIT_NORMAL_TYPES, is_contra=True, normal_balance="credit")
                    | Q(type__in=CREDIT_NORMAL_TYPES, is_contra=False, normal_balance="credit")
                    | Q(type__in=CREDIT_NORMAL_TYPES, is_contra=True, normal_balance="debit")
                ),
            ),
            models.CheckConstraint(name="account_code_not_blank", condition=~Q(code="")),
        ]

    def __str__(self) -> str:
        return f"{self.code} {self.name}"

    def save(self, *args: object, **kwargs: object) -> None:
        self.normal_balance = normal_balance_for(self.type, self.is_contra)
        super().save(*args, **kwargs)  # type: ignore[arg-type]


class JournalEntry(models.Model):
    entry_date = models.DateField(db_index=True)
    memo = models.CharField(max_length=255)
    reference = models.CharField(max_length=64, blank=True)
    idempotency_key = models.CharField(max_length=128, unique=True)
    request_hash = models.CharField(
        max_length=64, help_text="SHA-256 of the canonical request, to detect key reuse."
    )
    reverses = models.OneToOneField(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reversed_by",
        help_text="Set on a reversing entry. Unique, so an entry can be reversed only once.",
    )
    posted_at = models.DateTimeField(auto_now_add=True)
    posted_by = models.CharField(max_length=150)

    class Meta:
        ordering = ["entry_date", "id"]
        verbose_name_plural = "journal entries"
        constraints = [
            models.CheckConstraint(name="entry_memo_not_blank", condition=~Q(memo="")),
            models.CheckConstraint(
                name="entry_does_not_reverse_itself", condition=~Q(reverses=models.F("id"))
            ),
        ]

    def __str__(self) -> str:
        return f"#{self.pk} {self.entry_date} {self.memo}"


class JournalLine(models.Model):
    entry = models.ForeignKey(JournalEntry, on_delete=models.PROTECT, related_name="lines")
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="lines")
    debit_cents = models.BigIntegerField(default=0)
    credit_cents = models.BigIntegerField(default=0)
    memo = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["account", "entry"])]
        constraints = [
            models.CheckConstraint(
                name="line_is_debit_xor_credit",
                condition=(
                    Q(debit_cents__gt=0, credit_cents=0) | Q(credit_cents__gt=0, debit_cents=0)
                ),
            ),
        ]

    def __str__(self) -> str:
        return f"{self.side} {self.amount_cents} to account {self.account_id}"

    @property
    def side(self) -> str:
        return "debit" if self.debit_cents else "credit"

    @property
    def amount_cents(self) -> int:
        return self.debit_cents or self.credit_cents


class PeriodClose(models.Model):
    """Closing through a date locks every entry dated on or before it. Closes only move forward."""

    closed_through = models.DateField(unique=True)
    closed_at = models.DateTimeField(auto_now_add=True)
    closed_by = models.CharField(max_length=150)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-closed_through"]

    def __str__(self) -> str:
        return f"Closed through {self.closed_through}"


class AuditAction(models.TextChoices):
    ACCOUNT_CREATED = "account.created"
    ACCOUNT_UPDATED = "account.updated"
    ENTRY_POSTED = "entry.posted"
    ENTRY_REVERSED = "entry.reversed"
    PERIOD_CLOSED = "period.closed"


class AuditEvent(models.Model):
    occurred_at = models.DateTimeField(auto_now_add=True, db_index=True)
    actor = models.CharField(max_length=150)
    action = models.CharField(max_length=32, choices=AuditAction.choices)
    object_type = models.CharField(max_length=32)
    object_id = models.BigIntegerField()
    data = models.JSONField(default=dict)

    class Meta:
        ordering = ["-occurred_at", "-id"]
        indexes = [models.Index(fields=["object_type", "object_id"])]

    def __str__(self) -> str:
        return f"{self.action} {self.object_type}#{self.object_id} by {self.actor}"

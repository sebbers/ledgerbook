"""REST API. Amounts go in and out as decimal strings ("1234.50"), never floats."""

from __future__ import annotations

from datetime import date
from typing import Any

from django.db.models import Prefetch, QuerySet
from django.utils import timezone
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action, api_view
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from . import reports, services
from .models import Account, AuditEvent, JournalEntry, JournalLine, PeriodClose
from .money import MoneyError, format_cents, parse_amount


def exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    if isinstance(exc, services.LedgerError):
        return Response({"error": exc.code, "detail": str(exc)}, status=exc.status_code)
    return drf_exception_handler(exc, context)


def _actor(request: Request) -> str:
    return request.user.get_username() if request.user.is_authenticated else "anonymous"


def _date_param(request: Request, name: str, default: date) -> date:
    raw = request.query_params.get(name)
    if not raw:
        return default
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise serializers.ValidationError({name: "Use YYYY-MM-DD"}) from exc


class MoneyField(serializers.Field[int, str, str, Any]):
    """Decimal string <-> integer cents. Strict: rejects floats and sub-cent precision."""

    def to_internal_value(self, data: Any) -> int:
        if not isinstance(data, str):
            raise serializers.ValidationError('Send amounts as strings, e.g. "12.34"')
        try:
            return parse_amount(data)
        except MoneyError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def to_representation(self, value: int) -> str:
        return format_cents(value)


# --- accounts ---------------------------------------------------------------------------------


class AccountSerializer(serializers.ModelSerializer[Account]):
    class Meta:
        model = Account
        fields = ["id", "code", "name", "type", "is_contra", "normal_balance", "is_active"]
        read_only_fields = ["normal_balance"]


class AccountUpdateSerializer(serializers.Serializer[Account]):
    name = serializers.CharField(max_length=120, required=False)
    is_active = serializers.BooleanField(required=False)


class AccountViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet[Account],
):
    queryset = Account.objects.all()
    serializer_class = AccountSerializer
    pagination_class = None

    def perform_create(self, serializer: serializers.BaseSerializer[Account]) -> None:
        data = serializer.validated_data
        serializer.instance = services.create_account(
            code=data["code"],
            name=data["name"],
            type=data["type"],
            is_contra=data.get("is_contra", False),
            actor=_actor(self.request),
        )

    def partial_update(self, request: Request, pk: str | None = None) -> Response:
        """Only `name` and `is_active` can change. Type is fixed once an account exists."""
        account = self.get_object()
        upd = AccountUpdateSerializer(data=request.data)
        upd.is_valid(raise_exception=True)
        services.update_account(account, actor=_actor(request), **upd.validated_data)
        return Response(AccountSerializer(account).data)

    @action(detail=True, methods=["get"])
    def ledger(self, request: Request, pk: str | None = None) -> Response:
        account = self.get_object()
        today = timezone.localdate()
        start = _date_param(request, "start", date(today.year, 1, 1))
        end = _date_param(request, "end", today)
        led = reports.account_ledger(account.pk, start, end)
        return Response(
            {
                "account": AccountSerializer(account).data,
                "start": start,
                "end": end,
                "opening_balance": format_cents(led.opening_cents),
                "closing_balance": format_cents(led.closing_cents),
                "postings": [
                    {
                        "entry_id": r["entry_id"],
                        "entry_date": r["entry_date"],
                        "memo": r["memo"],
                        "reference": r["reference"],
                        "debit": format_cents(r["debit_cents"]) if r["debit_cents"] else None,
                        "credit": format_cents(r["credit_cents"]) if r["credit_cents"] else None,
                        "balance": format_cents(r["balance_cents"]),
                    }
                    for r in led.rows
                ],
            }
        )


# --- entries ----------------------------------------------------------------------------------


class LineSerializer(serializers.Serializer[JournalLine]):
    account = serializers.CharField(max_length=10, help_text="Account code")
    debit = MoneyField(required=False)
    credit = MoneyField(required=False)
    memo = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if ("debit" in attrs) == ("credit" in attrs):
            raise serializers.ValidationError("Each line needs exactly one of debit or credit")
        return attrs

    def to_representation(self, instance: JournalLine) -> dict[str, Any]:
        return {
            "account": instance.account.code,
            "account_name": instance.account.name,
            "debit": format_cents(instance.debit_cents) if instance.debit_cents else None,
            "credit": format_cents(instance.credit_cents) if instance.credit_cents else None,
            "memo": instance.memo,
        }


class EntrySerializer(serializers.ModelSerializer[JournalEntry]):
    lines = LineSerializer(many=True)
    reversed_by = serializers.SerializerMethodField()

    class Meta:
        model = JournalEntry
        fields = [
            "id",
            "entry_date",
            "memo",
            "reference",
            "lines",
            "reverses",
            "reversed_by",
            "idempotency_key",
            "posted_at",
            "posted_by",
        ]
        read_only_fields = ["reverses", "idempotency_key", "posted_at", "posted_by"]

    def get_reversed_by(self, obj: JournalEntry) -> int | None:
        rev = getattr(obj, "reversed_by", None)
        return rev.pk if rev is not None else None


class ReverseSerializer(serializers.Serializer[JournalEntry]):
    entry_date = serializers.DateField(required=False)
    memo = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")


def _entry_queryset() -> QuerySet[JournalEntry]:
    return JournalEntry.objects.select_related("reversed_by").prefetch_related(
        Prefetch("lines", queryset=JournalLine.objects.select_related("account").order_by("id"))
    )


class EntryViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet[JournalEntry],
):
    """Entries are append-only: create, read, reverse. No update or delete endpoints exist."""

    serializer_class = EntrySerializer

    def get_queryset(self) -> QuerySet[JournalEntry]:
        qs = _entry_queryset().order_by("-entry_date", "-id")
        params = self.request.query_params
        if params.get("start"):
            qs = qs.filter(entry_date__gte=_date_param(self.request, "start", date.min))
        if params.get("end"):
            qs = qs.filter(entry_date__lte=_date_param(self.request, "end", date.max))
        if params.get("account"):
            qs = qs.filter(lines__account__code=params["account"]).distinct()
        return qs

    def create(self, request: Request) -> Response:
        """POST with an `Idempotency-Key` header. Replays return 200 and the original entry."""
        key = request.headers.get("Idempotency-Key", "")
        ser = EntrySerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        v = ser.validated_data
        data = services.EntryInput(
            entry_date=v["entry_date"],
            memo=v["memo"],
            reference=v.get("reference", ""),
            lines=[
                services.LineInput(
                    account_code=ln["account"],
                    debit_cents=ln.get("debit", 0),
                    credit_cents=ln.get("credit", 0),
                    memo=ln.get("memo", ""),
                )
                for ln in v["lines"]
            ],
        )
        result = services.post_entry(data, idempotency_key=key, actor=_actor(request))
        return self._entry_response(result)

    @action(detail=True, methods=["post"])
    def reverse(self, request: Request, pk: str | None = None) -> Response:
        ser = ReverseSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        result = services.reverse_entry(
            int(pk or 0),
            entry_date=ser.validated_data.get("entry_date") or timezone.localdate(),
            memo=ser.validated_data["memo"],
            actor=_actor(request),
            idempotency_key=request.headers.get("Idempotency-Key") or None,
        )
        return self._entry_response(result)

    def _entry_response(self, result: services.PostResult) -> Response:
        entry = _entry_queryset().get(pk=result.entry.pk)
        resp = Response(
            EntrySerializer(entry).data,
            status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
        )
        if not result.created:
            resp["Idempotent-Replayed"] = "true"
        return resp


# --- periods & audit --------------------------------------------------------------------------


class PeriodCloseSerializer(serializers.ModelSerializer[PeriodClose]):
    class Meta:
        model = PeriodClose
        fields = ["id", "closed_through", "closed_at", "closed_by", "note"]
        read_only_fields = ["closed_at", "closed_by"]


class PeriodViewSet(
    mixins.ListModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet[PeriodClose]
):
    queryset = PeriodClose.objects.all()
    serializer_class = PeriodCloseSerializer
    pagination_class = None

    def perform_create(self, serializer: serializers.BaseSerializer[PeriodClose]) -> None:
        serializer.instance = services.close_period(
            serializer.validated_data["closed_through"],
            actor=_actor(self.request),
            note=serializer.validated_data.get("note", ""),
        )


class AuditEventSerializer(serializers.ModelSerializer[AuditEvent]):
    class Meta:
        model = AuditEvent
        fields = ["id", "occurred_at", "actor", "action", "object_type", "object_id", "data"]


class AuditEventViewSet(viewsets.ReadOnlyModelViewSet[AuditEvent]):
    queryset = AuditEvent.objects.all()
    serializer_class = AuditEventSerializer


# --- reports ----------------------------------------------------------------------------------


def _section(section: reports.Section) -> dict[str, Any]:
    return {
        "rows": [
            {"code": r["code"], "name": r["name"], "amount": format_cents(r["amount_cents"])}
            for r in section.rows
        ],
        "total": format_cents(section.total_cents),
    }


@api_view(["GET"])
def trial_balance_view(request: Request) -> Response:
    tb = reports.trial_balance(_date_param(request, "as_of", timezone.localdate()))
    return Response(
        {
            "as_of": tb.as_of,
            "rows": [
                {
                    "code": r["code"],
                    "name": r["name"],
                    "type": r["type"],
                    "debit": format_cents(r["debit_cents"]) if r["debit_cents"] else None,
                    "credit": format_cents(r["credit_cents"]) if r["credit_cents"] else None,
                }
                for r in tb.rows
            ],
            "total_debits": format_cents(tb.total_debits),
            "total_credits": format_cents(tb.total_credits),
            "balanced": tb.balanced,
        }
    )


@api_view(["GET"])
def income_statement_view(request: Request) -> Response:
    today = timezone.localdate()
    start = _date_param(request, "start", date(today.year, 1, 1))
    end = _date_param(request, "end", today)
    if end < start:
        raise serializers.ValidationError({"end": "end must be on or after start"})
    pl = reports.income_statement(start, end)
    return Response(
        {
            "start": start,
            "end": end,
            "income": _section(pl.income),
            "expenses": _section(pl.expense),
            "net_income": format_cents(pl.net_income_cents),
        }
    )


@api_view(["GET"])
def balance_sheet_view(request: Request) -> Response:
    bs = reports.balance_sheet(_date_param(request, "as_of", timezone.localdate()))
    return Response(
        {
            "as_of": bs.as_of,
            "assets": _section(bs.assets),
            "liabilities": _section(bs.liabilities),
            "equity": _section(bs.equity),
            "total_liabilities_and_equity": format_cents(bs.liabilities_and_equity_cents),
            "balanced": bs.balanced,
        }
    )

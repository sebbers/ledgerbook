"""Server-rendered UI. Read-mostly; the only writes are reversing an entry and closing a period,
both of which call the same service functions as the API."""

from __future__ import annotations

from datetime import date
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Max, Prefetch, Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import reports, services
from .models import Account, AuditEvent, JournalEntry, JournalLine, PeriodClose


def _latest_entry_date() -> date:
    latest: date | None = JournalEntry.objects.aggregate(d=Max("entry_date"))["d"]
    return latest or timezone.localdate()


def _parse_date(request: HttpRequest, name: str, default: date) -> date:
    try:
        return date.fromisoformat(request.GET.get(name) or "")
    except ValueError:
        return default


def _range(request: HttpRequest) -> tuple[date, date]:
    end_default = _latest_entry_date()
    start = _parse_date(request, "start", date(end_default.year, 1, 1))
    end = _parse_date(request, "end", end_default)
    return start, end


def _render(request: HttpRequest, full: str, partial: str, ctx: dict[str, Any]) -> HttpResponse:
    """Return only the fragment for htmx requests, the whole page otherwise."""
    return render(request, partial if request.headers.get("HX-Request") else full, ctx)


@login_required
def dashboard(request: HttpRequest) -> HttpResponse:
    as_of = _latest_entry_date()
    start = date(as_of.year, 1, 1)
    balances = reports.account_balances(as_of)
    accounts = {a.code: a for a in Account.objects.all()}

    def bal(code: str) -> int:
        return balances.get(accounts[code].pk, 0) if code in accounts else 0

    months = reports.monthly_net_income(start, as_of)
    scale = max([max(m["income_cents"], m["expense_cents"]) for m in months] or [0])
    pl = reports.income_statement(start, as_of)
    return render(
        request,
        "ledger/dashboard.html",
        {
            "as_of": as_of,
            "cash": bal("1000"),
            "receivables": bal("1100"),
            "payables": bal("2000"),
            "net_income": pl.net_income_cents,
            "income": pl.income.total_cents,
            "months": months,
            "scale": scale,
            "closed_through": services.closed_through(),
            "recent": JournalEntry.objects.order_by("-entry_date", "-id")[:8],
        },
    )


@login_required
def account_list(request: HttpRequest) -> HttpResponse:
    as_of = _parse_date(request, "as_of", _latest_entry_date())
    balances = reports.account_balances(as_of)
    rows = [(a, balances.get(a.pk, 0)) for a in Account.objects.all()]
    return render(request, "ledger/accounts.html", {"rows": rows, "as_of": as_of})


@login_required
def account_detail(request: HttpRequest, code: str) -> HttpResponse:
    account = get_object_or_404(Account, code=code)
    start, end = _range(request)
    led = reports.account_ledger(account.pk, start, end)
    ctx = {"account": account, "start": start, "end": end, "ledger": led}
    return _render(request, "ledger/account_detail.html", "ledger/_account_ledger.html", ctx)


@login_required
def entry_list(request: HttpRequest) -> HttpResponse:
    start, end = _range(request)
    qs = (
        JournalEntry.objects.filter(entry_date__range=(start, end))
        .select_related("reversed_by")
        .annotate(total_cents=Sum("lines__debit_cents"))
        .prefetch_related(Prefetch("lines", queryset=JournalLine.objects.select_related("account")))
        .order_by("-entry_date", "-id")
    )
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(memo__icontains=q)
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    ctx = {"page": page, "start": start, "end": end, "q": q}
    return _render(request, "ledger/entries.html", "ledger/_entries_table.html", ctx)


@login_required
def entry_detail(request: HttpRequest, pk: int) -> HttpResponse:
    entry = get_object_or_404(JournalEntry.objects.select_related("reverses", "reversed_by"), pk=pk)
    lines = entry.lines.select_related("account").order_by("id")
    return render(
        request,
        "ledger/entry_detail.html",
        {
            "entry": entry,
            "lines": lines,
            "total": sum(ln.debit_cents for ln in lines),
            "today": timezone.localdate(),
            "closed_through": services.closed_through(),
            "audit": AuditEvent.objects.filter(object_type="entry", object_id=entry.pk),
        },
    )


@login_required
@require_POST
def entry_reverse(request: HttpRequest, pk: int) -> HttpResponse:
    entry_date = _parse_date_post(request, "entry_date") or timezone.localdate()
    try:
        result = services.reverse_entry(
            pk,
            entry_date=entry_date,
            actor=request.user.get_username(),
            memo=request.POST.get("memo", ""),
        )
    except services.LedgerError as exc:
        return render(request, "ledger/_flash.html", {"level": "error", "text": str(exc)})
    response = HttpResponse(status=204)
    response["HX-Redirect"] = f"/entries/{result.entry.pk}/"
    return response


def _parse_date_post(request: HttpRequest, name: str) -> date | None:
    try:
        return date.fromisoformat(request.POST.get(name, ""))
    except ValueError:
        return None


@login_required
def report_trial_balance(request: HttpRequest) -> HttpResponse:
    as_of = _parse_date(request, "as_of", _latest_entry_date())
    ctx = {"tb": reports.trial_balance(as_of), "as_of": as_of, "tab": "tb"}
    return _render(request, "ledger/report_trial_balance.html", "ledger/_trial_balance.html", ctx)


@login_required
def report_income_statement(request: HttpRequest) -> HttpResponse:
    start, end = _range(request)
    ctx = {"pl": reports.income_statement(start, end), "start": start, "end": end, "tab": "pl"}
    return _render(request, "ledger/report_income.html", "ledger/_income_statement.html", ctx)


@login_required
def report_balance_sheet(request: HttpRequest) -> HttpResponse:
    as_of = _parse_date(request, "as_of", _latest_entry_date())
    ctx = {"bs": reports.balance_sheet(as_of), "as_of": as_of, "tab": "bs"}
    return _render(request, "ledger/report_balance.html", "ledger/_balance_sheet.html", ctx)


@login_required
def periods(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        through = _parse_date_post(request, "closed_through")
        if through is None:
            messages.error(request, "Pick a date to close through.")
        else:
            try:
                services.close_period(
                    through, actor=request.user.get_username(), note=request.POST.get("note", "")
                )
                messages.success(request, f"Books closed through {through}.")
            except services.LedgerError as exc:
                messages.error(request, str(exc))
        return redirect("periods")
    return render(
        request,
        "ledger/periods.html",
        {
            "closes": PeriodClose.objects.all(),
            "closed_through": services.closed_through(),
        },
    )


@login_required
def audit_log(request: HttpRequest) -> HttpResponse:
    page = Paginator(AuditEvent.objects.all(), 50).get_page(request.GET.get("page"))
    return render(request, "ledger/audit.html", {"page": page})

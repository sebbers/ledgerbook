from django import template

from ledger.money import display_cents

register = template.Library()


@register.filter
def money(cents: int | None) -> str:
    return "" if cents is None else display_cents(cents)


@register.filter
def pct(part: int, whole: int) -> int:
    """Bar width helper for the dashboard chart: |part| as a percent of whole, 0-100."""
    return 0 if not whole else min(100, round(abs(part) * 100 / whole))

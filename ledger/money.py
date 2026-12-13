"""Money helpers. The ledger stores integer cents; Decimal is only used at the edges.

Two rules:
* Input amounts are parsed strictly: more than two decimal places is an error, never a silent round.
* Computed amounts (tax, interest, splits) are rounded explicitly with a named rounding mode,
  and splits use largest-remainder allocation so the parts always sum to the whole.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

CENT = Decimal("0.01")
MAX_CENTS = 10**15  # ten trillion dollars; far below bigint, keeps sums safe


class MoneyError(ValueError):
    pass


def parse_amount(value: str | int | Decimal) -> int:
    """Parse a user-supplied positive amount like "12.34" into cents. Strict: no rounding."""
    if isinstance(value, float):
        raise MoneyError("Amounts must be strings or Decimals, not floats")
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise MoneyError(f"Not a valid amount: {value!r}") from exc
    if not amount.is_finite():
        raise MoneyError(f"Not a valid amount: {value!r}")
    exponent = amount.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2 and amount != amount.quantize(CENT):
        raise MoneyError(f"Amount has more than two decimal places: {value!r}")
    cents = int(amount.quantize(CENT) * 100)
    if cents <= 0:
        raise MoneyError("Amounts must be greater than zero")
    if cents >= MAX_CENTS:
        raise MoneyError("Amount is too large")
    return cents


def to_cents(amount: Decimal, rounding: str = ROUND_HALF_EVEN) -> int:
    """Round a computed Decimal amount to cents with an explicit rounding mode."""
    return int(amount.quantize(CENT, rounding=rounding) * 100)


def apply_rate(cents: int, percent: Decimal, rounding: str = ROUND_HALF_EVEN) -> int:
    """cents * percent / 100, rounded to a whole cent (e.g. sales tax, interest)."""
    return int((Decimal(cents) * percent / 100).quantize(Decimal(1), rounding=rounding))


def allocate(total_cents: int, weights: list[int]) -> list[int]:
    """Split total_cents in proportion to weights. Parts always sum to total_cents.

    Uses largest-remainder: floor every share, then hand leftover cents to the
    shares with the biggest remainders (ties go to the earlier share).
    """
    if not weights or any(w < 0 for w in weights) or sum(weights) == 0:
        raise MoneyError("Weights must be non-negative and not all zero")
    weight_sum = sum(weights)
    shares = [total_cents * w // weight_sum for w in weights]
    remainders = [total_cents * w % weight_sum for w in weights]
    leftover = total_cents - sum(shares)
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
    for i in order[:leftover]:
        shares[i] += 1
    return shares


def format_cents(cents: int) -> str:
    """12345 -> "123.45", -5 -> "-0.05". Used for API output (a decimal string, never a float)."""
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    return f"{sign}{whole}.{frac:02d}"


def display_cents(cents: int) -> str:
    """12345678 -> "123,456.78"; negatives in parentheses, accounting style."""
    whole, frac = divmod(abs(cents), 100)
    text = f"{whole:,}.{frac:02d}"
    return f"({text})" if cents < 0 else text

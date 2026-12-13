from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

import pytest

from ledger.money import (
    MoneyError,
    allocate,
    apply_rate,
    display_cents,
    format_cents,
    parse_amount,
    to_cents,
)


@pytest.mark.parametrize(
    ("raw", "cents"),
    [
        ("1", 100),
        ("0.01", 1),
        ("12.34", 1234),
        ("12.3", 1230),
        ("12.340", 1234),
        (Decimal("5.50"), 550),
        (7, 700),
    ],
)
def test_parse_amount_valid(raw, cents):
    assert parse_amount(raw) == cents


@pytest.mark.parametrize(
    "raw", ["0", "-1.00", "0.001", "1.005", "abc", "NaN", "Infinity", "", "1e20", None]
)
def test_parse_amount_rejects(raw):
    with pytest.raises(MoneyError):
        parse_amount(raw)


def test_parse_amount_rejects_float():
    with pytest.raises(MoneyError, match="floats"):
        parse_amount(0.1)  # type: ignore[arg-type]


def test_to_cents_uses_explicit_rounding():
    assert to_cents(Decimal("0.125")) == 12  # banker's rounding: half to even
    assert to_cents(Decimal("0.135")) == 14
    assert to_cents(Decimal("0.125"), ROUND_HALF_UP) == 13
    assert to_cents(Decimal("0.129"), ROUND_DOWN) == 12


def test_apply_rate_rounds_to_whole_cents():
    assert apply_rate(10000, Decimal("9.25")) == 925
    assert apply_rate(1, Decimal("50")) == 0  # 0.5 cent -> half-even -> 0
    assert apply_rate(3, Decimal("50")) == 2  # 1.5 cents -> 2
    assert apply_rate(3, Decimal("50"), ROUND_DOWN) == 1


@pytest.mark.parametrize(
    ("total", "weights", "expected"),
    [
        (100, [1, 1, 1], [34, 33, 33]),
        (10, [1, 1], [5, 5]),
        (1, [1, 1, 1], [1, 0, 0]),
        (1000, [7, 2, 1], [700, 200, 100]),
        (999, [0, 1], [0, 999]),
    ],
)
def test_allocate_sums_to_total(total, weights, expected):
    parts = allocate(total, weights)
    assert parts == expected
    assert sum(parts) == total


@pytest.mark.parametrize("weights", [[], [0, 0], [1, -1]])
def test_allocate_rejects_bad_weights(weights):
    with pytest.raises(MoneyError):
        allocate(100, weights)


def test_formatting():
    assert format_cents(123456) == "1234.56"
    assert format_cents(-5) == "-0.05"
    assert format_cents(0) == "0.00"
    assert display_cents(123456789) == "1,234,567.89"
    assert display_cents(-1500) == "(15.00)"

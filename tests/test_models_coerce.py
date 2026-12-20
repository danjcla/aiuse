"""Unit tests for numeric coercion helpers in aiuse.models."""

from __future__ import annotations

import math
from typing import Any

import pytest

from aiuse.models import coerce_float, coerce_int


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0.0),
        (1, 1.0),
        (-7, -7.0),
        (3.5, 3.5),
        (-2.25, -2.25),
        ("0", 0.0),
        ("42", 42.0),
        ("-12.5", -12.5),
        ("  1.25  ", 1.25),
    ],
)
def test_coerce_float_valid_values(value: Any, expected: float) -> None:
    result = coerce_float(value)
    assert result == expected
    assert type(result) is float


@pytest.mark.parametrize("value", [0.0, -0.0, "0.0", "-0.0", "-0", "-1e-400"])
def test_coerce_float_normalizes_negative_zero(value: Any) -> None:
    result = coerce_float(value)
    assert result == 0.0
    assert result is not None
    assert math.copysign(1.0, result) == 1.0


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "NaN",
        "inf",
        "-inf",
        "Infinity",
        "-Infinity",
        10**400,
        -(10**400),
        "1e400",
        "-1e400",
        "abc",
        "",
        "   ",
        [],
        {},
        object(),
    ],
)
def test_coerce_float_rejects_invalid_and_non_finite_values(value: Any) -> None:
    assert coerce_float(value) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (1, 1),
        (-7, -7),
        (0.0, 0),
        (-0.0, 0),
        (3.9, 3),
        (-2.9, -2),
        ("0", 0),
        ("-0.0", 0),
        ("42", 42),
        ("42.7", 42),
        ("-12.5", -12),
    ],
)
def test_coerce_int_valid_values(value: Any, expected: int) -> None:
    result = coerce_int(value)
    assert result == expected
    assert type(result) is int


def test_coerce_int_preserves_huge_exact_int() -> None:
    huge = 10**400
    assert coerce_int(huge) == huge
    assert coerce_int(-huge) == -huge
    # Precision beyond IEEE-754 float64 mantissa must stay exact too.
    precise = 2**60 + 1
    assert coerce_int(precise) == precise


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "inf",
        "-Infinity",
        "1e400",
        "-1e400",
        "abc",
        "",
        "   ",
        [],
        {},
        object(),
    ],
)
def test_coerce_int_rejects_invalid_and_non_finite_values(value: Any) -> None:
    assert coerce_int(value) is None

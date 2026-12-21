# tests/test_calc.py
"""
Unit tests for the calc engine (server.safe_eval_expr / server.handle_request).
No sockets: these call the pure functions directly, so they are fast.

Run (from the project root):
    python -m pytest tests/
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402
from server import safe_eval_expr  # noqa: E402


def calc(expr):
    """Send one calc request through handle_request with a fresh cache."""
    return server.handle_request(
        {"mode": "calc", "data": {"expr": expr}, "options": {"cache": False}},
        server.LRUCache(8),
    )


# ------------------------------------------------------------ comparisons ---
@pytest.mark.parametrize("expr, expected", [
    ("1 < 2", True), ("2 < 1", False),
    ("2 <= 2", True), ("3 <= 2", False),
    ("2 == 2", True), ("2 == 3", False),
    ("2 != 3", True), ("2 != 2", False),
    ("3 > 2", True), ("2 > 3", False),
    ("2 >= 2", True), ("1 >= 2", False),
])
def test_each_comparison_operator_returns_a_bool(expr, expected):
    assert safe_eval_expr(expr) is expected


def test_chained_comparison_means_and_of_pairs():
    assert safe_eval_expr("1 < 2 < 3") is True
    assert safe_eval_expr("1 < 2 < 1") is False
    assert safe_eval_expr("3 > 2 >= 2 == 2") is True


def test_comparison_works_on_computed_values():
    assert safe_eval_expr("sqrt(16) == 4") is True
    assert safe_eval_expr("pi > 3") is True


# --------------------------------------------------------- and / or / not ---
def test_not_returns_a_bool():
    assert safe_eval_expr("not (3 > 4)") is True
    assert safe_eval_expr("not 0") is True
    assert safe_eval_expr("not 5") is False


def test_and_or_on_comparisons():
    assert safe_eval_expr("1 < 2 and 3 >= 4") is False
    assert safe_eval_expr("1 < 2 or 3 >= 4") is True
    assert safe_eval_expr("not (pi > 3) or e < 3") is True


def test_and_or_always_return_a_bool_not_an_operand():
    # Python itself would return 2 and 0 here; our protocol returns booleans.
    assert safe_eval_expr("1 and 2") is True
    assert safe_eval_expr("0 or 0") is False
    assert safe_eval_expr("0 or 7") is True


def test_and_or_short_circuit():
    # The right side would divide by zero if it were evaluated.
    assert safe_eval_expr("0 and 1/0") is False
    assert safe_eval_expr("1 or 1/0") is True


# ------------------------------------------------------- number results -----
def test_integer_arithmetic_stays_integer():
    result = safe_eval_expr("1+2*3")
    assert result == 7 and type(result) is int


def test_float_arithmetic_stays_float():
    assert safe_eval_expr("7/2") == 3.5
    assert type(safe_eval_expr("sqrt(16)")) is float


# ------------------------------------------- edge cases -> error responses --
@pytest.mark.parametrize("expr", [
    "1/0",              # division by zero
    "sqrt(-1)",         # math domain error
    "9**9**9",          # would hang the server computing a huge integer
    "2**100000",        # same, a single huge power
    "10**3000 * 10**3000",  # huge integer built by multiplication
    "1e308 * 10",       # float overflows to inf (not valid JSON)
    "exp(1000)",        # OverflowError
    "   ",              # nothing to evaluate
    "1 +" * 2000 + "1", # far too long
    "(" * 500 + "1" + ")" * 500,  # nesting deep enough to break the parser
    "__import__('os')", # not an allowed function
    "'a' < 'b'",        # strings are not numbers
    "1 in 2",           # comparison operator we do not support
    "1 is 1",           # comparison operator we do not support
], ids=lambda expr: expr if len(expr) <= 30 else expr[:27] + "...")
def test_bad_or_dangerous_expression_gives_error_response(expr):
    resp = calc(expr)
    assert resp["ok"] is False and resp["error"]


@pytest.mark.parametrize("bad_request", [
    {"mode": "calc", "data": "1+2"},
    {"mode": "calc", "data": [1, 2]},
    {"mode": "calc", "data": {"expr": "1"}, "options": "yes"},
    {"mode": "gpt", "data": {"prompt": "hi"}, "options": [True]},
])
def test_data_or_options_that_are_not_objects_give_error_not_crash(bad_request):
    resp = server.handle_request(bad_request, server.LRUCache(8))
    assert resp["ok"] is False and resp["error"]


def test_boolean_result_travels_as_json_true_false():
    resp = calc("1 < 2")
    assert resp["ok"] is True and resp["result"] is True

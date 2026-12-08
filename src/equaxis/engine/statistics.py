"""Exact statistics on real scalar samples validated by the function registry."""

from collections.abc import Callable, Iterable

import sympy as sp

from .limits import ARITHMETIC

Arithmetic = Callable[[str, sp.Expr, sp.Expr], sp.Expr]


def _regular(operator: str, left: sp.Expr, right: sp.Expr) -> sp.Expr:
    return ARITHMETIC[operator](left, right)


def _reduce(operator: str, values: Iterable[sp.Expr], arithmetic: Arithmetic) -> sp.Expr:
    rest = iter(values)
    result = next(rest)
    for value in rest:
        result = arithmetic(operator, result, value)
    return result


def sum_values(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    return _reduce("+", values, arithmetic)


def product_values(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    return _reduce("*", values, arithmetic)


def mean(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    return arithmetic("/", sum_values(*values, arithmetic=arithmetic), sp.Integer(len(values)))


def median(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    ordered = sorted(values)
    middle, remainder = divmod(len(ordered), 2)
    if remainder:
        return ordered[middle]
    return mean(ordered[middle - 1], ordered[middle], arithmetic=arithmetic)


def _sum_squares(values: Iterable[sp.Expr], arithmetic: Arithmetic) -> sp.Expr:
    return _reduce("+", (arithmetic("^", value, sp.Integer(2)) for value in values), arithmetic)


def _variance(values: tuple[sp.Expr, ...], correction: int, arithmetic: Arithmetic) -> sp.Expr:
    center = mean(*values, arithmetic=arithmetic)
    squares = _sum_squares((arithmetic("-", value, center) for value in values), arithmetic)
    return arithmetic("/", squares, sp.Integer(len(values) - correction))


def variance(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    return _variance(values, 0, arithmetic)


def sample_variance(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    return _variance(values, 1, arithmetic)


def stdev(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    return sp.sqrt(variance(*values, arithmetic=arithmetic))


def sample_stdev(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    return sp.sqrt(sample_variance(*values, arithmetic=arithmetic))


def rms(*values: sp.Expr, arithmetic: Arithmetic = _regular) -> sp.Expr:
    return sp.sqrt(arithmetic("/", _sum_squares(values, arithmetic), sp.Integer(len(values))))

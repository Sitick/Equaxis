"""Ordinary Taylor expansions of supported scalar expressions."""

from dataclasses import dataclass

import sympy as sp
from sympy.polys.polyerrors import PolynomialError

from .ast import Span
from .diagnostics import Diagnostic, EngineError
from .limits import EvaluationBudget, check_number
from .numerics import calculate_number
from .symbolic_transformations import check_symbolic_size, substitute


MAX_TAYLOR_ORDER = 20
SERIES_NOTICE = (
    "Для точных данных коэффициенты сохраняют точность. Метка ≈ относится к численным значениям "
    "при вычислении полинома. Погрешность приближения исходной функции зависит от точки. "
    "Остаточный член O обозначает локальный порядок, без численной оценки погрешности."
)
_SHIFT = sp.Symbol("@taylor_shift", real=True)
_ENTIRE = (sp.sin, sp.cos, sp.sinh, sp.cosh, sp.exp)


@dataclass(frozen=True)
class TaylorRemainder:
    variable: str
    center: sp.Expr
    order: int


@dataclass(frozen=True)
class TaylorPolynomial:
    coefficients: tuple[sp.Expr, ...]  # Ascending powers of the displacement.
    remainder_order: int | None

    def expression(self, offset: sp.Expr) -> sp.Expr:
        preserve_center = bool(offset.free_symbols)
        terms = []
        for power, coefficient in enumerate(self.coefficients):
            if coefficient == 0:
                continue
            if power == 0:
                term = coefficient
            elif coefficient == 1:
                term = offset**power
            else:
                term = sp.Mul(coefficient, offset**power, evaluate=not preserve_center)
            terms.append(term)
        return sp.Add(*terms, evaluate=not preserve_center)

    def evaluate(self, offset: sp.Expr, budget: EvaluationBudget, span: Span | None,
                 precision: int, *, preserve_float: bool) -> sp.Expr:
        total = self.coefficients[-1]
        for coefficient in reversed(self.coefficients[:-1]):
            budget.consume(span, 2)
            product = calculate_number("*", total, offset, budget.limits, span, precision,
                                       preserve_float=preserve_float)
            total = calculate_number("+", product, coefficient, budget.limits, span, precision,
                                     preserve_float=preserve_float)
        return total


def _failure(code: str, message: str, span: Span | None) -> EngineError:
    return EngineError(Diagnostic(code, message, span))


def _unconfirmed(span: Span | None) -> EngineError:
    return _failure("unconfirmed_taylor_series", "Не удалось подтвердить обычное двустороннее разложение Тейлора", span)


def _require_analytic(expression: sp.Expr, span: Span | None) -> None:
    """Prove a local analytic composition before accepting a one-sided series."""
    for part in sp.preorder_traversal(expression):
        if _SHIFT not in part.free_symbols or part == _SHIFT or part.func in (sp.Add, sp.Mul, *_ENTIRE):
            continue
        if part.func is sp.Pow:
            base, exponent = part.args
            if exponent.is_Integer and exponent >= 0:
                continue
            center_value = base.subs(_SHIFT, 0)
            if exponent.is_Integer and center_value.is_zero is False:
                continue
            if center_value.is_positive is True:
                continue
            if center_value.is_zero is True:
                if exponent.is_Rational and not exponent.is_Integer:
                    raise _failure("unsupported_series_powers", "Разложение с дробными степенями не поддерживается", span)
                if exponent.is_Integer:
                    raise _failure("no_taylor_series", "В выбранной точке есть полюс или неопределённое деление", span)
        elif part.func is sp.log:
            center_value = part.args[0].subs(_SHIFT, 0)
            if center_value.is_positive is True:
                continue
            if center_value.is_zero is True:
                raise _failure("no_taylor_series", "В выбранной точке требуется логарифмический член", span)
        elif part.func is sp.Abs:
            argument = part.args[0]
            center_value = argument.subs(_SHIFT, 0)
            if center_value.is_positive is True or center_value.is_negative is True:
                continue
            if center_value.is_zero is True and argument.is_real is True and argument.diff(_SHIFT).subs(_SHIFT, 0).is_zero is False:
                raise _failure("no_two_sided_taylor", "В выбранной точке отсутствует двустороннее разложение Тейлора", span)
        elif part.func in (sp.tan, sp.atan, sp.asin, sp.acos, sp.tanh):
            center_value = part.args[0].subs(_SHIFT, 0)
            if center_value.is_real is True:
                if part.func in (sp.atan, sp.tanh):
                    continue
                if part.func is sp.tan and sp.cos(center_value).is_zero is False:
                    continue
                if part.func in (sp.asin, sp.acos) and (1 - center_value**2).is_positive is True:
                    continue
        raise _unconfirmed(span)


def build_taylor(
    expression: sp.Expr, variable: sp.Symbol, center: sp.Expr, order: int,
    domain_checks: list[sp.Expr], budget: EvaluationBudget, span: Span | None,
) -> TaylorPolynomial:
    displacement = _SHIFT + center
    try:
        shifted = substitute(expression, variable, displacement, budget, span)
        for guard in (shifted, *domain_checks):
            if guard is not shifted:
                guard = substitute(guard, variable, displacement, budget, span)
            size = check_symbolic_size(guard, budget.limits, span)
            budget.consume(span, size)
            _require_analytic(guard, span)
        budget.consume(span, (order + 1) * check_symbolic_size(shifted, budget.limits, span))
        series = sp.series(shifted, _SHIFT, 0, order + 1)
        polynomial = series.removeO()
        check_symbolic_size(polynomial, budget.limits, span)
        check_number(polynomial, budget.limits, span)
        coefficients = sp.Poly(polynomial, _SHIFT)
        terms = coefficients.all_coeffs()
        if coefficients.degree() > order or any(
            coefficient.has(sp.Piecewise, sp.Order, sp.oo, -sp.oo, sp.zoo, sp.nan)
            or coefficient.is_finite is False
            for coefficient in terms
        ):
            raise _unconfirmed(span)
    except (NotImplementedError, PolynomialError, ValueError, TypeError, ArithmeticError, AttributeError) as error:
        raise _unconfirmed(span) from error
    # An exact polynomial may lose terms above the requested order.
    exact = series.getO() is None and (polynomial == shifted or shifted.is_polynomial(_SHIFT) is True
                                       and sp.Poly(shifted, _SHIFT) == coefficients)
    return TaylorPolynomial(tuple(reversed(terms)), None if exact else order + 1)

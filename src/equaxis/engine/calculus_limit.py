"""Budgeted, explicitly directed SymPy limits shared by calculus operators."""

import sympy as sp

from .ast import LimitDirection, Span
from .diagnostics import Diagnostic, EngineError
from .limits import EvaluationBudget
from .symbolic_transformations import check_symbolic_size


def directed_limit(expression: sp.Expr, variable: sp.Symbol, point: sp.Expr, direction: str,
                   budget: EvaluationBudget, span: Span | None) -> sp.Expr | None:
    budget.consume(span, check_symbolic_size(expression, budget.limits, span))
    try:
        result = sp.limit(expression, variable, point, dir=direction)
    except (NotImplementedError, ValueError, TypeError, ArithmeticError, AttributeError):
        return None
    budget.consume(span, check_symbolic_size(result, budget.limits, span))
    return result


def scalar_limit(expression: sp.Expr, variable: sp.Symbol, point: sp.Expr, direction: LimitDirection | None,
                 budget: EvaluationBudget, span: Span | None) -> sp.Expr:
    def unconfirmed() -> EngineError:
        return EngineError(Diagnostic("unconfirmed_limit", "Не удалось подтвердить предел", span))

    def absent() -> EngineError:
        return EngineError(Diagnostic("limit_does_not_exist", "Предел не существует", span))

    def side(sign: str) -> sp.Expr:
        result = directed_limit(expression, variable, point, sign, budget, span)
        if isinstance(result, sp.AccumBounds) and expression.func in (sp.sin, sp.cos):
            phase = expression.args[0]
            # A rational phase is continuous on a sufficiently small punctured side.
            if phase.is_rational_function(variable) is True and directed_limit(
                phase, variable, point, sign, budget, span
            ) in (sp.oo, -sp.oo):
                raise absent()
        if result is None or result.has(sp.Piecewise, sp.Limit, sp.AccumBounds, sp.nan, sp.zoo):
            raise unconfirmed()
        if result.free_symbols - (expression.free_symbols - {variable} | point.free_symbols):
            raise unconfirmed()
        if result not in (sp.oo, -sp.oo) and (result.has(sp.oo, -sp.oo) or result.is_finite is False):
            raise unconfirmed()
        return result

    if point in (sp.oo, -sp.oo):
        return side("-" if point is sp.oo else "+")
    if direction is not None:
        return side("-" if direction == "left" else "+")
    left, right = side("-"), side("+")
    if left == right:
        return left
    if left in (sp.oo, -sp.oo) and right in (sp.oo, -sp.oo):
        raise absent()
    if left in (sp.oo, -sp.oo) or right in (sp.oo, -sp.oo):
        finite_side = right if left in (sp.oo, -sp.oo) else left
        if finite_side.is_finite is True:
            raise absent()
        raise unconfirmed()
    difference = left - right
    if difference.is_zero is True:
        return left
    if difference.is_zero is False:
        raise absent()
    raise unconfirmed()

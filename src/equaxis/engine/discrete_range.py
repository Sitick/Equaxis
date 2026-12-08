"""Inclusive finite ranges and verified analytic infinite aggregates."""

import sympy as sp
from sympy.calculus.util import continuous_domain

from .ast import DiscreteRange, Expression, infinity_sign
from .calculus_limit import directed_limit
from .diagnostics import Diagnostic, EngineError
from .limits import EvaluationBudget
from .symbolic_transformations import check_symbolic_size


def _failure(node: Expression, code: str, message: str) -> EngineError:
    return EngineError(Diagnostic(code, message, node.span))


def integer_bound(number: sp.Expr, approximate: bool, node: Expression) -> int:
    if approximate or not isinstance(number, sp.Integer) or infinity_sign(node):
        raise _failure(node, "invalid_discrete_bound", "Граница суммы или произведения должна быть точным целым числом")
    return int(number)


def finite_indices(lower: int, upper: int, node: DiscreteRange, budget: EvaluationBudget) -> range:
    # Each iteration must at least visit the operand and accumulate one result.
    budget.require(node.span, 2 * max(0, upper - lower + 1))
    return range(lower, upper + 1)


def infinite_aggregate(node: DiscreteRange, expression: sp.Expr, index: sp.Symbol, lower: int,
                       domain_checks: list[sp.Expr], budget: EvaluationBudget) -> sp.Expr:
    uncertain = _failure(node, "unconfirmed_discrete_convergence", "Не удалось подтвердить допустимость членов и сходимость")
    tail = sp.Interval(lower, sp.oo)
    indices = sp.Range(lower, sp.oo)
    try:
        for item in (expression, *domain_checks):
            budget.consume(node.span, check_symbolic_size(item, budget.limits, node.span))
            if item.free_symbols - {index}:
                # A parameter-dependent result requires proof with the stored assumptions only.
                if item.is_finite is not True:
                    raise uncertain
            domain = continuous_domain(item, index, tail)
            if domain != tail:
                missing = tail - domain
                if isinstance(missing, sp.FiniteSet):
                    if any(point.is_integer is True for point in missing):
                        raise _failure(node, "invalid_discrete_term", "Член ряда не определён на дискретном диапазоне")
                    if all(point.is_integer is False for point in missing):
                        continue
                if (indices - domain).is_empty is False:
                    raise _failure(node, "invalid_discrete_term", "Член ряда не определён на дискретном диапазоне")
                if indices.is_subset(domain) is not True:
                    raise uncertain
    except (NotImplementedError, ValueError, TypeError, ArithmeticError, AttributeError) as error:
        raise uncertain from error

    if node.notation == "sum_range":
        series = sp.Sum(expression, (index, lower, sp.oo))
        try:
            converges = series.is_convergent()
        except (NotImplementedError, ValueError, TypeError, ArithmeticError, AttributeError) as error:
            raise uncertain from error
        if converges is sp.S.false or converges is False:
            raise _failure(node, "divergent_sum", "Бесконечная сумма расходится")
        if converges is not sp.S.true and converges is not True:
            raise uncertain
        try:
            result = series.doit()
        except (NotImplementedError, ValueError, TypeError, ArithmeticError, AttributeError) as error:
            raise uncertain from error
    else:
        last = sp.Dummy("last", integer=True, positive=True)
        try:
            partial = sp.Product(expression, (index, lower, lower + last)).doit()
        except (NotImplementedError, ValueError, TypeError, ArithmeticError, AttributeError) as error:
            raise uncertain from error
        if partial.has(sp.Product, sp.Piecewise):
            raise uncertain
        result = directed_limit(partial, last, sp.oo, "-", budget, node.span)
        if result == 0:
            raise _failure(node, "zero_infinite_product", "Предел частичных произведений равен нулю")
        if result in (sp.oo, -sp.oo):
            raise _failure(node, "divergent_product", "У бесконечного произведения нет конечного предела")
        if result is None or result.is_zero is not False:
            raise uncertain

    budget.consume(node.span, check_symbolic_size(result, budget.limits, node.span))
    if result.has(sp.Sum, sp.Product, sp.Piecewise, sp.Limit, sp.AccumBounds) or result.is_finite is not True:
        raise uncertain
    return result

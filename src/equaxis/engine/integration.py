"""Ordinary real-interval integrals and bounded numerical quadrature."""

import mpmath
import sympy as sp
from sympy.calculus.util import continuous_domain

from equaxis.units.constants import BUILTIN_CONSTANTS

from .ast import Span
from .calculus_limit import directed_limit
from .diagnostics import Diagnostic, EngineError
from .functions import symbolic_result_functions
from .limits import EvaluationBudget, check_number
from .symbolic_transformations import check_symbolic_size


_CONSTANTS = frozenset(item.number for item in BUILTIN_CONSTANTS.values() if item.unit is None)
SYMBOLIC_RESULT_FUNCTIONS = symbolic_result_functions()
_ERROR_FUNCTIONS = {sp.erf: "erf", sp.erfc: "erfc", sp.erfi: "erfi"}
_QUADRATURE_FUNCTIONS = {
    sp.sin: "sin", sp.cos: "cos", sp.sinh: "sinh", sp.cosh: "cosh",
    sp.exp: "exp", sp.log: "ln", sp.atan: "atan", sp.Abs: "fabs",
    **_ERROR_FUNCTIONS,
}
_GUARD_DIGITS = 15
_MAX_QUADRATURE_DEGREE = 8
_MAX_BREAKS = 8


def _error(code: str, message: str, span: Span | None) -> EngineError:
    return EngineError(Diagnostic(code, message, span))


def _unsupported(span: Span | None) -> EngineError:
    return _error("unsupported_integral", "Интеграл нельзя представить поддерживаемым скалярным выражением", span)


def _uncertain(span: Span | None) -> EngineError:
    return _error("unconfirmed_integral_convergence", "Не удалось подтвердить сходимость интеграла", span)


def _conditional(span: Span | None) -> EngineError:
    return _error("unsupported_conditional_integral", "Результат интегрирования требует условий на параметры или пределы", span)


def _check_exact(result: sp.Expr, budget: EvaluationBudget, span: Span | None, *, definite: bool = False) -> bool:
    size = check_symbolic_size(result, budget.limits, span)
    budget.consume(span, size)
    if result.has(sp.Piecewise):
        raise _conditional(span)
    if definite:
        _finite_result(result, span)
    check_number(result, budget.limits, span)
    return all(
        isinstance(part, (sp.Symbol, sp.Rational, sp.Float)) or part in _CONSTANTS
        or type(part) in (sp.Add, sp.Mul, sp.Pow) or type(part) in SYMBOLIC_RESULT_FUNCTIONS
        for part in sp.preorder_traversal(result)
    )


def _integrate(expression: sp.Expr, variable, budget: EvaluationBudget, span: Span | None) -> sp.Expr:
    budget.consume(span, check_symbolic_size(expression, budget.limits, span))
    try:
        return sp.integrate(expression, variable, conds="piecewise")
    except (NotImplementedError, ValueError, TypeError, ArithmeticError, AttributeError):
        return sp.Integral(expression, variable)


def antiderivative(expression: sp.Expr, variable: sp.Symbol, budget: EvaluationBudget, span: Span | None) -> sp.Expr:
    result = _integrate(expression, variable, budget, span)
    if not _check_exact(result, budget, span):
        raise _unsupported(span)
    return result


def _domain(expression: sp.Expr, variable: sp.Symbol, interval: sp.Set,
            budget: EvaluationBudget, span: Span | None) -> sp.Set:
    budget.consume(span, check_symbolic_size(expression, budget.limits, span))
    if expression.has(*_ERROR_FUNCTIONS):
        # SymPy's domain checker does not know these entire functions. Check
        # their arguments, leaving domain-sensitive operations to SymPy.
        if expression.func in _ERROR_FUNCTIONS:
            return _domain(expression.args[0], variable, interval, budget, span)
        if expression.func in (sp.Add, sp.Mul):
            return sp.Intersection(*(_domain(arg, variable, interval, budget, span) for arg in expression.args))
    guards = []
    for power in expression.atoms(sp.Pow):
        if power.exp.is_Integer:
            continue
        if power.exp.free_symbols and power.base.is_positive is not True:
            raise _error("unsupported_integral_domain", "Для переменной степени не подтверждено положительное основание", span)
        if power.exp.is_Rational and power.exp.q % 2:
            # The engine uses principal powers. SymPy's domain helper treats odd roots as real.
            guards.append(sp.Pow(power.base, sp.S.Half, evaluate=False))
    if guards:
        expression = sp.Add(expression, *guards, evaluate=False)
    try:
        return continuous_domain(expression, variable, interval)
    except (NotImplementedError, ValueError, TypeError, ArithmeticError, AttributeError) as error:
        raise _error("unsupported_integral_domain", "Не удалось проверить область определения на интервале", span) from error


def _finite_result(result: sp.Expr, span: Span | None) -> None:
    if result in (sp.oo, -sp.oo):
        raise _error("divergent_integral", "Интеграл расходится", span)
    if result.has(sp.zoo, sp.nan, sp.oo, -sp.oo) or isinstance(result, sp.AccumBounds):
        raise _uncertain(span)


def _singular_segment(expression: sp.Expr, variable: sp.Symbol, start: sp.Expr, stop: sp.Expr,
                      budget: EvaluationBudget, span: Span | None) -> sp.Expr:
    primitive = _integrate(expression, variable, budget, span)
    if primitive.has(sp.Piecewise):
        raise _uncertain(span)
    if primitive.has(sp.Integral):
        raise _uncertain(span)
    values = []
    for bound, direction in ((start, "+"), (stop, "-")):
        value = directed_limit(primitive, variable, bound, direction, budget, span)
        if value is None:
            raise _uncertain(span)
        _finite_result(value, span)
        if value.is_finite is not True:
            raise _uncertain(span)
        values.append(value)
    return values[1] - values[0]


def definite_integral(
    expression: sp.Expr, variable: sp.Symbol, lower: sp.Expr, upper: sp.Expr,
    budget: EvaluationBudget, span: Span | None, *, precision: int | None,
) -> tuple[sp.Expr, bool]:
    if expression.is_real is False:
        raise _error("unsupported_integral_type", "Определённый интеграл требует вещественного выражения", span)
    if lower == upper and lower in (-sp.oo, sp.oo):
        raise _error("invalid_integral_bound", "Совпадающие бесконечные пределы недопустимы", span)

    if lower.free_symbols or upper.free_symbols:
        if _domain(expression, variable, sp.S.Reals, budget, span) != sp.S.Reals:
            raise _conditional(span)
        if lower == upper:
            return sp.S.Zero, False
        result = _integrate(expression, (variable, lower, upper), budget, span)
        if _check_exact(result, budget, span, definite=True):
            return result, False
        raise _unsupported(span)

    reverse = bool(lower > upper)
    start, stop = (upper, lower) if reverse else (lower, upper)
    interval = sp.Interval(start, stop)
    domain = _domain(expression, variable, interval, budget, span)
    missing = interval - domain
    if missing is not sp.S.EmptySet:
        if not isinstance(missing, sp.FiniteSet):
            if isinstance(missing, sp.Interval):
                raise _error("invalid_integral_domain", "Подынтегральное выражение не определено на части интервала", span)
            raise _error("unsupported_integral_domain", "Не удалось проверить особенности на интервале", span)
        if lower == upper:
            raise _error("invalid_integral_domain", "Подынтегральное выражение не определено в пределе", span)
        if len(missing) > _MAX_BREAKS:
            raise _uncertain(span)

    infinite = start is -sp.oo or stop is sp.oo
    if lower == upper:
        return sp.S.Zero, False
    # Each side of each singularity and each infinite tail must converge on its own.
    breaks = set(missing) | {start, stop}
    if start is -sp.oo and stop is sp.oo:
        breaks.add(sp.S.Zero)
    result = sp.S.Zero
    cuts = sorted(breaks)
    for a, b in zip(cuts, cuts[1:]):
        if a in missing or b in missing:
            segment = _singular_segment(expression, variable, a, b, budget, span)
        else:
            segment = _integrate(expression, (variable, a, b), budget, span)
        if segment.has(sp.Piecewise):
            raise _conditional(span)
        _finite_result(segment, span)
        if (infinite or missing) and segment.is_finite is not True:
            raise _uncertain(span)
        result += segment

    approximated = not _check_exact(result, budget, span)
    if approximated:
        if result.has(sp.Integral) and (infinite or missing):
            raise _uncertain(span)
        if precision is None or infinite or missing or expression.free_symbols - {variable}:
            raise _unsupported(span)
        result = _quadrature(expression, variable, start, stop, precision, budget, span)
    return (-result if reverse else result), approximated


def _quadrature(expression: sp.Expr, variable: sp.Symbol, start: sp.Expr, stop: sp.Expr, precision: int,
                budget: EvaluationBudget, span: Span | None) -> sp.Float:
    mp = mpmath.mp.clone()
    size = check_symbolic_size(expression, budget.limits, span)

    def compile_sample(part):
        if part == variable:
            return lambda x: x
        if isinstance(part, sp.Rational):
            return lambda x: mp.mpf(int(part.p)) / int(part.q)
        if isinstance(part, sp.Float):
            return lambda x: mp.make_mpf(part._mpf_)
        if part in (sp.pi, sp.E, sp.EulerGamma):
            name = {sp.pi: "pi", sp.E: "e", sp.EulerGamma: "euler"}[part]
            return lambda x: +getattr(mp, name)
        children = tuple(compile_sample(child) for child in part.args)
        if type(part) is sp.Add:
            return lambda x: mp.fsum(child(x) for child in children)
        if type(part) is sp.Mul:
            return lambda x: mp.fprod(child(x) for child in children)
        if type(part) is sp.Pow and isinstance(part.exp, (sp.Rational, sp.Float)):
            base, exponent = children
            return lambda x: mp.power(base(x), exponent(x))
        if len(children) == 1 and (name := _QUADRATURE_FUNCTIONS.get(type(part))) is not None:
            operation = getattr(mp, name)
            return lambda x: operation(children[0](x))
        raise _error("unsupported_integral_domain", "Подынтегральное выражение не входит в допустимый набор квадратуры", span)

    evaluate = compile_sample(expression)

    def sample(x):
        budget.consume(span, size)
        value = evaluate(x)
        if not isinstance(value, mp.mpf) or not mp.isfinite(value):
            raise _uncertain(span)
        return value

    estimates = []
    try:
        for refinement in (1, 2):
            mp.dps = precision + refinement * _GUARD_DIGITS
            a, b = (mp.mpf(str(bound.evalf(mp.dps + 5, strict=True))) for bound in (start, stop))
            if not a < b:
                raise _uncertain(span)
            panels = [a, b] if refinement == 1 else [a, (a + b) / 2, b]
            estimate, error = mp.quad(sample, panels, method="gauss-legendre", error=True,
                                      maxdegree=_MAX_QUADRATURE_DEGREE)
            if not mp.isfinite(estimate) or not mp.isfinite(error):
                raise _uncertain(span)
            estimates.append((estimate, error))
    except (ArithmeticError, ValueError, TypeError) as error:
        raise _uncertain(span) from error

    (first, first_error), (second, second_error) = estimates
    tolerance = abs(second) * mp.power(10, -precision)
    # Numerical zero alone cannot distinguish exact cancellation from unresolved oscillation.
    if second == 0 or max(abs(second - first), first_error, second_error) > tolerance:
        raise _uncertain(span)
    return sp.Float(second._mpf_, precision)

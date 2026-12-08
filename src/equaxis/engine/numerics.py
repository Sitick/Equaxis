"""Shared semantics for scalar arithmetic, comparisons and approximations."""

import sympy as sp

from .ast import Span
from .diagnostics import Diagnostic, EngineError, LocalMathError
from .limits import ARITHMETIC, EvaluationLimits, check_arithmetic, check_number


_COMPARISONS = {"==": sp.Eq, "!=": sp.Ne, "<": sp.Lt, ">": sp.Gt, "<=": sp.Le, ">=": sp.Ge}


def approximate_number(value: sp.Expr, precision: int) -> sp.Expr:
    return value.evalf(precision, maxn=max(100, precision + 20), strict=True)


def is_finite_number(value: sp.Expr, *, precision: int = 15) -> bool:
    if not isinstance(value, sp.Expr) or value.is_number is not True:
        return False
    if value.is_finite is not None:
        return value.is_finite
    # Some finite exact values, such as asin(2), have no SymPy finiteness assumption.
    return approximate_number(value, precision).is_finite is True


def calculate_number(
    operation: str, left: sp.Expr, right: sp.Expr, limits: EvaluationLimits,
    span: Span | None, precision: int, *, preserve_float: bool = False,
) -> sp.Expr:
    if (operation == "/" and right.is_zero is True) or (
        operation == "^" and left.is_zero is True and right.is_negative is True
    ):
        raise LocalMathError(Diagnostic("division_by_zero", "Деление на ноль", span))
    check_arithmetic(operation, left, right, limits, span)
    result = ARITHMETIC[operation](left, right)
    if operation in ("*", "/") and (
        getattr(left, "is_real", None) is False or getattr(right, "is_real", None) is False
    ):
        # SymPy can leave numeric products and quotients factored, including real results.
        real, imaginary = result.as_real_imag()
        result = real + sp.I * imaginary
    if preserve_float and not (isinstance(left, sp.Rational) and isinstance(right, sp.Rational)):
        result = retain_float(result, (left, right))
    check_number(result, limits, span)
    if not is_finite_number(result, precision=precision):
        raise EngineError(Diagnostic("numeric_error", "Операция не дала конечное число", span))
    return result


def stored_number(number: sp.Expr) -> sp.Expr:
    """Represent existing binary Float components as exact rationals."""
    return number.xreplace({value: sp.Rational(value) for value in number.atoms(sp.Float)})


def retain_float(result: sp.Expr, operands: tuple[sp.Expr, ...]) -> sp.Expr:
    """Keep a numerical zero or other simplified real result approximate."""
    if not isinstance(result, sp.Rational):
        return result
    precision = min((value._prec for operand in operands if not isinstance(operand, sp.Rational)
                     for value in operand.atoms(sp.Float)), default=None)
    return sp.Float(result, precision=precision) if precision is not None else result


def compare_numbers(operation: str, left: sp.Expr, right: sp.Expr, span: Span | None, precision: int) -> bool:
    if not is_finite_number(left, precision=precision) or not is_finite_number(right, precision=precision):
        raise EngineError(Diagnostic("numeric_error", "Сравнение требует конечных чисел", span))
    if operation not in ("==", "!="):
        if left.is_real is False or right.is_real is False:
            raise EngineError(Diagnostic(
                "unordered_comparison", "Упорядоченное сравнение комплексных чисел не определено", span,
            ))
        if left.is_real is not True or right.is_real is not True:
            raise EngineError(Diagnostic(
                "undecidable_comparison", "Не удалось подтвердить, что числа вещественные", span,
            ))

    diagnostic = Diagnostic("undecidable_comparison", "Не удалось определить результат сравнения", span)
    try:
        result = _COMPARISONS[operation](stored_number(left), stored_number(right))
    except (ArithmeticError, TypeError, ValueError) as error:
        raise EngineError(diagnostic) from error
    if result is sp.S.true or result is sp.S.false:
        return result is sp.S.true
    raise EngineError(diagnostic)

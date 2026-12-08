"""Scalar values shared by the evaluator and the units package."""

from collections.abc import Iterable
from dataclasses import dataclass, field

import sympy as sp

from .diagnostics import Diagnostic, EngineError
from .limits import DEFAULT_LIMITS, EvaluationLimits, check_number, check_precision
from .numerics import approximate_number
from .settings import CalculationSettings


@dataclass(frozen=True)
class ScalarValue:
    number: sp.Expr
    settings: CalculationSettings = field(default=CalculationSettings(), compare=False, repr=False, kw_only=True)
    limits: EvaluationLimits = field(default=DEFAULT_LIMITS, compare=False, repr=False, kw_only=True)
    significant_digits: int | None = field(default=None, compare=False, kw_only=True)
    explicit_approximation: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        check_source_digits(self.significant_digits)

    @property
    def is_approximate(self) -> bool:
        return self.explicit_approximation or self.significant_digits is not None or self.number.has(sp.Float)

    def approximate(self, *, limits: EvaluationLimits | None = None) -> sp.Expr:
        """Return a separate approximation bounded by calculation and source precision."""
        policy = self.limits if limits is None else limits
        check_precision(self.settings.precision, policy)
        check_number(self.number, policy)
        digits = self.settings.precision
        if self.significant_digits is not None:
            digits = min(digits, self.significant_digits)
        try:
            result = approximate_number(self.number, digits)
        except (ArithmeticError, ValueError, TypeError, RecursionError) as error:
            raise EngineError(Diagnostic("numeric_error", str(error))) from error
        if result.is_finite is not True:
            raise EngineError(Diagnostic("numeric_error", "Приближение не дало конечное число"))
        check_number(result, policy)
        return result


def check_source_digits(digits: int | None) -> None:
    if digits is not None and (type(digits) is not int or digits < 1):
        raise ValueError("Некорректное число значащих цифр")


def minimum_source_digits(digits: Iterable[int | None]) -> int | None:
    return min((value for value in digits if value is not None), default=None)


def has_explicit_approximation(values: Iterable[object]) -> bool:
    return any(isinstance(value, ScalarValue) and value.explicit_approximation for value in values)


def raw_number(value: sp.Expr | ScalarValue) -> sp.Expr:
    return value.number if isinstance(value, ScalarValue) else value


def with_source_precision(
    number: sp.Expr, digits: int | None, settings: CalculationSettings, limits: EvaluationLimits,
    *, explicit_approximation: bool = False,
) -> sp.Expr | ScalarValue:
    if digits is None and not explicit_approximation:
        return number
    return ScalarValue(number, settings=settings, limits=limits, significant_digits=digits,
                       explicit_approximation=explicit_approximation)

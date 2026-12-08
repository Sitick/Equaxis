"""Linear quantities stored in canonical SI units."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TypeAlias

import sympy as sp

from equaxis.engine.ast import Span
from equaxis.engine.diagnostics import Diagnostic, EngineError
from equaxis.engine.limits import DEFAULT_LIMITS, EvaluationBudget, EvaluationLimits, check_number, check_precision, fail_limit
from equaxis.engine.numerics import calculate_number, is_finite_number
from equaxis.engine.scalar_value import ScalarValue
from equaxis.engine.settings import CalculationSettings

from .definitions import UnitDefinition, UnitKind, check_kind_dimension, check_scale_limit, unit_budget
from .dimensions import Dimension
from .parser import ParsedUnit


Unit: TypeAlias = UnitDefinition | ParsedUnit
_DEFAULT_SETTINGS = CalculationSettings()


def _unit_kind(unit: Unit, span: Span | None = None) -> UnitKind:
    if isinstance(unit, (UnitDefinition, ParsedUnit)):
        return unit.kind
    fail_limit("invalid_unit_definition", "Требуется определение или разобранное выражение единицы", span)


def _check_number_tree(number: sp.Expr, limits: EvaluationLimits, span: Span | None) -> None:
    # Bound the work of SymPy's traversal of caller-supplied numeric expressions.
    pending = [(number, 1)]
    remaining = limits.max_ast_nodes
    while pending:
        part, depth = pending.pop()
        remaining -= 1
        if depth > limits.max_ast_depth:
            fail_limit("expression_too_deep", "Число физической величины слишком глубоко вложено", span)
        if len(pending) + len(part.args) > remaining:
            fail_limit("ast_limit_exceeded", "Число физической величины содержит слишком много узлов", span)
        pending.extend((child, depth + 1) for child in part.args)


def _checked_number(
    number: int | sp.Expr, settings: CalculationSettings, limits: EvaluationLimits, span: Span | None,
) -> sp.Expr:
    if not isinstance(settings, CalculationSettings) or not isinstance(limits, EvaluationLimits):
        fail_limit("invalid_quantity_value", "Некорректные настройки числового значения физической величины", span)
    check_precision(settings.precision, limits, span)
    if type(number) is int:
        if number.bit_length() > limits.max_integer_bits:
            fail_limit("numeric_limit_exceeded", "Число физической величины превышает допустимый размер", span)
        number = sp.Integer(number)
    if not isinstance(number, sp.Expr):
        fail_limit("invalid_quantity_value", "Физическая величина требует конечного числа SymPy", span)
    _check_number_tree(number, limits, span)
    try:
        check_number(number, limits, span)
        if not number.free_symbols and is_finite_number(number, precision=settings.precision):
            return number
    except (ArithmeticError, ValueError, TypeError, RecursionError) as error:
        raise EngineError(Diagnostic("invalid_quantity_value", "Не удалось проверить число физической величины", span)) from error
    fail_limit("invalid_quantity_value", "Физическая величина требует конечного числа без свободных имён", span)


def _convert(
    operator: str, number: sp.Expr, scale: sp.Expr, settings: CalculationSettings,
    budget: EvaluationBudget, span: Span | None,
) -> sp.Expr:
    if operator in ("*", "/"):
        check_scale_limit(scale, budget.limits, span)
    budget.consume(span)
    try:
        result = calculate_number(operator, number, scale, budget.limits, span, settings.precision)
    except (ArithmeticError, ValueError, TypeError, RecursionError) as error:
        raise EngineError(Diagnostic("numeric_error", "Не удалось преобразовать числовое значение единицы", span)) from error
    _check_number_tree(result, budget.limits, span)
    return result


def _check_kind(number: sp.Expr, dimension: Dimension, kind: UnitKind) -> None:
    if kind is UnitKind.LINEAR:
        return
    check_kind_dimension(dimension, kind)
    if number.is_real is not True:
        fail_limit("invalid_quantity_value", "Температура, температурный интервал и угол должны быть вещественными")
    if kind is UnitKind.ABSOLUTE_TEMPERATURE and number.is_nonnegative is not True:
        fail_limit("below_absolute_zero", "Абсолютная температура должна быть не ниже 0 K")


@dataclass(frozen=True, slots=True)
class QuantityValue:
    canonical: sp.Expr
    dimension: Dimension
    kind: UnitKind = UnitKind.LINEAR
    preferred_unit: Unit | None = field(default=None, compare=False)
    settings: CalculationSettings = field(default=_DEFAULT_SETTINGS, compare=False, repr=False, kw_only=True)
    limits: EvaluationLimits = field(default=DEFAULT_LIMITS, compare=False, repr=False, kw_only=True)
    significant_digits: int | None = field(default=None, compare=False, kw_only=True)
    explicit_approximation: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.dimension, Dimension):
            fail_limit("invalid_dimension", "Физической величине требуется размерность")
        if not isinstance(self.kind, UnitKind):
            fail_limit("unsupported_unit_kind", "Неизвестный семантический вид физической величины")
        if self.preferred_unit is not None and not self.compatible_with(self.preferred_unit):
            fail_limit("incompatible_dimensions", "Единица отображения несовместима с физической величиной")
        number = _checked_number(self.canonical, self.settings, self.limits, None)
        _check_kind(number, self.dimension, self.kind)
        if self.significant_digits is not None and (
            type(self.significant_digits) is not int or self.significant_digits < 1
        ):
            fail_limit("invalid_quantity_value", "Некорректная исходная точность физической величины")
        if type(self.explicit_approximation) is not bool:
            fail_limit("invalid_quantity_value", "Некорректная метка приближения физической величины")
        object.__setattr__(self, "canonical", number)

    @classmethod
    def from_unit(
        cls, value: int | sp.Expr | ScalarValue, unit: Unit, *,
        settings: CalculationSettings | None = None, limits: EvaluationLimits | None = None,
        budget: EvaluationBudget | None = None, span: Span | None = None,
    ) -> QuantityValue:
        kind = _unit_kind(unit, span)
        digits = None
        explicit = False
        if isinstance(value, ScalarValue):
            digits = value.significant_digits
            explicit = value.explicit_approximation
            if settings is None:
                settings = value.settings
            if limits is None and budget is None:
                limits = value.limits
            value = value.number
        if settings is None:
            settings = _DEFAULT_SETTINGS
        policy = unit_budget(limits, budget)
        number = _checked_number(value, settings, policy.limits, span)
        canonical = _convert("*", number, unit.scale, settings, policy, span)
        if unit.offset:
            check_scale_limit(unit.offset, policy.limits, span)
            canonical = _convert("+", canonical, unit.offset, settings, policy, span)
        try:
            return cls(
                canonical, unit.dimension, kind, unit, significant_digits=digits, settings=settings, limits=policy.limits,
                explicit_approximation=explicit,
            )
        except EngineError as error:
            raise EngineError(replace(error.diagnostic, span=span)) from error

    def compatible_with(self, unit: Unit) -> bool:
        return _unit_kind(unit) is self.kind and unit.dimension == self.dimension

    def value_in(
        self, unit: Unit, *, limits: EvaluationLimits | None = None,
        budget: EvaluationBudget | None = None, span: Span | None = None,
    ) -> sp.Expr:
        kind = _unit_kind(unit, span)
        if unit.dimension != self.dimension:
            fail_limit("incompatible_dimensions", "Нельзя преобразовать величину в единицу другой размерности", span)
        if kind is not self.kind:
            fail_limit("incompatible_quantity_kinds", "Преобразование должно сохранять семантический вид величины", span)
        if limits is None and budget is None:
            limits = self.limits
        policy = unit_budget(limits, budget)
        number = _checked_number(self.canonical, self.settings, policy.limits, span)
        if unit.offset:
            check_scale_limit(unit.offset, policy.limits, span)
            number = _convert("-", number, unit.offset, self.settings, policy, span)
        return _convert("/", number, unit.scale, self.settings, policy, span)

    def approximate(self) -> sp.Expr:
        settings = self.settings
        if self.significant_digits is not None and self.significant_digits < settings.precision:
            settings = CalculationSettings(self.significant_digits)
        return ScalarValue(self.canonical, settings=settings, limits=self.limits).approximate()

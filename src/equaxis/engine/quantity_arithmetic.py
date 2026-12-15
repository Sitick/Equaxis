"""Dimension checks and linear quantity operations over canonical SI numbers."""

from dataclasses import dataclass, replace
from fractions import Fraction
from typing import NoReturn

import sympy as sp

from equaxis.units import DIMENSIONLESS, Dimension, QuantityValue, UnitKind, parse_unit
from equaxis.units.dimensions import MAX_DIMENSION_DENOMINATOR, MAX_DIMENSION_NUMERATOR
from equaxis.units.values import Unit

from .ast import Span
from .diagnostics import Diagnostic, EngineError, LocalMathError
from .functions import BuiltinFunction
from .limits import EvaluationBudget
from .numerics import calculate_number, compare_numbers
from .scalar_value import ScalarValue, minimum_source_digits, raw_number, with_source_precision
from .settings import CalculationSettings
from .undefined import UndefinedValue


_PRESERVE = frozenset({"abs", "re", "im", "conjugate"})
_SAME_DIMENSION = frozenset({
    "sum", "mean", "median", "min", "max", "variance", "sample_variance", "stdev", "sample_stdev", "rms",
})
_SQUARED = frozenset({"variance", "sample_variance"})
_DIMENSIONLESS_ONLY = frozenset({
    "exp", "ln", "log", "log10", "log2", "sin", "cos", "tan", "cot", "asin", "acos", "atan", "atan2", "acot",
    "sinh", "cosh", "tanh", "coth", "asinh", "acosh", "atanh", "acoth", "factorial", "binomial",
    "erf", "erfc", "erfi",
})
_ROOTS = frozenset({"sqrt", "root"})
_TRIGONOMETRIC = frozenset({"sin", "cos", "tan", "cot"})
_ABSOLUTE = UnitKind.ABSOLUTE_TEMPERATURE
_INTERVAL = UnitKind.TEMPERATURE_INTERVAL
_ANGLE = UnitKind.ANGLE
_LINEAR = UnitKind.LINEAR
Numeric = sp.Expr | ScalarValue | QuantityValue | UndefinedValue


def _dimensioned_argument_message(name: str) -> str:
    if name in _TRIGONOMETRIC:
        return f"{name}: Ожидается безразмерный аргумент (в радианах) или величина с единицей измерения угла"
    return f"{name}: ожидается безразмерный аргумент"


def _dimension(value: Numeric) -> Dimension:
    return (value.dimension or DIMENSIONLESS) if isinstance(value, (QuantityValue, UndefinedValue)) else DIMENSIONLESS


def _preferred(value: Numeric) -> Unit | None:
    return value.preferred_unit if isinstance(value, (QuantityValue, UndefinedValue)) else None


def numeric_number(value: Numeric) -> sp.Expr:
    if isinstance(value, UndefinedValue):
        raise EngineError(Diagnostic("undefined_value", "Операция требует определённого числа"))
    return value.canonical if isinstance(value, QuantityValue) else raw_number(value)


def _kind(value: Numeric) -> UnitKind:
    return value.kind if isinstance(value, (QuantityValue, UndefinedValue)) else _LINEAR


def _is_scalar(value: Numeric) -> bool:
    return not isinstance(value, QuantityValue) and (
        not isinstance(value, UndefinedValue) or value.dimension in (None, DIMENSIONLESS) and value.kind is _LINEAR
    )


def source_digits(values: tuple[Numeric, ...]) -> int | None:
    return minimum_source_digits(
        value.significant_digits for value in values if isinstance(value, (ScalarValue, QuantityValue))
    )


@dataclass(frozen=True)
class QuantityArithmetic:
    budget: EvaluationBudget
    settings: CalculationSettings
    span: Span | None

    def fail(self, code: str, message: str) -> NoReturn:
        raise EngineError(Diagnostic(code, message, self.span))

    def check_dimension(self, left: Numeric, right: Numeric) -> None:
        self.budget.consume(self.span)
        if _dimension(left) != _dimension(right):
            self.fail("incompatible_dimensions", "Операция требует одинаковых размерностей")

    def _check_kind(self, left: Numeric, right: Numeric) -> None:
        if _kind(left) is not _kind(right):
            self.fail("incompatible_quantity_kinds", "Операция требует величин одного семантического вида")

    def _interval_unit(self, value: Numeric) -> Unit:
        unit = _preferred(value)
        name = unit.interval_name if unit is not None else None
        return parse_unit(name or "delta_K", budget=self.budget)

    def _additive_kind(self, operator: str, left: Numeric, right: Numeric) -> tuple[UnitKind, Unit | None]:
        self.check_dimension(left, right)
        kinds = _kind(left), _kind(right)
        if kinds == (_ABSOLUTE, _ABSOLUTE) and operator == "-":
            return _INTERVAL, self._interval_unit(left)
        if kinds == (_ABSOLUTE, _INTERVAL):
            return _ABSOLUTE, _preferred(left)
        if kinds == (_INTERVAL, _ABSOLUTE) and operator == "+":
            return _ABSOLUTE, _preferred(right)
        if _ABSOLUTE in kinds:
            self.fail("invalid_temperature_operation", "Недопустимое сложение или вычитание абсолютной температуры")
        self._check_kind(left, right)
        return kinds[0], _preferred(left)

    def _multiplicative_kind(self, operator: str, left: Numeric, right: Numeric) -> tuple[UnitKind, Unit | None]:
        if _is_scalar(right):
            quantity, scalar = left, right
        elif operator == "*" and _is_scalar(left):
            quantity, scalar = right, left
        else:
            return _LINEAR, None
        kind = _kind(quantity)
        if isinstance(scalar, UndefinedValue):
            return kind, _preferred(quantity)
        if kind is not _LINEAR and numeric_number(scalar).is_real is not True:
            self.fail("invalid_quantity_value", "Для масштабирования угла или температуры требуется вещественное число")
        if kind is _ABSOLUTE and numeric_number(scalar).is_nonnegative is not True:
            self.fail("invalid_temperature_operation", "Масштаб абсолютной температуры должен быть неотрицательным")
        return kind, _preferred(quantity)

    def _combine(
        self, operator: str, left: Dimension, right: Dimension | Fraction,
    ) -> Dimension:
        self.budget.consume(self.span)
        try:
            if isinstance(right, Fraction):
                return left**right
            return left * right if operator == "*" else left / right
        except EngineError as error:
            raise EngineError(replace(error.diagnostic, span=self.span)) from error

    def _power_dimension(self, base: Dimension, exponent: sp.Expr) -> Dimension:
        if not isinstance(exponent, sp.Rational):
            self.fail("invalid_quantity_exponent", "Степень физической величины должна быть точным рациональным числом")
        if not -MAX_DIMENSION_NUMERATOR <= exponent.p <= MAX_DIMENSION_NUMERATOR or exponent.q > MAX_DIMENSION_DENOMINATOR:
            self.fail("dimension_limit_exceeded", "Превышен предел рациональной степени размерности")
        power = Fraction(int(exponent.p), int(exponent.q))
        return self._combine("^", base, power)

    def result(
        self, number: sp.Expr, dimension: Dimension, preferred: Unit | None = None,
        *, kind: UnitKind = _LINEAR, significant_digits: int | None = None, explicit_approximation: bool = False,
    ) -> Numeric:
        if dimension.is_dimensionless and kind is _LINEAR:
            return with_source_precision(number, significant_digits, self.settings, self.budget.limits,
                                         explicit_approximation=explicit_approximation)
        try:
            return QuantityValue(
                number, dimension, kind, preferred, settings=self.settings, limits=self.budget.limits,
                significant_digits=significant_digits, explicit_approximation=explicit_approximation,
            )
        except EngineError as error:
            raise EngineError(replace(error.diagnostic, span=self.span)) from error

    def unary(self, operator: str, value: QuantityValue | UndefinedValue) -> Numeric:
        self.budget.consume(self.span)
        if operator == "-" and value.kind is _ABSOLUTE:
            self.fail("invalid_temperature_operation", "Отрицание готовой абсолютной температуры недопустимо")
        if isinstance(value, UndefinedValue):
            return value
        number = value.canonical if operator == "+" else -value.canonical
        return self.result(
            number, value.dimension, value.preferred_unit, kind=value.kind, significant_digits=value.significant_digits,
            explicit_approximation=value.explicit_approximation,
        )

    def binary(self, operator: str, left: Numeric, right: Numeric) -> Numeric:
        left_dim, right_dim = _dimension(left), _dimension(right)
        missing = isinstance(left, UndefinedValue) or isinstance(right, UndefinedValue)
        unknown_left = isinstance(left, UndefinedValue) and left.dimension is None
        unknown_right = isinstance(right, UndefinedValue) and right.dimension is None
        kind, preferred = _LINEAR, None
        if operator in ("+", "-"):
            if unknown_left or unknown_right:
                # The additive constraint determines the missing operand's dimension.
                known = right if unknown_left else left
                unknown = UndefinedValue(
                    known.dimension if isinstance(known, (UndefinedValue, QuantityValue)) else DIMENSIONLESS,
                    _preferred(known), _kind(known),
                )
                left = unknown if unknown_left else left
                right = unknown if unknown_right else right
            kind, preferred = self._additive_kind(operator, left, right)
            dimension = _dimension(left) if not (unknown_left and unknown_right) else None
        elif operator == "^":
            if not _is_scalar(right):
                self.fail("invalid_quantity_exponent", "Показатель степени должен быть безразмерным")
            if _kind(left) in (_ABSOLUTE, _ANGLE):
                self.fail("unsupported_quantity_operation", "Степень для абсолютной температуры или угла не определена")
            exponent = None if isinstance(right, UndefinedValue) else numeric_number(right)
            dimension = None if unknown_left else DIMENSIONLESS if left_dim.is_dimensionless else (
                self._power_dimension(left_dim, exponent) if exponent is not None else None
            )
            if exponent == 1:
                kind, preferred = _kind(left), _preferred(left)
        else:
            dimension = self._combine(operator, left_dim, right_dim)
            kind, preferred = self._multiplicative_kind(operator, left, right)
            if (unknown_left or unknown_right) and kind is _LINEAR:
                dimension, preferred = None, None
        self.budget.consume(self.span)
        if missing:
            if operator == "/" and not isinstance(right, UndefinedValue) and numeric_number(right).is_zero is True:
                raise LocalMathError(Diagnostic("division_by_zero", "Деление на ноль", self.span),
                                     UndefinedValue(dimension, preferred, kind))
            return UndefinedValue(dimension, preferred, kind)
        explicit = any(getattr(value, "explicit_approximation", False) for value in (left, right))
        try:
            number = calculate_number(
                operator, numeric_number(left), numeric_number(right), self.budget.limits, self.span, self.settings.precision,
                preserve_float=self.budget.preserve_float or explicit,
            )
        except LocalMathError as error:
            raise LocalMathError(error.diagnostic, UndefinedValue(dimension, preferred, kind)) from error
        return self.result(number, dimension, preferred, kind=kind, significant_digits=source_digits((left, right)),
                           explicit_approximation=explicit)

    def compare(self, operator: str, left: Numeric, right: Numeric) -> bool:
        self.check_dimension(left, right)
        self._check_kind(left, right)
        self.budget.consume(self.span)
        return compare_numbers(operator, numeric_number(left), numeric_number(right), self.span, self.settings.precision)

    def builtin(self, name: str, function: BuiltinFunction, values: tuple[Numeric, ...]) -> Numeric:
        first = values[0]
        dimension, preferred = _dimension(first), _preferred(first)
        kind = _kind(first)
        if name in _TRIGONOMETRIC and kind is _ANGLE:
            return self._builtin_result(name, function, values, DIMENSIONLESS, None, _LINEAR)
        if name in _SAME_DIMENSION:
            for value in values[1:]:
                self.check_dimension(first, value)
                self._check_kind(first, value)
            if kind is _ABSOLUTE and name in ("sum", "rms"):
                self.fail("invalid_temperature_operation", f"{name}: операция над абсолютной температурой недопустима")
            if name in _SQUARED:
                dimension, preferred, kind = self._combine("^", dimension, Fraction(2)), None, _LINEAR
            elif kind is _ABSOLUTE and name in ("stdev", "sample_stdev"):
                kind, preferred = _INTERVAL, self._interval_unit(first)
        elif name == "prod":
            if any(_kind(value) is _ABSOLUTE for value in values):
                self.fail("invalid_temperature_operation", "prod для абсолютных температур не определена. Используйте *")
            dimension, preferred, kind = DIMENSIONLESS, None, _LINEAR
            for value in values:
                dimension = self._combine("*", dimension, _dimension(value))
            quantities = [value for value in values if isinstance(value, QuantityValue)]
            if len(quantities) == 1 and quantities[0].kind in (_ANGLE, _INTERVAL):
                kind, preferred = quantities[0].kind, quantities[0].preferred_unit
        elif name in _ROOTS:
            if kind in (_ABSOLUTE, _ANGLE):
                self.fail("unsupported_quantity_operation", "Корень для абсолютной температуры или угла не определён")
            if name == "root":
                degree_value = values[1]
                if isinstance(degree_value, UndefinedValue) and _is_scalar(degree_value):
                    return self._builtin_result(name, function, values, None, None, _LINEAR)
                degree = numeric_number(degree_value)
                if not _is_scalar(values[1]) or not isinstance(degree, sp.Integer) or degree <= 0:
                    self.fail("invalid_quantity_exponent", "Степень корня должна быть безразмерным положительным целым")
                if degree > MAX_DIMENSION_DENOMINATOR:
                    self.fail("dimension_limit_exceeded", "Превышен предел степени корня физической величины")
            else:
                degree = sp.S(2)
            dimension, preferred, kind = self._power_dimension(dimension, 1 / degree), None, _LINEAR
        elif name in _DIMENSIONLESS_ONLY:
            self.fail("dimensioned_argument", _dimensioned_argument_message(name))
        elif name not in _PRESERVE:
            self.fail("unsupported_quantity_operation", f"{name}: операция с физической величиной пока не поддерживается")
        elif name == "im" and kind is _ABSOLUTE:
            self.fail("invalid_temperature_operation", "Мнимая часть для абсолютной температуры не определена")
        return self._builtin_result(name, function, values, dimension, preferred, kind)

    def _builtin_result(self, name, function, values, dimension, preferred, kind):
        undefined = UndefinedValue(dimension, preferred, kind)
        if any(isinstance(value, UndefinedValue) for value in values):
            function.check_known_arguments(values, numeric_number, self.span, self.budget)
            return undefined
        try:
            number = function.calculate(
                tuple(map(numeric_number, values)), self.span, precision=self.settings.precision, budget=self.budget, name=name,
            )
        except LocalMathError as error:
            raise LocalMathError(error.diagnostic, undefined) from error
        return self.result(number, dimension, preferred, kind=kind, significant_digits=source_digits(values))

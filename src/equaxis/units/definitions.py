"""Checked unit definitions and exact, bounded scale arithmetic."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from fractions import Fraction
from functools import cached_property
import re
from typing import TYPE_CHECKING
import unicodedata

if TYPE_CHECKING:
    import sympy as sp

from equaxis.engine.ast import Span
from equaxis.engine.limits import (
    ARITHMETIC, DEFAULT_LIMITS, EvaluationBudget, EvaluationLimits, check_arithmetic, check_number, fail_limit,
)

from .dimensions import Dimension, MAX_DIMENSION_DENOMINATOR, MAX_DIMENSION_NUMERATOR, TEMPERATURE


MAX_UNIT_NAME_LENGTH = 64
MAX_UNIT_ALIASES = 64
MAX_UNIT_SOURCE_LENGTH = 4096
MAX_SCALE_BITS = 8192
_NAME = re.compile(r"(?:[A-Za-zµμΩΔ][A-Za-z0-9_µμΩΔ]*|Δ?°[CF]|°|[′″])")
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?::[A-Za-zµ][A-Za-z0-9_µ]*)?")


def normalize_unit_name(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > MAX_UNIT_NAME_LENGTH:
        return None
    name = unicodedata.normalize("NFC", value)
    return name if _NAME.fullmatch(name) else None


class UnitKind(StrEnum):
    LINEAR = "linear"
    ANGLE = "angle"
    ABSOLUTE_TEMPERATURE = "absolute_temperature"
    TEMPERATURE_INTERVAL = "temperature_interval"


def check_kind_dimension(dimension: Dimension, kind: UnitKind) -> None:
    if (kind is UnitKind.ANGLE and not dimension.is_dimensionless) or (
        kind in (UnitKind.ABSOLUTE_TEMPERATURE, UnitKind.TEMPERATURE_INTERVAL) and dimension != TEMPERATURE
    ):
        fail_limit("invalid_dimension", "Размерность не соответствует семантическому виду величины")


def unit_budget(limits: EvaluationLimits | None, budget: EvaluationBudget | None) -> EvaluationBudget:
    if budget is None:
        return EvaluationBudget(DEFAULT_LIMITS if limits is None else limits)
    if limits is not None and budget.limits != limits:
        raise ValueError("Переданные лимиты и бюджет операций должны совпадать")
    return budget


def _scale_bits(value: sp.Expr, maximum: int, span: Span | None) -> int:
    """Bound the exact expression before SymPy checks assumptions or constructs products."""
    import sympy as sp

    remaining = 128

    def visit(part: sp.Expr, depth: int) -> int:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 16:
            fail_limit("numeric_limit_exceeded", "Выражение масштаба слишком сложное", span)
        if isinstance(part, sp.Rational):
            bits = max(int(part.p).bit_length(), int(part.q).bit_length())
        elif part is sp.pi or part is sp.E:
            bits = 2
        elif isinstance(part, (sp.Mul, sp.Add)):
            bits = sum(visit(child, depth + 1) for child in part.args)
            if isinstance(part, sp.Add):
                bits += (len(part.args) - 1).bit_length()
        elif (
            isinstance(part, sp.Pow) and isinstance(part.exp, sp.Rational)
            or isinstance(part, sp.exp) and isinstance(part.args[0], sp.Rational)
        ):
            base, exponent = (sp.E, part.args[0]) if isinstance(part, sp.exp) else part.args
            if abs(exponent.p) > MAX_DIMENSION_NUMERATOR or exponent.q > MAX_DIMENSION_DENOMINATOR:
                fail_limit("dimension_limit_exceeded", "Степень масштаба превышает допустимый предел", span)
            bits = visit(base, depth + 1) * max(1, abs(int(exponent.p)))
        else:
            fail_limit("invalid_unit_scale", "Коэффициент единицы должен быть точным числовым выражением", span)
        if bits > maximum:
            fail_limit("numeric_limit_exceeded", "Масштаб единицы превышает допустимый размер", span)
        return bits

    return visit(value, 1)


def _checked_coefficient(value: int | Fraction | sp.Expr, *, positive: bool) -> int | Fraction | sp.Expr:
    if type(value) in (int, Fraction):
        if max(value.numerator.bit_length(), value.denominator.bit_length()) > MAX_SCALE_BITS:
            fail_limit("numeric_limit_exceeded", "Коэффициент единицы превышает допустимый размер")
        valid = not positive or value > 0
    else:
        _scale_bits(value, MAX_SCALE_BITS, None)
        valid = value.is_real is True and value.is_finite is True and (not positive or value.is_positive is True)
    if not valid:
        fail_limit("invalid_unit_scale", "Требуется конечный вещественный коэффициент и положительный масштаб")
    return value


def _sympy_coefficient(value: int | Fraction | sp.Expr) -> sp.Expr:
    if type(value) in (int, Fraction):
        from sympy import Rational

        return Rational(value.numerator, value.denominator)
    return value


def exact_coefficient(value: int | Fraction | sp.Expr, *, positive: bool) -> sp.Expr:
    return _sympy_coefficient(_checked_coefficient(value, positive=positive))


@dataclass(frozen=True, init=False)
class UnitDefinition:
    identifier: str
    name: str
    symbol: str
    dimension: Dimension
    _scale: int | Fraction | sp.Expr = field(repr=False)
    _offset: int | Fraction | sp.Expr = field(repr=False)
    _scale_times_pi: bool = field(repr=False)
    kind: UnitKind = UnitKind.LINEAR
    allow_prefixes: bool = False
    aliases: tuple[str, ...] = ()
    source: str | None = None
    interval_name: str | None = None
    si_coherent: bool = field(default=False, compare=False)

    def __init__(
        self, identifier: str, name: str, symbol: str, dimension: Dimension,
        scale: int | Fraction | sp.Expr = 1, offset: int | Fraction | sp.Expr = 0,
        kind: UnitKind = UnitKind.LINEAR, allow_prefixes: bool = False, aliases: tuple[str, ...] = (),
        source: str | None = None, interval_name: str | None = None, si_coherent: bool = False,
        *, scale_times_pi: bool = False,
    ):
        for field_name, value in (
            ("identifier", identifier), ("name", name), ("symbol", symbol), ("dimension", dimension),
            ("kind", kind), ("allow_prefixes", allow_prefixes), ("aliases", aliases), ("source", source),
            ("interval_name", interval_name), ("si_coherent", si_coherent),
            ("_scale", scale), ("_offset", offset), ("_scale_times_pi", scale_times_pi),
        ):
            object.__setattr__(self, field_name, value)
        self.__post_init__()

    @cached_property
    def scale(self) -> sp.Expr:
        scale = _sympy_coefficient(self._scale)
        if self._scale_times_pi:
            from sympy import pi

            return scale * pi
        return scale

    @cached_property
    def offset(self) -> sp.Expr:
        return _sympy_coefficient(self._offset)

    @property
    def has_offset(self) -> bool:
        if type(self._offset) in (int, Fraction):
            return self._offset != 0
        return self._offset.is_zero is not True

    @property
    def is_coherent(self) -> bool:
        return self.si_coherent and not self._scale_times_pi and self._scale == 1 and not self.has_offset

    def __post_init__(self) -> None:
        if (
            not isinstance(self.identifier, str) or len(self.identifier) > MAX_UNIT_NAME_LENGTH + 3
            or not _IDENTIFIER.fullmatch(self.identifier)
        ):
            fail_limit("invalid_unit_name", "Некорректный идентификатор единицы")
        for field in ("name", "symbol"):
            name = normalize_unit_name(getattr(self, field))
            if name is None:
                fail_limit("invalid_unit_name", "Недопустимое имя или символ единицы")
            object.__setattr__(self, field, name)
        if not isinstance(self.aliases, tuple):
            fail_limit("invalid_unit_name", "Алиасы единицы задаются кортежем")
        if len(self.aliases) > MAX_UNIT_ALIASES:
            fail_limit("unit_registry_limit_exceeded", "Слишком много алиасов единицы")
        aliases = tuple(normalize_unit_name(alias) for alias in self.aliases)
        if None in aliases:
            fail_limit("invalid_unit_name", "Недопустимый алиас единицы")
        if len(set(aliases)) != len(aliases) or set(aliases).intersection((self.name, self.symbol)):
            fail_limit("unit_alias_conflict", "Алиас повторяет другое имя той же единицы")
        object.__setattr__(self, "aliases", aliases)
        if not isinstance(self.dimension, Dimension):
            fail_limit("invalid_dimension", "Определению единицы требуется размерность")
        if not isinstance(self.kind, UnitKind):
            fail_limit("unsupported_unit_kind", "Неизвестный семантический вид единицы")
        check_kind_dimension(self.dimension, self.kind)
        if type(self.allow_prefixes) is not bool or type(self.si_coherent) is not bool or (self.source is not None and not isinstance(self.source, str)):
            fail_limit("invalid_unit_definition", "Некорректные параметры определения единицы")
        if len(self.identifier.split(":", 1)[0]) > MAX_UNIT_NAME_LENGTH or (
            self.allow_prefixes and max(len(self.name), len(self.symbol)) > MAX_UNIT_NAME_LENGTH - 2
        ):
            fail_limit("invalid_unit_name", "Имя единицы слишком длинное")
        object.__setattr__(self, "_scale", _checked_coefficient(self._scale, positive=True))
        object.__setattr__(self, "_offset", _checked_coefficient(self._offset, positive=False))
        if type(self._scale_times_pi) is not bool or (self._scale_times_pi and self.kind is not UnitKind.ANGLE):
            fail_limit("invalid_unit_definition", "Множитель π допустим только для угловой единицы")
        if self.kind is not UnitKind.ABSOLUTE_TEMPERATURE and self.has_offset:
            fail_limit("invalid_unit_scale", "Ненулевое смещение допустимо только для абсолютной температуры")
        if self.has_offset and self.allow_prefixes:
            fail_limit("invalid_unit_definition", "Приставки недопустимы для аффинной шкалы")
        if self.interval_name is not None and (
            self.kind is not UnitKind.ABSOLUTE_TEMPERATURE or normalize_unit_name(self.interval_name) is None
        ):
            fail_limit("invalid_unit_definition", "Некорректная единица температурного интервала")


def scale_operation(
    operator: str, left: sp.Expr, right: sp.Expr, budget: EvaluationBudget, span: Span | None,
) -> sp.Expr:
    import sympy as sp

    maximum = min(MAX_SCALE_BITS, budget.limits.max_integer_bits)
    left_bits = _scale_bits(left, maximum, span)
    right_bits = _scale_bits(right, maximum, span)
    if operator == "^":
        estimated = 1 if left is sp.S.One else left_bits * max(1, abs(int(right.p)))
    # The engine can preflight rational products after cross-cancellation.
    elif isinstance(left, sp.Rational) and isinstance(right, sp.Rational):
        estimated = max(left_bits, right_bits)
    else:
        estimated = left_bits + right_bits
    if estimated > maximum:
        fail_limit("numeric_limit_exceeded", "Промежуточный масштаб единицы слишком велик", span)
    budget.consume(span)
    limits = budget.limits
    if maximum < limits.max_integer_bits:
        limits = replace(limits, max_integer_bits=maximum)
    check_arithmetic(operator, left, right, limits, span)
    result = ARITHMETIC[operator](left, right)
    check_scale_limit(result, limits, span)
    return result


def check_scale_limit(scale: sp.Expr, limits: EvaluationLimits, span: Span | None = None) -> None:
    _scale_bits(scale, min(MAX_SCALE_BITS, limits.max_integer_bits), span)
    check_number(scale, limits, span)

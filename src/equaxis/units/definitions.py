"""Checked unit definitions and exact, bounded scale arithmetic."""

from dataclasses import dataclass, field, replace
from enum import StrEnum
import re
import unicodedata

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


def exact_coefficient(value: int | sp.Expr, *, positive: bool) -> sp.Expr:
    if type(value) is int:
        if value.bit_length() > MAX_SCALE_BITS:
            fail_limit("numeric_limit_exceeded", "Коэффициент единицы превышает допустимый размер")
        value = sp.Integer(value)
    _scale_bits(value, MAX_SCALE_BITS, None)
    if value.is_real is not True or value.is_finite is not True or (positive and value.is_positive is not True):
        fail_limit("invalid_unit_scale", "Требуется конечный вещественный коэффициент и положительный масштаб")
    return value


@dataclass(frozen=True, slots=True)
class UnitDefinition:
    identifier: str
    name: str
    symbol: str
    dimension: Dimension
    scale: sp.Expr = sp.S.One
    offset: sp.Expr = sp.S.Zero
    kind: UnitKind = UnitKind.LINEAR
    allow_prefixes: bool = False
    aliases: tuple[str, ...] = ()
    source: str | None = None
    interval_name: str | None = None
    si_coherent: bool = field(default=False, compare=False)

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
        object.__setattr__(self, "scale", exact_coefficient(self.scale, positive=True))
        object.__setattr__(self, "offset", exact_coefficient(self.offset, positive=False))
        if self.kind is not UnitKind.ABSOLUTE_TEMPERATURE and self.offset.is_zero is not True:
            fail_limit("invalid_unit_scale", "Ненулевое смещение допустимо только для абсолютной температуры")
        if self.offset.is_zero is not True and self.allow_prefixes:
            fail_limit("invalid_unit_definition", "Приставки недопустимы для аффинной шкалы")
        if self.interval_name is not None and (
            self.kind is not UnitKind.ABSOLUTE_TEMPERATURE or normalize_unit_name(self.interval_name) is None
        ):
            fail_limit("invalid_unit_definition", "Некорректная единица температурного интервала")


def scale_operation(
    operator: str, left: sp.Expr, right: sp.Expr, budget: EvaluationBudget, span: Span | None,
) -> sp.Expr:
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

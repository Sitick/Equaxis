"""Exact exponents in SI base order: length, mass, time, current, temperature, amount, intensity."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from equaxis.engine.ast import Span
from equaxis.engine.limits import fail_limit


MAX_DIMENSION_NUMERATOR = 4096
MAX_DIMENSION_DENOMINATOR = 64


def checked_exponent(value: int | Fraction, span: Span | None = None) -> Fraction:
    if type(value) not in (int, Fraction):
        fail_limit("invalid_dimension", "Степень должна быть точным рациональным числом", span)
    if abs(value.numerator) > MAX_DIMENSION_NUMERATOR or value.denominator > MAX_DIMENSION_DENOMINATOR:
        fail_limit("dimension_limit_exceeded", "Превышен предел рациональной степени размерности", span)
    return Fraction(value)


@dataclass(frozen=True, slots=True, init=False)
class Dimension:
    exponents: tuple[Fraction, ...]

    def __init__(self, exponents: tuple[int | Fraction, ...]):
        if not isinstance(exponents, tuple) or len(exponents) != 7:
            fail_limit("invalid_dimension", "Размерность должна содержать кортеж из семи степеней")
        object.__setattr__(self, "exponents", tuple(checked_exponent(value) for value in exponents))

    @property
    def is_dimensionless(self) -> bool:
        return not any(self.exponents)

    def __mul__(self, other: Dimension) -> Dimension:
        if not isinstance(other, Dimension):
            return NotImplemented
        return Dimension(tuple(a + b for a, b in zip(self.exponents, other.exponents, strict=True)))

    def __truediv__(self, other: Dimension) -> Dimension:
        if not isinstance(other, Dimension):
            return NotImplemented
        return Dimension(tuple(a - b for a, b in zip(self.exponents, other.exponents, strict=True)))

    def __pow__(self, exponent: int | Fraction) -> Dimension:
        power = checked_exponent(exponent)
        return Dimension(tuple(component * power for component in self.exponents))

    def inverse(self) -> Dimension:
        return self ** -1


DIMENSIONLESS = Dimension((0,) * 7)
LENGTH, MASS, TIME, CURRENT, TEMPERATURE, AMOUNT, LUMINOUS_INTENSITY = (
    Dimension(tuple(int(index == axis) for index in range(7))) for axis in range(7)
)

"""Built-in mathematical and physical constants, independent of the UI."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from enum import StrEnum
from fractions import Fraction
from functools import cached_property
from types import MappingProxyType
from typing import TYPE_CHECKING

from .dimensions import DIMENSIONLESS, Dimension

if TYPE_CHECKING:
    import sympy as sp

    from equaxis.engine.ast import Span
    from equaxis.engine.limits import EvaluationBudget
    from equaxis.engine.scalar_value import ScalarValue
    from equaxis.engine.settings import CalculationSettings

    from .parser import ParsedUnit
    from .values import QuantityValue


class ConstantCategory(StrEnum):
    MATHEMATICAL = "Математические"
    FUNDAMENTAL = "Фундаментальные физические"
    ELECTROMAGNETISM = "Электричество и магнетизм"
    THERMODYNAMICS = "Термодинамика"
    MASSES = "Массы частиц"


@dataclass(frozen=True)
class BuiltinConstant:
    identifier: str
    name: str
    _value: Fraction | str | Callable[[], sp.Expr]
    unit_source: str | None
    exact: bool
    uncertainty_text: str | None
    significant_digits: int | None
    source: str
    edition: str
    category: ConstantCategory
    symbol: str
    subscript: str = ""
    aliases: tuple[str, ...] = ()
    _reference_text: str | None = None

    @cached_property
    def number(self) -> sp.Expr:
        from sympy import Float, Rational

        if isinstance(self._value, Fraction):
            return Rational(self._value.numerator, self._value.denominator)
        if isinstance(self._value, str):
            return Float(self._value, self.significant_digits)
        return self._value()

    @cached_property
    def unit(self) -> ParsedUnit | None:
        if self.unit_source is None:
            return None
        from .parser import parse_unit

        return parse_unit(self.unit_source)

    @cached_property
    def uncertainty(self) -> sp.Rational | None:
        if self.uncertainty_text is None:
            return None
        from sympy import Rational

        return Rational(self.uncertainty_text)

    @property
    def reference_value(self) -> tuple[str, str]:
        if isinstance(self._value, Fraction):
            numerator, denominator = self._value.numerator, self._value.denominator
            with localcontext() as context:
                context.prec = len(str(abs(numerator))) + len(str(denominator)) * 4
                return "=", str(Decimal(numerator) / Decimal(denominator))
        if isinstance(self._value, str):
            return "=", self._value
        assert self._reference_text is not None
        return ("=" if self.identifier == "i" else "≈"), self._reference_text

    @property
    def label(self) -> str:
        return f"{self.symbol}_{self.subscript}" if self.subscript else self.symbol

    @property
    def dimension(self) -> Dimension:
        return DIMENSIONLESS if self.unit is None else self.unit.dimension

    def to_value(self, settings: CalculationSettings, budget: EvaluationBudget,
                 span: Span | None = None) -> ScalarValue | QuantityValue:
        from equaxis.engine.scalar_value import ScalarValue

        from .values import QuantityValue

        if self.unit is None:
            return ScalarValue(self.number, settings=settings, limits=budget.limits)
        value = QuantityValue.from_unit(self.number, self.unit, settings=settings, budget=budget, span=span)
        return replace(value, significant_digits=self.significant_digits)


PhysicalConstant = BuiltinConstant


_SI = "https://www.bipm.org/en/measurement-units/"
_CODATA = "https://physics.nist.gov/cuu/Constants/"
_c, _h, _e, _k, _avogadro = map(Fraction, (
    "299792458", "6.62607015e-34", "1.602176634e-19", "1.380649e-23", "6.02214076e23",
))


def _exact(category, identifier, symbol, name, number, unit, *, source=_SI, subscript="", reference=None) -> BuiltinConstant:
    edition = "SI 2019" if source == _SI else "CODATA 2022"
    return BuiltinConstant(identifier, name, number, unit, True, None, None, source, edition,
                           category, symbol, subscript, _reference_text=reference)


def _measured(category, identifier, symbol, name, decimal, unit, uncertainty, digits, *, subscript="") -> BuiltinConstant:
    return BuiltinConstant(
        identifier, name, decimal, unit, False, uncertainty, digits, _CODATA, "CODATA 2022", category, symbol, subscript,
    )


def _math(identifier, symbol, name, sympy_name, reference, *, aliases=()):
    def value():
        import sympy

        return getattr(sympy, sympy_name)

    return BuiltinConstant(identifier, name, value, None, True, None, None, "Математическое определение", "",
                           ConstantCategory.MATHEMATICAL, symbol, aliases=aliases, _reference_text=reference)


def _reduced_planck():
    from sympy import Rational, pi

    return Rational(_h.numerator, _h.denominator) / (2*pi)


def _stefan_boltzmann():
    from sympy import Rational, pi

    factor = 2*_k**4/(15*_h**3*_c**2)
    return Rational(factor.numerator, factor.denominator) * pi**5


_F = ConstantCategory.FUNDAMENTAL
_E = ConstantCategory.ELECTROMAGNETISM
_T = ConstantCategory.THERMODYNAMICS
_M = ConstantCategory.MASSES

BUILTIN_CONSTANTS = MappingProxyType({item.identifier: item for item in (
    _math("pi", "π", "Число Пи", "pi", "3.141592654", aliases=("π",)),
    _math("euler", "e", "Число Эйлера", "E", "2.718281828"),
    _math("i", "i", "Мнимая единица", "I", "√(−1)"),
    _exact(_F, "c", "c", "Скорость света в вакууме", _c, "m/s"),
    _exact(_F, "h", "h", "Постоянная Планка", _h, "J*s"),
    _exact(_F, "hbar", "ℏ", "Приведённая постоянная Планка", _reduced_planck, "J*s",
           source=_CODATA, reference="1.054571818e-34"),
    _measured(_F, "G", "G", "Гравитационная постоянная", "6.67430e-11", "m^3/(kg*s^2)", "1.5e-15", 6),
    _exact(_F, "g_0", "g", "Стандартное ускорение свободного падения", Fraction("9.80665"), "m/s^2",
           source=_CODATA, subscript="0"),
    _exact(_E, "e", "e", "Элементарный заряд", _e, "C", subscript="ch"),
    _measured(_E, "epsilon_0", "ε", "Электрическая постоянная", "8.8541878188e-12", "F/m", "1.4e-21", 11,
              subscript="0"),
    _measured(_E, "mu_0", "μ", "Магнитная постоянная", "1.25663706127e-6", "N/A^2", "2.0e-16", 12, subscript="0"),
    _exact(_T, "k_B", "k", "Постоянная Больцмана", _k, "J/K", subscript="B"),
    _exact(_T, "N_A", "N", "Постоянная Авогадро", _avogadro, "1/mol", subscript="A"),
    _exact(_T, "R", "R", "Универсальная газовая постоянная", _k*_avogadro, "J/(mol*K)", source=_CODATA),
    _exact(_T, "sigma", "σ", "Постоянная Стефана — Больцмана", _stefan_boltzmann,
           "W/(m^2*K^4)", source=_CODATA, reference="5.670374419e-8"),
    _measured(_M, "m_e", "m", "Масса электрона", "9.1093837139e-31", "kg", "2.8e-40", 11, subscript="e"),
    _measured(_M, "m_p", "m", "Масса протона", "1.67262192595e-27", "kg", "5.2e-37", 12, subscript="p"),
)})

PHYSICAL_CONSTANTS = MappingProxyType({key: value for key, value in BUILTIN_CONSTANTS.items() if value.unit_source is not None})
_ALIASES = MappingProxyType({alias: item for item in BUILTIN_CONSTANTS.values() for alias in item.aliases})


def builtin_constant(identifier: str) -> BuiltinConstant | None:
    return BUILTIN_CONSTANTS.get(identifier) or _ALIASES.get(identifier)

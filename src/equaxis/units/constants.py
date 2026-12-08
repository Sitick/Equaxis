"""Built-in mathematical and physical constants, independent of the UI."""

from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType

import sympy as sp

from equaxis.engine.ast import Span
from equaxis.engine.limits import EvaluationBudget
from equaxis.engine.scalar_value import ScalarValue
from equaxis.engine.settings import CalculationSettings

from .dimensions import DIMENSIONLESS, Dimension
from .parser import ParsedUnit, parse_unit
from .values import QuantityValue


class ConstantCategory(StrEnum):
    MATHEMATICAL = "Математические"
    FUNDAMENTAL = "Фундаментальные физические"
    ELECTROMAGNETISM = "Электричество и магнетизм"
    THERMODYNAMICS = "Термодинамика"
    MASSES = "Массы частиц"


@dataclass(frozen=True, slots=True)
class BuiltinConstant:
    identifier: str
    name: str
    number: sp.Expr
    unit: ParsedUnit | None
    exact: bool
    uncertainty: sp.Rational | None
    significant_digits: int | None
    source: str
    edition: str
    category: ConstantCategory
    symbol: str
    subscript: str = ""
    aliases: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.symbol}_{self.subscript}" if self.subscript else self.symbol

    @property
    def dimension(self) -> Dimension:
        return DIMENSIONLESS if self.unit is None else self.unit.dimension

    def to_value(self, settings: CalculationSettings, budget: EvaluationBudget,
                 span: Span | None = None) -> ScalarValue | QuantityValue:
        if self.unit is None:
            return ScalarValue(self.number, settings=settings, limits=budget.limits)
        value = QuantityValue.from_unit(self.number, self.unit, settings=settings, budget=budget, span=span)
        return replace(value, significant_digits=self.significant_digits)


PhysicalConstant = BuiltinConstant


_SI = "https://www.bipm.org/en/measurement-units/"
_CODATA = "https://physics.nist.gov/cuu/Constants/"
_c, _h, _e, _k, _avogadro = map(sp.Rational, (
    "299792458", "6.62607015e-34", "1.602176634e-19", "1.380649e-23", "6.02214076e23",
))


def _exact(category, identifier, symbol, name, number, unit, *, source=_SI, subscript="") -> BuiltinConstant:
    edition = "SI 2019" if source == _SI else "CODATA 2022"
    return BuiltinConstant(identifier, name, number, parse_unit(unit), True, None, None, source, edition,
                           category, symbol, subscript)


def _measured(category, identifier, symbol, name, decimal, unit, uncertainty, digits, *, subscript="") -> BuiltinConstant:
    return BuiltinConstant(
        identifier, name, sp.Float(decimal, digits), parse_unit(unit), False,
        sp.Rational(uncertainty), digits, _CODATA, "CODATA 2022", category, symbol, subscript,
    )


def _math(identifier, symbol, name, number, *, aliases=()):
    return BuiltinConstant(identifier, name, number, None, True, None, None, "Математическое определение", "",
                           ConstantCategory.MATHEMATICAL, symbol, aliases=aliases)


_F = ConstantCategory.FUNDAMENTAL
_E = ConstantCategory.ELECTROMAGNETISM
_T = ConstantCategory.THERMODYNAMICS
_M = ConstantCategory.MASSES

BUILTIN_CONSTANTS = MappingProxyType({item.identifier: item for item in (
    _math("pi", "π", "Число Пи", sp.pi, aliases=("π",)),
    _math("euler", "e", "Число Эйлера", sp.E),
    _math("i", "i", "Мнимая единица", sp.I),
    _exact(_F, "c", "c", "Скорость света в вакууме", _c, "m/s"),
    _exact(_F, "h", "h", "Постоянная Планка", _h, "J*s"),
    _exact(_F, "hbar", "ℏ", "Приведённая постоянная Планка", _h/(2*sp.pi), "J*s", source=_CODATA),
    _measured(_F, "G", "G", "Гравитационная постоянная", "6.67430e-11", "m^3/(kg*s^2)", "1.5e-15", 6),
    _exact(_F, "g_0", "g", "Стандартное ускорение свободного падения", sp.Rational("9.80665"), "m/s^2",
           source=_CODATA, subscript="0"),
    _exact(_E, "e", "e", "Элементарный заряд", _e, "C", subscript="ch"),
    _measured(_E, "epsilon_0", "ε", "Электрическая постоянная", "8.8541878188e-12", "F/m", "1.4e-21", 11,
              subscript="0"),
    _measured(_E, "mu_0", "μ", "Магнитная постоянная", "1.25663706127e-6", "N/A^2", "2.0e-16", 12, subscript="0"),
    _exact(_T, "k_B", "k", "Постоянная Больцмана", _k, "J/K", subscript="B"),
    _exact(_T, "N_A", "N", "Постоянная Авогадро", _avogadro, "1/mol", subscript="A"),
    _exact(_T, "R", "R", "Универсальная газовая постоянная", _k*_avogadro, "J/(mol*K)", source=_CODATA),
    _exact(_T, "sigma", "σ", "Постоянная Стефана — Больцмана", 2*sp.pi**5*_k**4/(15*_h**3*_c**2),
           "W/(m^2*K^4)", source=_CODATA),
    _measured(_M, "m_e", "m", "Масса электрона", "9.1093837139e-31", "kg", "2.8e-40", 11, subscript="e"),
    _measured(_M, "m_p", "m", "Масса протона", "1.67262192595e-27", "kg", "5.2e-37", 12, subscript="p"),
)})

PHYSICAL_CONSTANTS = MappingProxyType({key: value for key, value in BUILTIN_CONSTANTS.items() if value.unit is not None})
_ALIASES = MappingProxyType({alias: item for item in BUILTIN_CONSTANTS.values() for alias in item.aliases})


def builtin_constant(identifier: str) -> BuiltinConstant | None:
    return BUILTIN_CONSTANTS.get(identifier) or _ALIASES.get(identifier)

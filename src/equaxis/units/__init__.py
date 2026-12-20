"""Units foundation for Equaxis, independent of the editor and evaluator dispatch."""

from .definitions import UnitDefinition, UnitKind
from .dimensions import AMOUNT, CURRENT, DIMENSIONLESS, LENGTH, LUMINOUS_INTENSITY, MASS, TEMPERATURE, TIME, Dimension
from .parser import ParsedUnit, parse_unit
from .registry import SI_REGISTRY, UnitRegistry
from .constants import BUILTIN_CONSTANTS, PHYSICAL_CONSTANTS, BuiltinConstant, ConstantCategory, PhysicalConstant, builtin_constant


def __getattr__(name: str):
    if name == "QuantityValue":
        from .values import QuantityValue

        globals()[name] = QuantityValue
        return QuantityValue
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "AMOUNT", "CURRENT", "DIMENSIONLESS", "LENGTH", "LUMINOUS_INTENSITY", "MASS", "TEMPERATURE", "TIME", "Dimension",
    "ParsedUnit", "QuantityValue", "SI_REGISTRY", "UnitDefinition", "UnitKind", "UnitRegistry", "parse_unit",
    "BUILTIN_CONSTANTS", "BuiltinConstant", "ConstantCategory", "builtin_constant", "PHYSICAL_CONSTANTS", "PhysicalConstant",
]

"""Missing mathematical values, distinct from all numerical values."""

from dataclasses import dataclass

from equaxis.units.definitions import UnitKind
from equaxis.units.dimensions import Dimension
from equaxis.units.values import Unit


@dataclass(frozen=True, slots=True)
class UndefinedValue:
    dimension: Dimension | None = None
    preferred_unit: Unit | None = None
    kind: UnitKind = UnitKind.LINEAR


UNDEFINED = UndefinedValue()

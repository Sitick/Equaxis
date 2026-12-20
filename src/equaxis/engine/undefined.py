"""Missing mathematical values, distinct from all numerical values."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from equaxis.units.definitions import UnitKind
from equaxis.units.dimensions import Dimension
if TYPE_CHECKING:
    from equaxis.units.values import Unit


@dataclass(frozen=True, slots=True)
class UndefinedValue:
    dimension: Dimension | None = None
    preferred_unit: Unit | None = None
    kind: UnitKind = UnitKind.LINEAR


UNDEFINED = UndefinedValue()

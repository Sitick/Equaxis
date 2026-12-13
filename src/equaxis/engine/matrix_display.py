"""Display settings and unit selection for numeric and symbolic matrix presentations."""

from dataclasses import dataclass
from enum import StrEnum

from equaxis.units.definitions import MAX_UNIT_SOURCE_LENGTH, UnitDefinition, UnitKind
from equaxis.units.display import base_unit_source, unit_factor_key
from equaxis.units.parser import parse_unit, parse_unit_syntax
from equaxis.units.values import Unit
from .diagnostics import EngineError
from .limits import fail_limit


CellUnits = tuple[tuple[int, int, str], ...]
CellPositions = tuple[tuple[int, int], ...]
MAX_CELL_COORDINATE = 100_000


class VectorOrientation(StrEnum):
    BY_SHAPE = "by_shape"
    VERTICAL = "vertical"
    HORIZONTAL = "horizontal"


def validate_cell_units(entries) -> CellUnits:
    if not isinstance(entries, (tuple, list)) or len(entries) > MAX_CELL_COORDINATE:
        raise ValueError("Invalid matrix cell unit settings")
    units = {}
    for item in entries:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            raise ValueError("Expected a row, column and matrix cell unit")
        row, col, source = item
        if (any(type(index) is not int or not 0 <= index < MAX_CELL_COORDINATE for index in (row, col))
                or not isinstance(source, str) or not 0 < len(source) <= MAX_UNIT_SOURCE_LENGTH
                or not source.strip() or (row, col) in units):
            raise ValueError("Invalid or duplicate matrix cell unit")
        units[row, col] = source
    return tuple((row, col, units[row, col]) for row, col in sorted(units))


def matrix_display_unit(source, dimension, registry, budget, *, kind=UnitKind.LINEAR):
    unit = parse_unit(source, registry=registry, budget=budget)
    if unit.dimension != dimension:
        fail_limit("incompatible_dimensions", "Единица результата имеет другую размерность")
    if unit.kind is not kind:
        fail_limit("incompatible_quantity_kinds", "Единица не соответствует виду величины")
    return unit


def compatible_cell_units(shape, signature_at, entries: CellUnits, registry, budget):
    rows, cols = shape
    parsed = {}
    compatible = {}
    discarded = []
    for row, col, source in entries:
        index = row * cols + col
        dimension, kind = signature_at(index) if row < rows and col < cols else (None, None)
        if dimension is not None and (not dimension.is_dimensionless or kind is UnitKind.ANGLE):
            key = source, dimension, kind
            if key not in parsed:
                try:
                    parsed[key] = matrix_display_unit(source, dimension, registry, budget, kind=kind)
                except EngineError as error:
                    if error.diagnostic.code == "operation_limit_exceeded":
                        raise
                    parsed[key] = None
            if (unit := parsed[key]) is not None:
                compatible[index] = unit
                continue
        discarded.append((row, col))
    return compatible, tuple(discarded)


def unit_source(unit: Unit | None, dimension, kind=UnitKind.LINEAR) -> str:
    if unit is None:
        return base_unit_source(dimension, kind)
    return unit.symbol if isinstance(unit, UnitDefinition) else " ".join(unit.source.split())


@dataclass(frozen=True)
class MatrixDisplayUnits:
    default: Unit | None
    overrides: dict[int, Unit]
    common_source: str

    @classmethod
    def select(cls, dimension, size, default, overrides, *, kind=UnitKind.LINEAR):
        source = unit_source(default, dimension, kind) if dimension is not None else ""
        if source and overrides:
            sources = {unit_source(unit, dimension, kind) for unit in overrides.values()}
            if len(overrides) < size:
                sources.add(source)
            else:
                source = unit_source(overrides[0], dimension, kind)
            if len({unit_factor_key(parse_unit_syntax(spelling), spelling) for spelling in sources}) != 1:
                source = ""
        return cls(default, overrides, source)

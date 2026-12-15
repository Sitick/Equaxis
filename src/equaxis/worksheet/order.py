"""Deterministic anchor ordering; independent of Qt, grid and formula geometry."""

from decimal import Decimal, ROUND_FLOOR, localcontext

from .regions import MathRegion
from .plot import PlotRegion
from .model import Region, takes_part_in_calculation
from .settings import finite_number

DEFAULT_ROW_HEIGHT_MM = 5.0


def validate_row_height(height: float) -> None:
    finite_number(height, "row_height_mm")
    if not 0.001 <= height <= 2_000_000:
        raise ValueError("Logical row height must be between 0.001 and 2000000 mm")


def spatial_order(regions, row_height_mm: float = DEFAULT_ROW_HEIGHT_MM):
    validate_row_height(row_height_mm)
    with localcontext() as context:
        context.prec = 50
        height = Decimal(str(row_height_mm))
        half_height = height / 2

        def key(region: Region):
            point = region.position
            row = ((Decimal(str(point.y_mm)) + half_height) / height).to_integral_value(rounding=ROUND_FLOOR)
            return int(row), point.x_mm, point.y_mm, region.id

        return tuple(sorted(regions, key=key))


def calculation_order(regions, row_height_mm: float = DEFAULT_ROW_HEIGHT_MM) -> tuple[MathRegion | PlotRegion, ...]:
    return spatial_order(tuple(r for r in regions if takes_part_in_calculation(r)), row_height_mm)


def ordered_regions(document, selected_ids=None) -> tuple[Region, ...]:
    """Shared document order, optionally filtered for interchange or future export."""
    ordered = spatial_order(document.regions, document.row_height_mm)
    if selected_ids is None:
        return ordered
    selected = frozenset(selected_ids)
    return tuple(region for region in ordered if region.id in selected)

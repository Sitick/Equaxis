"""Deterministic anchor ordering; independent of Qt, grid and formula geometry."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, ROUND_FLOOR, localcontext
from typing import TYPE_CHECKING, TypeGuard

from .regions import MathRegion
from .plot import PlotRegion
from .settings import DEFAULT_ROW_HEIGHT_MM, validate_row_height

if TYPE_CHECKING:
    from .model import Region


def takes_part_in_calculation(region: Region) -> TypeGuard[MathRegion | PlotRegion]:
    return isinstance(region, PlotRegion) or isinstance(region, MathRegion) and region.enabled


def calculation_regions(regions: Iterable[Region]) -> tuple[MathRegion | PlotRegion, ...]:
    return tuple(region for region in regions if takes_part_in_calculation(region))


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
    return spatial_order(calculation_regions(regions), row_height_mm)


def ordered_regions(document, selected_ids=None) -> tuple[Region, ...]:
    """Shared document order, optionally filtered for interchange or future export."""
    ordered = spatial_order(document.regions, document.row_height_mm)
    if selected_ids is None:
        return ordered
    selected = frozenset(selected_ids)
    return tuple(region for region in ordered if region.id in selected)

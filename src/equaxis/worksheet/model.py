"""Immutable document snapshots with stable, unique region identifiers."""

from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import cast
from equaxis.engine.matrix_display import VectorOrientation
from equaxis.engine.settings import CalculationSettings, DisplaySettings

from . import order
from .regions import MathRegion, RegionDisplay
from .plot import PlotRegion
from .image import ImageRegion, MAX_DOCUMENT_IMAGE_PIXELS
from .settings import DEFAULT_ROW_HEIGHT_MM, GridSettings, validate_row_height
from .text import TextRegion, TextStyle
from .pages import PageSettings

Region = MathRegion | TextRegion | PlotRegion | ImageRegion


@dataclass(frozen=True)
class Worksheet:
    regions: tuple[Region, ...] = ()
    grid: GridSettings = field(default_factory=GridSettings)
    title: str = "Без названия"
    calculation: CalculationSettings = field(default_factory=CalculationSettings)
    row_height_mm: float = DEFAULT_ROW_HEIGHT_MM
    display: DisplaySettings = field(default_factory=DisplaySettings)
    text_defaults: TextStyle = field(default_factory=TextStyle)
    pages: PageSettings = field(default_factory=PageSettings)

    def __post_init__(self) -> None:
        if not isinstance(self.regions, tuple):
            raise ValueError("Regions must be an immutable tuple of worksheet regions")
        indices = {}
        image_pixels = 0
        for index, region in enumerate(self.regions):
            if not isinstance(region, Region):
                raise ValueError("Regions must be an immutable tuple of worksheet regions")
            indices[region.id] = index
            if isinstance(region, ImageRegion):
                image_pixels += region.image.width * region.image.height
        if len(indices) != len(self.regions):
            raise ValueError("Duplicate region ID")
        if image_pixels > MAX_DOCUMENT_IMAGE_PIXELS:
            raise ValueError("Суммарное разрешение изображений в листе превышает 48 Мп")
        object.__setattr__(self, "_region_indices", indices)
        if not isinstance(self.grid, GridSettings) or not isinstance(self.title, str):
            raise ValueError("Invalid worksheet settings")
        validate_row_height(self.row_height_mm)
        if not isinstance(self.calculation, CalculationSettings):
            raise ValueError("Invalid worksheet calculation settings")
        if not isinstance(self.display,DisplaySettings):
            raise ValueError('Invalid worksheet display settings')
        if not isinstance(self.text_defaults,TextStyle):
            raise ValueError('Invalid text defaults')
        if not isinstance(self.pages, PageSettings):
            raise ValueError("Invalid page settings")

    @cached_property
    def math_regions(self) -> tuple[MathRegion,...]:
        return tuple(r for r in self.regions if isinstance(r,MathRegion))

    def math_snapshot(self) -> "Worksheet":
        regions = self.math_regions
        return self if len(regions) == len(self.regions) else replace(self, regions=regions)

    @cached_property
    def calculation_regions(self) -> tuple[MathRegion | PlotRegion, ...]:
        regions = order.calculation_regions(self.regions)
        if len(regions) == len(self.regions):
            return cast(tuple[MathRegion | PlotRegion, ...], self.regions)
        return regions

    def calculation_snapshot(self) -> "Worksheet":
        regions = self.calculation_regions
        if len(regions) == len(self.regions):
            return self
        snapshot = replace(self, regions=regions)
        # The projection keeps the same calculation regions, anchors and row height.
        snapshot.__dict__["calculation_regions"] = regions
        if "ordered_calculation_regions" in self.__dict__:
            snapshot.__dict__["ordered_calculation_regions"] = self.ordered_calculation_regions
        return snapshot

    @cached_property
    def ordered_calculation_regions(self) -> tuple[MathRegion | PlotRegion, ...]:
        return order.spatial_order(self.calculation_regions, self.row_height_mm)

    def _reuse_calculation_order(self, previous: "Worksheet", updates) -> None:
        """Use the previous order after checking region membership and anchors."""
        if "ordered_calculation_regions" not in self.__dict__:
            ordered = previous.ordered_calculation_regions
            if updates:
                replaced = {after.id: after for _, after in updates}
                ordered = tuple(replaced.get(region.id, region) for region in ordered)
            self.__dict__["ordered_calculation_regions"] = ordered

    def effective_display(self, region: MathRegion) -> RegionDisplay:
        """Resolve the settings used by the calculation worker."""
        display = region.display
        if display.inherit and display.result_unit is None and not display.cell_units:
            return self._inherited_display
        if display.inherit or display.vector_orientation != VectorOrientation.BY_SHAPE:
            return replace(display, formatting=self.display if display.inherit else display.formatting,
                           inherit=False, vector_orientation=VectorOrientation.BY_SHAPE)
        return display

    @cached_property
    def _inherited_display(self) -> RegionDisplay:
        return RegionDisplay(formatting=self.display)

    def region(self, identifier: str) -> Region:
        return self.regions[self._region_indices[identifier]]

    def regions_in_storage_order(self, identifiers) -> tuple[Region, ...]:
        return tuple(self.regions[index] for index in sorted(self._region_indices[key] for key in identifiers))

    def replace_region(self, region: Region) -> "Worksheet":
        return self.replace_regions((region,))

    def replace_regions(self, regions: tuple[Region, ...]) -> "Worksheet":
        updated = list(self.regions)
        for region in regions:
            updated[self._region_indices[region.id]] = region
        return replace(self, regions=tuple(updated))

    def add_region(self, region: Region) -> "Worksheet":
        return replace(self, regions=(*self.regions, region))

    def remove_region(self, identifier: str) -> "Worksheet":
        self.region(identifier)
        return replace(self, regions=tuple(r for r in self.regions if r.id != identifier))

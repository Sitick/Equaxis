"""Immutable document snapshots with stable, unique region identifiers."""

from dataclasses import dataclass, field, replace
from functools import cached_property
from equaxis.engine.matrix_display import VectorOrientation
from equaxis.engine.settings import CalculationSettings, DisplaySettings

from .regions import MathRegion, RegionDisplay
from .plot import PlotRegion
from .image import ImageRegion, MAX_DOCUMENT_IMAGE_PIXELS
from .settings import GridSettings
from .text import TextRegion, TextStyle
from .pages import PageSettings

Region = MathRegion | TextRegion | PlotRegion | ImageRegion


def takes_part_in_calculation(region: Region) -> bool:
    return isinstance(region, PlotRegion) or isinstance(region, MathRegion) and region.enabled


@dataclass(frozen=True)
class Worksheet:
    regions: tuple[Region, ...] = ()
    grid: GridSettings = field(default_factory=GridSettings)
    title: str = "Без названия"
    calculation: CalculationSettings = field(default_factory=CalculationSettings)
    row_height_mm: float = 5.0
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
        from .order import validate_row_height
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
        return tuple(r for r in self.regions if takes_part_in_calculation(r))

    def calculation_snapshot(self) -> "Worksheet":
        regions = self.calculation_regions
        return self if len(regions) == len(self.regions) else replace(self, regions=regions)

    @cached_property
    def ordered_calculation_regions(self) -> tuple[MathRegion | PlotRegion, ...]:
        from .order import spatial_order
        return spatial_order(self.calculation_regions, self.row_height_mm)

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

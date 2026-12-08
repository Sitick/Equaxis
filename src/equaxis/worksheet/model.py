"""Immutable document snapshots with stable, unique region identifiers."""

from dataclasses import dataclass, field, replace
from equaxis.engine.settings import CalculationSettings, DisplaySettings

from .regions import MathRegion, RegionDisplay
from .plot import PlotRegion
from .settings import GridSettings
from .text import TextRegion, TextStyle
from .pages import PageSettings

Region = MathRegion | TextRegion | PlotRegion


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
        if not isinstance(self.regions, tuple) or any(not isinstance(r, Region) for r in self.regions):
            raise ValueError("Regions must be an immutable tuple of worksheet regions")
        if len({r.id for r in self.regions}) != len(self.regions):
            raise ValueError("Duplicate region ID")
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

    @property
    def math_regions(self) -> tuple[MathRegion,...]:
        return tuple(r for r in self.regions if isinstance(r,MathRegion))

    def math_snapshot(self) -> "Worksheet":
        regions = self.math_regions
        return self if len(regions) == len(self.regions) else replace(self, regions=regions)

    @property
    def calculation_regions(self) -> tuple[MathRegion | PlotRegion, ...]:
        return tuple(r for r in self.regions if isinstance(r, (MathRegion, PlotRegion)))

    def calculation_snapshot(self) -> "Worksheet":
        regions = self.calculation_regions
        return self if len(regions) == len(self.regions) else replace(self, regions=regions)

    def effective_display(self, region: MathRegion) -> RegionDisplay:
        return replace(region.display,formatting=self.display,inherit=False) if region.display.inherit else region.display

    def region(self, identifier: str) -> Region:
        for region in self.regions:
            if region.id == identifier:
                return region
        raise KeyError(identifier)

    def replace_region(self, region: Region) -> "Worksheet":
        self.region(region.id)
        return replace(self, regions=tuple(region if r.id == region.id else r for r in self.regions))

    def add_region(self, region: Region) -> "Worksheet":
        return replace(self, regions=(*self.regions, region))

    def remove_region(self, identifier: str) -> "Worksheet":
        self.region(identifier)
        return replace(self, regions=tuple(r for r in self.regions if r.id != identifier))

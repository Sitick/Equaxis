"""Physical page geometry in document millimetres, independent of Qt and printing."""

from dataclasses import dataclass, field
from enum import StrEnum
from itertools import product
from math import floor
import re
from types import MappingProxyType

from .regions import Position
from .settings import finite_number

PAPER_SIZES = MappingProxyType({
    "A0": (841, 1189), "A1": (594, 841), "A2": (420, 594),
    "A3": (297, 420), "A4": (210, 297), "A5": (148, 210), "A6": (105, 148),
    "Letter": (215.9, 279.4), "Legal": (215.9, 355.6),
})
MIN_PAPER_MM = 50
MAX_PAPER_MM = 2000
MARGIN_SNAP_PIXELS = 8


@dataclass(frozen=True)
class PageMargins:
    left: float = 15
    top: float = 15
    right: float = 15
    bottom: float = 15

    def __post_init__(self):
        for value in (self.left, self.top, self.right, self.bottom):
            finite_number(value, "Поле")
            if value < 0:
                raise ValueError("Поля должны быть неотрицательными.")


@dataclass(frozen=True)
class PageSettings:
    paper: str = "A4"
    width_mm: float = 210
    height_mm: float = 297
    orientation: str = "portrait"
    margins: PageMargins = field(default_factory=PageMargins)
    origin: Position = field(default_factory=lambda: Position(0, 0))

    def __post_init__(self):
        for value in (self.width_mm, self.height_mm):
            finite_number(value, "Размер страницы")
            if not MIN_PAPER_MM <= value <= MAX_PAPER_MM:
                raise ValueError(f"Размеры страницы должны быть от {MIN_PAPER_MM} до {MAX_PAPER_MM} мм.")
        if not isinstance(self.paper, str) or (self.paper != "custom" and
                PAPER_SIZES.get(self.paper) != (self.width_mm, self.height_mm)):
            raise ValueError("Размеры не соответствуют формату бумаги.")
        if self.orientation not in ("portrait", "landscape"):
            raise ValueError("Неизвестная ориентация страницы.")
        if not isinstance(self.margins, PageMargins) or not isinstance(self.origin, Position):
            raise ValueError("Некорректные поля или начало сетки страниц.")
        width, height = self.size_mm
        if self.margins.left + self.margins.right >= width:
            raise ValueError("Сумма левого и правого полей должна быть меньше ширины страницы.")
        if self.margins.top + self.margins.bottom >= height:
            raise ValueError("Сумма верхнего и нижнего полей должна быть меньше высоты страницы.")

    @property
    def size_mm(self) -> tuple[float, float]:
        if self.orientation == "landscape":
            return self.height_mm, self.width_mm
        return self.width_mm, self.height_mm


@dataclass(frozen=True)
class PageViewSettings:
    boundaries: bool = False
    margins: bool = True
    labels: bool = True
    warnings: bool = True
    snap: bool = False

    @property
    def snap_active(self) -> bool:
        return self.boundaries and self.margins and self.snap


@dataclass(frozen=True, order=True)
class PageIndex:
    row: int
    column: int

    @property
    def label(self) -> str:
        return f"({self.column}, {self.row})"


@dataclass(frozen=True)
class PageRect:
    left: float
    top: float
    right: float
    bottom: float

    def contains(self, other: "PageRect") -> bool:
        return (self.left <= other.left <= other.right <= self.right
                and self.top <= other.top <= other.bottom <= self.bottom)

    def relative_to(self, page: "PageRect") -> "PageRect":
        return PageRect(self.left - page.left, self.top - page.top,
                        self.right - page.left, self.bottom - page.top)


class PageFit(StrEnum):
    INSIDE = "inside"
    OUTSIDE_MARGINS = "outside_margins"
    CROSSES_PAGE = "crosses_page"


def _index(value: float, origin: float, size: float) -> int:
    index = floor((value - origin) / size)
    # Compare with the same boundary calculation used for drawing, even when
    # division of a fractional dimension rounds to either side of an integer.
    if value < origin + index * size:
        return index - 1
    if value >= origin + (index + 1) * size:
        return index + 1
    return index


def page_at(settings: PageSettings, x: float, y: float) -> PageIndex:
    width, height = settings.size_mm
    return PageIndex(_index(y, settings.origin.y_mm, height), _index(x, settings.origin.x_mm, width))


def page_rect(settings: PageSettings, index: PageIndex) -> PageRect:
    width, height = settings.size_mm
    x, y = settings.origin.x_mm, settings.origin.y_mm
    return PageRect(x + index.column * width, y + index.row * height,
                    x + (index.column + 1) * width, y + (index.row + 1) * height)


def work_rect(settings: PageSettings, index: PageIndex) -> PageRect:
    rect = page_rect(settings, index)
    margin = settings.margins
    return PageRect(rect.left + margin.left, rect.top + margin.top,
                    rect.right - margin.right, rect.bottom - margin.bottom)


def page_ranges(settings: PageSettings, rect: PageRect) -> tuple[range, range]:
    """Rows and columns with positive area inside a half-open rectangle."""
    if rect.right <= rect.left or rect.bottom <= rect.top:
        return range(0), range(0)
    start = page_at(settings, rect.left, rect.top)
    end = page_at(settings, rect.right, rect.bottom)
    edge = page_rect(settings, end)
    return (range(start.row, end.row + (rect.bottom != edge.top)),
            range(start.column, end.column + (rect.right != edge.left)))


def occupied_pages(settings: PageSettings, rectangles) -> tuple[PageIndex, ...]:
    """Spatial coverage, including every page touched by a region's interior."""
    return tuple(sorted({PageIndex(row, column) for rect in rectangles
                         for row, column in product(*page_ranges(settings, rect))}))


def parse_page_selection(text: str, page_count: int) -> tuple[int, ...]:
    """Read one-based PDF page numbers and ranges in document order."""
    if not text.strip():
        raise ValueError("Укажите номера или диапазоны страниц.")
    intervals = []
    for part in text.split(","):
        match = re.fullmatch(r"([0-9]+)(?:\s*-\s*([0-9]+))?", part.strip())
        if match is None:
            raise ValueError("Введите номера через запятую, например 1-3,5,7-9.")
        limit_message = f"Номера страниц должны быть от 1 до {page_count}."
        try:
            start = int(match[1])
            end = int(match[2]) if match[2] is not None else start
        except ValueError as error:
            raise ValueError(limit_message) from error
        if not (1 <= start <= page_count and 1 <= end <= page_count):
            raise ValueError(limit_message)
        if end < start:
            raise ValueError("Конец диапазона должен быть не меньше его начала.")
        intervals.append((start, end))

    pages = []
    last = 0
    for start, end in sorted(intervals):
        pages.extend(range(max(last + 1, start), end + 1))
        last = max(end, last)
    return tuple(pages)


def page_fit(settings: PageSettings, rect: PageRect) -> PageFit:
    index = page_at(settings, rect.left, rect.top)
    if not page_rect(settings, index).contains(rect):
        return PageFit.CROSSES_PAGE
    if not work_rect(settings, index).contains(rect):
        return PageFit.OUTSIDE_MARGINS
    return PageFit.INSIDE

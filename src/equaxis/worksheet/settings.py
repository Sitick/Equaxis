"""Document settings, independent of application layout and screen coordinates."""

from dataclasses import dataclass
from math import isfinite
import re

MAX_COORDINATE_MM = 1_000_000.0
DEFAULT_ROW_HEIGHT_MM = 5.0
MIN_GRID_STEP_MM = 0.01
MAX_GRID_STEP_MM = 10_000.0
DEFAULT_DEBOUNCE_MS = 200
MAX_DEBOUNCE_MS = 2000
MAX_REGION_ID_LENGTH = 128


def validate_region_id(identifier: str) -> None:
    if (not isinstance(identifier, str) or not 1 <= len(identifier) <= MAX_REGION_ID_LENGTH
            or not identifier.strip() or any(0xD800 <= ord(char) <= 0xDFFF for char in identifier)):
        raise ValueError("Invalid region identifier")


def validate_debounce_ms(value: int) -> None:
    if type(value) is not int or not 0 <= value <= MAX_DEBOUNCE_MS:
        raise ValueError('Задержка автоматического пересчёта должна быть целым числом от 0 до 2000 мс')


def finite_number(value: float, name: str) -> None:
    try:
        valid = type(value) in (int, float) and isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be a finite number")


def validate_row_height(height: float) -> None:
    finite_number(height, "row_height_mm")
    if not 0.001 <= height <= 2_000_000:
        raise ValueError("Logical row height must be between 0.001 and 2000000 mm")


@dataclass(frozen=True)
class GridSettings:
    step_mm: float = 5.0
    visible: bool = True
    snap: bool = True
    style: str = "lines"
    opacity: float = 0.25
    color: str | None = None

    def __post_init__(self) -> None:
        finite_number(self.step_mm, "step_mm")
        finite_number(self.opacity, "opacity")
        if not MIN_GRID_STEP_MM <= self.step_mm <= MAX_GRID_STEP_MM:
            raise ValueError("Grid step is out of range")
        if type(self.visible) is not bool or type(self.snap) is not bool:
            raise ValueError("Grid flags must be boolean")
        if self.style not in ("dots", "lines") or not 0 <= self.opacity <= 1:
            raise ValueError("Invalid grid appearance")
        if self.color is not None and (not isinstance(self.color, str) or re.fullmatch(r"#[0-9a-fA-F]{6}", self.color) is None):
            raise ValueError("Grid color must be #RRGGBB or None (theme)")

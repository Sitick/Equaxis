"""Qt-free display conversions, snapping and bounded sampling of a visible grid."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
from math import ceil, floor

from .regions import Position
from .settings import GridSettings, MAX_COORDINATE_MM, finite_number

DISPLAY_UNITS_PER_MM = 96 / 25.4
MIN_ZOOM = 0.1
MAX_ZOOM = 8.0
MAX_GRID_ELEMENTS = 4096
MIN_GRID_SPACING = 8.0


def validate_zoom(zoom: float) -> None:
    finite_number(zoom, "zoom")
    if not MIN_ZOOM <= zoom <= MAX_ZOOM:
        raise ValueError("Zoom must be between 10% and 800%")


def mm_to_display(value: float, zoom: float = 1.0) -> float:
    finite_number(value, "coordinate")
    validate_zoom(zoom)
    return value * DISPLAY_UNITS_PER_MM * zoom


def display_to_mm(value: float, zoom: float = 1.0) -> float:
    finite_number(value, "coordinate")
    validate_zoom(zoom)
    return value / (DISPLAY_UNITS_PER_MM * zoom)


def snap_position(position: Position, grid: GridSettings, *, bypass: bool = False) -> Position:
    if not grid.snap or bypass:
        return position
    return Position(snap_coordinate(position.x_mm,grid),snap_coordinate(position.y_mm,grid))


def snap_coordinate(value: float, grid: GridSettings, *, bypass: bool = False, bounded: bool = True) -> float:
    """The same snap rule for anchors and a text area's right edge."""
    finite_number(value,'coordinate')
    if not grid.snap or bypass:
        return value
    # Decimal strings make decimal steps and exact ties predictable on both sides of zero.
    with localcontext() as context:
        context.prec = 50
        step = Decimal(str(grid.step_mm))
        index = int((Decimal(str(value)) / step).to_integral_value(rounding=ROUND_HALF_UP))
        if bounded:
            limit = int(Decimal(str(MAX_COORDINATE_MM)) // step)
            index = max(-limit,min(limit,index))
        return float(index*step)


@dataclass(frozen=True)
class GridPlan:
    x: tuple[float, ...]
    y: tuple[float, ...]
    stride: int


def visible_grid(left: float, top: float, right: float, bottom: float,
                 settings: GridSettings, zoom: float) -> GridPlan:
    """Power-of-two thinning stays aligned to the original lattice and bounds work."""
    validate_zoom(zoom)
    for value in (left, top, right, bottom):
        finite_number(value, "viewport")
    if not settings.visible or right < left or bottom < top:
        return GridPlan((), (), 1)
    stride = 1
    while mm_to_display(settings.step_mm * stride, zoom) < MIN_GRID_SPACING:
        stride *= 2
    while True:
        step = settings.step_mm * stride
        x0, x1 = ceil(left / step), floor(right / step)
        y0, y1 = ceil(top / step), floor(bottom / step)
        nx, ny = max(0, x1 - x0 + 1), max(0, y1 - y0 + 1)
        if settings.style == "dots" and (nx == 0 or ny == 0):
            return GridPlan((), (), stride)
        count = nx + ny if settings.style == "lines" else nx * ny
        if count <= MAX_GRID_ELEMENTS:
            return GridPlan(tuple(i * step for i in range(x0, x1 + 1)),
                            tuple(i * step for i in range(y0, y1 + 1)), stride)
        stride *= 2

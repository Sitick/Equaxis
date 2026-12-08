"""Group translation from original anchors, with one grid anchor and safe bounds."""

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext

from .model import Region
from .regions import Position
from .geometry import snap_coordinate
from .settings import GridSettings, MAX_COORDINATE_MM, finite_number
from .pages import PageSettings


def group_translation(regions: tuple[Region, ...], dx: float, dy: float,
                      grid: GridSettings, *, bypass_snap: bool = False, pages: PageSettings | None = None,
                      margin_tolerance: float = 0) -> dict[str, Position]:
    finite_number(dx, "dx")
    finite_number(dy, "dy")
    if not regions:
        return {}
    points = tuple((r.position.x_mm, r.position.y_mm) for r in regions)
    try:
        translated = translate_points(points, dx, dy, grid, bypass_snap=bypass_snap,
                                      pages=pages, margin_tolerance=margin_tolerance)
    except ValueError:
        # A full-width group may have no admissible lattice anchor at the boundary.
        return {r.id: r.position for r in regions}
    return {r.id: position for r, position in zip(regions, translated)}


def snap_extent(origin, extent, low, high, grid, *, axis, bypass, pages=None, margin_tolerance=0):
    target = origin + max(low, min(high, extent))
    if pages is not None and margin_tolerance > 0 and not bypass:
        guide = _margin_guide(pages, axis, Decimal(str(target)), Decimal(str(origin + low)),
                              Decimal(str(origin + high)), Decimal(str(margin_tolerance)))
        if guide is not None:
            return float(guide - Decimal(str(origin)))
    edge = snap_coordinate(target, grid, bypass=bypass, bounded=False)
    return max(low, min(high, edge - origin))


def translate_points(points: tuple[tuple[float, float], ...], dx: float, dy: float,
                     grid: GridSettings, *, bypass_snap: bool = False, pages: PageSettings | None = None,
                     margin_tolerance: float = 0) -> tuple[Position, ...]:
    finite_number(dx, "dx")
    finite_number(dy, "dy")
    if not points:
        return ()
    for point in points:
        for coordinate in point:
            finite_number(coordinate, "coordinate")
    with localcontext() as context:
        context.prec = 50
        limit = Decimal(str(MAX_COORDINATE_MM))
        step = Decimal(str(grid.step_mm))
        axes = []
        for axis, delta in ((0, dx), (1, dy)):
            values = [Decimal(str(point[axis])) for point in points]
            anchor, maximum = min(values), max(values)
            low, high = -limit, limit - (maximum - anchor)
            if low > high:
                raise ValueError("Группа не помещается в допустимые границы листа")
            target = anchor + Decimal(str(delta))
            guide = (_margin_guide(pages, axis, target, low, high, Decimal(str(margin_tolerance)))
                     if pages is not None and margin_tolerance > 0 and not bypass_snap else None)
            if guide is not None:
                target = guide
            elif grid.snap and not bypass_snap:
                first = (low / step).to_integral_value(rounding=ROUND_CEILING)
                last = (high / step).to_integral_value(rounding=ROUND_FLOOR)
                if first > last:
                    raise ValueError("Для группы нет допустимого узла сетки у границы листа")
                index = (target / step).to_integral_value(rounding=ROUND_HALF_UP)
                target = max(first, min(last, index)) * step
            else:
                target = max(low, min(high, target))
            axes.append(target - anchor)
        return tuple(Position(float(Decimal(str(x)) + axes[0]), float(Decimal(str(y)) + axes[1])) for x, y in points)


def _margin_guide(pages, axis, target, low, high, tolerance):
    margins = pages.margins
    if axis == 0:
        origin, leading, trailing = pages.origin.x_mm, margins.left, margins.right
    else:
        origin, leading, trailing = pages.origin.y_mm, margins.top, margins.bottom
    period = Decimal(str(pages.size_mm[axis]))
    start = Decimal(str(origin))
    candidates = []
    for base in (start + Decimal(str(leading)), start + period - Decimal(str(trailing))):
        first = ((low - base) / period).to_integral_value(rounding=ROUND_CEILING)
        last = ((high - base) / period).to_integral_value(rounding=ROUND_FLOOR)
        if first <= last:
            nearest = ((target - base) / period).to_integral_value(rounding=ROUND_HALF_UP)
            guide = base + max(first, min(last, nearest)) * period
            if abs(guide - target) <= tolerance:
                candidates.append(guide)
    return min(candidates, key=lambda guide: (abs(guide - target), guide), default=None)

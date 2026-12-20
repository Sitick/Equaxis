"""Persistent, Qt-free plots, sources and axis settings."""

from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from math import log10
from struct import Struct
import re
from typing import Literal
from uuid import uuid4

from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.identifiers import RESERVED_NAMES
from equaxis.engine.validation import normalize_name
from equaxis.units.definitions import MAX_UNIT_SOURCE_LENGTH, UnitKind
from equaxis.units.dimensions import DIMENSIONLESS, Dimension
from equaxis.units.parser import parse_unit_syntax
from equaxis.engine import Diagnostic, EngineError, parse
from equaxis.engine.ast import Expression, NumericResult

from .regions import Position
from .settings import finite_number, validate_region_id

MIN_PLOT_WIDTH_MM = 50
MIN_PLOT_HEIGHT_MM = 35
MAX_PLOT_SIZE_MM = 2000
MAX_PLOT_LABEL_LENGTH = 256
MAX_PLOT_POINTS = 100_000  # The existing hard ceiling for one worksheet vector.
MAX_CURVES = 64
LINE_STYLES = ("solid", "dash", "dot", "dash_dot")
MARKERS = ("none", "circle", "square", "triangle", "cross")


@dataclass(frozen=True)
class CurveStyle:
    color: str | None = None
    width: float = 1.5
    line: str = "solid"
    marker: str = "none"
    marker_size: float = 5

    def __post_init__(self):
        if self.color is not None and (not isinstance(self.color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", self.color)):
            raise ValueError("Цвет кривой должен иметь вид #RRGGBB")
        finite_number(self.width, "Толщина линии")
        finite_number(self.marker_size, "Размер маркера")
        if not (0.5 <= self.width <= 5 and 1 <= self.marker_size <= 30
                and self.line in LINE_STYLES and self.marker in MARKERS):
            raise ValueError("Недопустимое оформление кривой")


@dataclass(frozen=True)
class PlotAxisSettings:
    scale: Literal["linear", "log"] = "linear"
    minimum: float | None = None
    maximum: float | None = None

    def __post_init__(self):
        if self.scale not in ("linear", "log"):
            raise ValueError("Недопустимый масштаб оси")
        if self.minimum is None and self.maximum is None:
            return
        finite_number(self.minimum, "Минимум")
        finite_number(self.maximum, "Максимум")
        if not -1e307 <= self.minimum < self.maximum <= 1e307:
            raise ValueError("Минимум оси должен быть меньше максимума; границы должны лежать в пределах ±1e307")
        if self.scale == "log" and self.minimum <= 0:
            raise ValueError("Границы логарифмической оси должны быть положительными")
        lo, hi = self.view_range()
        if hi - lo < 1e-300:
            raise ValueError("Диапазон оси слишком мал для отображения")

    def view_range(self):
        if self.minimum is None:
            return None
        if self.scale == "log":
            return log10(self.minimum), log10(self.maximum)
        return self.minimum, self.maximum


@dataclass(frozen=True)
class PlotAppearance:
    antialias: bool | None = None
    major_grid: bool = True
    minor_grid: bool = True
    major_intensity: int = 72
    minor_intensity: int = 28

    def __post_init__(self):
        if self.antialias is not None and type(self.antialias) is not bool:
            raise ValueError("Недопустимый режим сглаживания")
        if any(type(value) is not bool for value in (self.major_grid, self.minor_grid)):
            raise ValueError("Недопустимый режим сетки графика")
        if any(type(value) is not int or not 0 <= value <= 255 for value in (self.major_intensity, self.minor_intensity)):
            raise ValueError("Интенсивность сетки должна быть от 0 до 255")


def _validate_coordinate_unit(source: str) -> None:
    if not isinstance(source, str) or len(source) > MAX_UNIT_SOURCE_LENGTH:
        raise ValueError("Недопустимая базовая единица координаты")
    if source:
        parse_unit_syntax(source)


@dataclass(frozen=True)
class PlotViewRange:
    minimum: float
    maximum: float
    unit: str = ""

    def __post_init__(self):
        finite_number(self.minimum, "Минимум")
        finite_number(self.maximum, "Максимум")
        if not -1e307 <= self.minimum < self.maximum <= 1e307:
            raise ValueError("Недопустимые границы текущего вида графика")
        _validate_coordinate_unit(self.unit)


@dataclass(frozen=True)
class PlotPin:
    curve_id: str
    x: float
    unit: str = ""

    def __post_init__(self):
        validate_region_id(self.curve_id)
        finite_number(self.x, "X зафиксированной точки")
        _validate_coordinate_unit(self.unit)


@dataclass(frozen=True)
class PlotViewState:
    x: PlotViewRange | Literal["auto"] | None = None
    y: PlotViewRange | Literal["auto"] | None = None
    pin: PlotPin | None = None

    def __post_init__(self):
        if any(value is not None and value != "auto" and not isinstance(value, PlotViewRange)
               for value in (self.x, self.y)) or (self.pin is not None and not isinstance(self.pin, PlotPin)):
            raise ValueError("Недопустимое состояние графика")

    @classmethod
    def from_fields(cls, fields: dict):
        if not isinstance(fields, dict) or fields.keys() - {"x", "y", "pin"}:
            raise ValueError("Недопустимые поля состояния графика")
        data = dict(fields)
        for key in ("x", "y"):
            if isinstance(data.get(key), dict):
                data[key] = PlotViewRange(**data[key])
        if isinstance(data.get("pin"), dict):
            data["pin"] = PlotPin(**data["pin"])
        return cls(**data)


def _check_sources(*sources: str) -> None:
    if any(not isinstance(source, str) or len(source) > DEFAULT_LIMITS.max_expression_length for source in sources):
        raise ValueError("Недопустимый исходник графика")


def plot_variable(source: str) -> str:
    if not isinstance(source, str):
        raise ValueError("Недопустимый исходник графика")
    source = source.strip()
    _check_sources(source)
    name = normalize_name(source)
    if name is None or name in RESERVED_NAMES:
        raise ValueError("Укажите допустимое, незарезервированное имя переменной")
    return name


@dataclass(frozen=True)
class VariableSeries:
    x_variable: str
    y_variable: str

    def __post_init__(self):
        for field in ("x_variable", "y_variable"):
            object.__setattr__(self, field, plot_variable(getattr(self, field)))


@dataclass(frozen=True)
class PlotCurve(VariableSeries):
    id: str = field(default_factory=lambda: str(uuid4()))
    label: str = ""
    style: CurveStyle = field(default_factory=CurveStyle)

    def __post_init__(self):
        super().__post_init__()
        validate_region_id(self.id)
        if not isinstance(self.label, str) or len(self.label) > MAX_PLOT_LABEL_LENGTH:
            raise ValueError("Недопустимое название кривой")
        if not isinstance(self.style, CurveStyle):
            raise ValueError("Недопустимое оформление кривой")


@dataclass(frozen=True)
class CurveSeries:
    curves: tuple[PlotCurve, ...]
    x_unit: str | None = None
    y_unit: str | None = None
    legend: bool = True

    def __post_init__(self):
        if (type(self.curves) is not tuple or not 1 <= len(self.curves) <= MAX_CURVES
                or not all(isinstance(curve, PlotCurve) for curve in self.curves)
                or len({curve.id for curve in self.curves}) != len(self.curves)):
            raise ValueError(f"График требует от 1 до {MAX_CURVES} кривых с уникальными идентификаторами")
        if type(self.legend) is not bool:
            raise ValueError("Недопустимая настройка легенды")
        for unit in (self.x_unit, self.y_unit):
            if unit is not None:
                if not isinstance(unit, str) or not 1 <= len(unit) <= MAX_UNIT_SOURCE_LENGTH:
                    raise ValueError("Недопустимая единица оси")
                try:
                    parse_unit_syntax(unit)
                except EngineError as error:
                    raise ValueError(error.diagnostic.message) from error

    @property
    def calculation_key(self):
        return tuple((curve.id, curve.x_variable, curve.y_variable) for curve in self.curves), self.x_unit, self.y_unit

    @property
    def source_names(self):
        return frozenset(name for curve in self.curves for name in (curve.x_variable, curve.y_variable))


def sources_from_text(x_source: str, y_source: str) -> tuple[tuple[str, str], ...]:
    """Parse and pair the two quick-entry fields."""
    if not isinstance(x_source, str) or not isinstance(y_source, str):
        raise ValueError("Недопустимый исходник графика")
    sources = tuple(source.split(";", MAX_CURVES) for source in (x_source, y_source))
    count = max(map(len, sources))
    if count > MAX_CURVES:
        raise ValueError(f"Допустимо не более {MAX_CURVES} кривых")
    parsed = []
    for axis, parts in zip("XY", sources, strict=True):
        names = []
        for index, part in enumerate(parts, 1):
            try:
                names.append(plot_variable(part))
            except ValueError as error:
                message = str(error) if part.strip() else "Укажите имя переменной"
                raise ValueError(f"{axis}, источник {index}: {message}") from error
        parsed.append(tuple(names))
    x, y = parsed
    if len(x) != len(y) and min(len(x), len(y)) != 1:
        raise ValueError("Укажите по одному источнику на кривую или одно общее имя для оси")
    return tuple(zip(x * count if len(x) == 1 else x, y * count if len(y) == 1 else y, strict=True))


def match_curves(previous, pairs):
    """Keep identities for unique exact matches and unambiguous edits."""
    old_pairs = [(curve.x_variable, curve.y_variable) for curve in previous]
    old_counts, new_counts = Counter(old_pairs), Counter(pairs)
    unique = {pair: curve for pair, curve in zip(old_pairs, previous, strict=True)
              if old_counts[pair] == new_counts[pair] == 1}
    matched = [unique.get(pair) for pair in pairs]
    used = {curve.id for curve in matched if curve is not None}
    for index, pair in enumerate(pairs):
        if (matched[index] is None and index < len(previous) and pair == old_pairs[index]
                and previous[index].id not in used):
            matched[index] = previous[index]
            used.add(previous[index].id)
    unmatched = [curve for curve in previous if curve.id not in used]
    open_indices = [index for index, curve in enumerate(matched) if curve is None]
    candidates = {}
    for axis, field in enumerate(("x_variable", "y_variable")):
        old_names = Counter(getattr(curve, field) for curve in unmatched)
        new_names = Counter(pairs[index][axis] for index in open_indices)
        by_name = {getattr(curve, field): curve for curve in unmatched if old_names[getattr(curve, field)] == 1}
        for index in open_indices:
            name = pairs[index][axis]
            if new_names[name] == 1 and name in by_name:
                candidates.setdefault(index, set()).add(by_name[name])
    contested = Counter(curve for options in candidates.values() for curve in options)
    for index, options in candidates.items():
        if len(options) == 1:
            (curve,) = options
            if contested[curve] == 1:
                x, y = pairs[index]
                matched[index] = replace(curve, x_variable=x, y_variable=y)
                used.add(curve.id)
    unmatched = [curve for curve in unmatched if curve.id not in used]
    if len(unmatched) == matched.count(None) == 1:
        index = matched.index(None)
        x, y = pairs[index]
        matched[index] = replace(unmatched[0], x_variable=x, y_variable=y)
    return tuple(curve if curve is not None else PlotCurve(*pair)
                 for curve, pair in zip(matched, pairs, strict=True))


def curve_labels(curves):
    names = Counter(curve.y_variable for curve in curves if not curve.label)
    return tuple(curve.label or (f"{curve.y_variable}({curve.x_variable})" if names[curve.y_variable] > 1
                                else curve.y_variable) for curve in curves)


@dataclass(frozen=True)
class VectorSeries:
    """Compatibility source for documents with inline vector expressions."""

    x_source: str = ""
    y_source: str = ""

    def __post_init__(self):
        _check_sources(self.x_source, self.y_source)


@dataclass(frozen=True)
class SamplingRange:
    parameter: str = "x"
    start: str = "-10"
    stop: str = "10"
    count: int = 1000

    def __post_init__(self):
        _check_sources(self.parameter, self.start, self.stop)
        if type(self.count) is not int or not 2 <= self.count <= MAX_PLOT_POINTS:
            raise ValueError(f"Количество точек должно быть от 2 до {MAX_PLOT_POINTS}")


@dataclass(frozen=True)
class FunctionSeries:
    expression: str = ""
    sampling: SamplingRange = field(default_factory=SamplingRange)

    def __post_init__(self):
        _check_sources(self.expression)
        if not isinstance(self.sampling, SamplingRange):
            raise ValueError("Недопустимые параметры выборки")


@dataclass(frozen=True)
class ParametricSeries:
    x_source: str = ""
    y_source: str = ""
    sampling: SamplingRange = field(default_factory=lambda: SamplingRange("t", "0", "2*const(pi)"))

    def __post_init__(self):
        _check_sources(self.x_source, self.y_source)
        if not isinstance(self.sampling, SamplingRange):
            raise ValueError("Недопустимые параметры выборки")


NamedSeries = VariableSeries | CurveSeries
PlotSeries = NamedSeries | VectorSeries | FunctionSeries | ParametricSeries


def series_key(series: PlotSeries):
    return series.calculation_key if isinstance(series, CurveSeries) else series


def source_names(series: NamedSeries):
    return series.source_names if isinstance(series, CurveSeries) else {series.x_variable, series.y_variable}


def named_curves(series: VariableSeries, region_id: str) -> CurveSeries:
    return CurveSeries((PlotCurve(series.x_variable, series.y_variable, id=region_id),))


def migrate_vector_series(series: VectorSeries) -> VariableSeries | VectorSeries:
    try:
        return VariableSeries(series.x_source, series.y_source)
    except ValueError:
        return series


@dataclass(frozen=True)
class PlotRegion:
    series: PlotSeries = field(default_factory=VectorSeries)
    position: Position = field(default_factory=Position)
    width_mm: float = 120
    height_mm: float = 80
    title: str = ""
    x_label: str = ""
    y_label: str = ""
    id: str = field(default_factory=lambda: str(uuid4()))
    x_axis: PlotAxisSettings = field(default_factory=PlotAxisSettings)
    y_axis: PlotAxisSettings = field(default_factory=PlotAxisSettings)
    appearance: PlotAppearance = field(default_factory=PlotAppearance)
    view_state: PlotViewState = field(default_factory=PlotViewState)
    kind: Literal["plot"] = field(default="plot", init=False)

    def __post_init__(self):
        validate_region_id(self.id)
        if not isinstance(self.position, Position) or not isinstance(self.series, PlotSeries):
            raise ValueError("Недопустимые параметры графика")
        if (not all(isinstance(axis, PlotAxisSettings) for axis in (self.x_axis, self.y_axis))
                or not isinstance(self.appearance, PlotAppearance) or not isinstance(self.view_state, PlotViewState)):
            raise ValueError("Недопустимые настройки осей или оформления")
        for name, minimum in (("width_mm", MIN_PLOT_WIDTH_MM), ("height_mm", MIN_PLOT_HEIGHT_MM)):
            value = getattr(self, name)
            finite_number(value, name)
            if not minimum <= value <= MAX_PLOT_SIZE_MM:
                raise ValueError("Размер графика вне допустимых границ")
        for label in (self.title, self.x_label, self.y_label):
            if not isinstance(label, str) or len(label) > MAX_PLOT_LABEL_LENGTH:
                raise ValueError("Недопустимая подпись графика")

    @property
    def has_display_settings(self):
        return (self.x_axis != PlotAxisSettings() or self.y_axis != PlotAxisSettings()
                or self.appearance != PlotAppearance()
                or isinstance(self.series, CurveSeries) and any(curve.style != CurveStyle() for curve in self.series.curves))

    @property
    def clipboard_text(self) -> str:
        series = self.series
        if isinstance(series, CurveSeries):
            x = "; ".join(c.x_variable for c in series.curves)
            y = "; ".join(c.y_variable for c in series.curves)
            return f"X: {x}\nY: {y}"
        if isinstance(series, VariableSeries):
            return f"X: {series.x_variable}\nY: {series.y_variable}"
        if isinstance(series, FunctionSeries):
            source = f"Y: {series.expression}"
        else:
            source = f"X: {series.x_source}\nY: {series.y_source}"
        if isinstance(series, VectorSeries):
            return source
        sampling = series.sampling
        return f"{source}\n{sampling.parameter}: {sampling.start} … {sampling.stop} ({sampling.count})"


def series_fields(series: PlotSeries, *, include_style=True) -> dict:
    if isinstance(series, CurveSeries):
        curves = []
        for curve in series.curves:
            fields = {"x_variable": curve.x_variable, "y_variable": curve.y_variable, "id": curve.id, "label": curve.label}
            if include_style and curve.style != CurveStyle():
                fields["style"] = asdict(curve.style)
            curves.append(fields)
        return {"curves": curves, "x_unit": series.x_unit,
                "y_unit": series.y_unit, "legend": series.legend}
    fields = asdict(series)
    if isinstance(series, FunctionSeries):
        return {"mode": "function", **fields}
    if isinstance(series, ParametricSeries):
        return {"mode": "parametric", **fields}
    return fields


def read_series(fields, *, allow_sampling=True, allow_variables=True, allow_curves=True, allow_style=False) -> PlotSeries:
    if not isinstance(fields, dict):
        raise ValueError("Недопустимые источники графика")
    if fields.keys() == {"x_source", "y_source"}:
        return VectorSeries(**fields)
    if allow_variables and fields.keys() == {"x_variable", "y_variable"}:
        return VariableSeries(**fields)
    if allow_curves and fields.keys() == {"curves", "x_unit", "y_unit", "legend"}:
        curves = fields["curves"]
        required = {"id", "x_variable", "y_variable", "label"}
        valid_keys = (required, required | {"style"}) if allow_style else (required,)
        if (not isinstance(curves, list) or not 1 <= len(curves) <= MAX_CURVES
                or any(not isinstance(curve, dict) or curve.keys() not in valid_keys
                       for curve in curves)):
            raise ValueError("Недопустимый список кривых")
        models = tuple(PlotCurve(**{**curve, "style": CurveStyle(**curve.get("style", {}))}) for curve in curves)
        return CurveSeries(models, fields["x_unit"], fields["y_unit"], fields["legend"])
    if allow_sampling:
        mode = fields.get("mode")
        sampling = fields.get("sampling")
        if isinstance(sampling, dict) and sampling.keys() == {"parameter", "start", "stop", "count"}:
            if mode == "function" and fields.keys() == {"mode", "expression", "sampling"}:
                return FunctionSeries(fields["expression"], SamplingRange(**sampling))
            if mode == "parametric" and fields.keys() == {"mode", "x_source", "y_source", "sampling"}:
                return ParametricSeries(fields["x_source"], fields["y_source"], SamplingRange(**sampling))
    raise ValueError("Недопустимые поля источника графика")


def plot_fields(region: PlotRegion) -> dict:
    fields = {"series": series_fields(region.series), "width_mm": region.width_mm, "height_mm": region.height_mm,
              "title": region.title, "x_label": region.x_label, "y_label": region.y_label}
    for key, default in PLOT_DISPLAY_FIELDS.items():
        value = getattr(region, key)
        if value != default():
            fields[key] = asdict(value)
    if region.view_state != PlotViewState():
        fields["view_state"] = {key: value for key, value in asdict(region.view_state).items() if value is not None}
    return fields


PLOT_DISPLAY_FIELDS = {"x_axis": PlotAxisSettings, "y_axis": PlotAxisSettings, "appearance": PlotAppearance}


POINT = Struct("<dd")
MAX_PASS_PLOT_POINTS = 600_000
MAX_PASS_PLOT_OPERATIONS = 5_000_000
PLOT_TIME_SECONDS = 10
PLOT_TIMEOUT = "plot_timeout"
# Leave headroom for auto-range padding and the ViewBox's pixel transform.
MAX_RENDER_COORDINATE = 1e307
MIN_RENDER_SPAN = 1e-300


@dataclass(frozen=True)
class PlotPoints:
    """Interleaved little-endian float64 pairs for display and worker transport."""

    data: bytes
    validity: bytes | None = None  # One byte per sample, omitted when every sample is valid.

    def __len__(self):
        return len(self.data) // POINT.size

    @property
    def valid_count(self) -> int:
        return len(self) if self.validity is None else self.validity.count(b"\x01")


@dataclass(frozen=True)
class PlotAxis:
    dimension: Dimension
    unit: str = ""

    @property
    def kind(self) -> UnitKind:
        # A unit on a zero-dimension curve axis denotes an angle.
        return UnitKind.ANGLE if self.dimension == DIMENSIONLESS and self.unit else UnitKind.LINEAR


@dataclass(frozen=True)
class CurveResult:
    id: str
    points: PlotPoints | None = None
    diagnostic: Diagnostic | None = None


@dataclass(frozen=True)
class PlotResult:
    curves: tuple[CurveResult, ...]
    axes: tuple[PlotAxis, PlotAxis] | None = None

    @property
    def point_count(self):
        return sum(len(curve.points) for curve in self.curves if curve.points is not None)

    @property
    def single_points(self):
        return self.curves[0].points if len(self.curves) == 1 else None


def _plot_source_error(code, message):
    return EngineError(Diagnostic(code, message))


def parse_plot_expression(source, *, limits, parser=parse):
    if not source.strip():
        raise _plot_source_error("plot_no_data", "Укажите выражение")
    node = parser(source, limits=limits)
    if isinstance(node, NumericResult):
        node = node.expression
    if not isinstance(node, Expression):
        raise _plot_source_error("plot_expression_required", "Источник должен быть выражением без присваивания или определения")
    return node


def plot_parameter(source: str) -> str:
    name = normalize_name(source.strip())
    if name is None or name in RESERVED_NAMES:
        raise _plot_source_error("plot_parameter", "Укажите допустимое, незарезервированное имя аргумента")
    return name

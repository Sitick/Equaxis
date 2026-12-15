"""Calculate a plot series without mutating its worksheet environment."""

from array import array
from collections import OrderedDict
from dataclasses import dataclass, replace
from itertools import repeat
from math import isfinite
from struct import Struct
from sys import byteorder, getsizeof
from time import perf_counter
from weakref import ref

from sympy import Expr, Integer

from equaxis.engine import ComputationMode, Diagnostic, EngineError
from equaxis.engine.ast import Expression, NumericResult
from equaxis.engine.context import EvaluationContext, MatrixValue, QuantityMatrixValue, RESERVED_NAMES
from equaxis.engine.evaluator import evaluate
from equaxis.units.display import automatic_unit_source
from equaxis.engine.limits import check_arithmetic
from equaxis.engine.numerics import approximate_number, compare_numbers
from equaxis.engine.parser import parse
from equaxis.engine.scalar_value import ScalarValue, minimum_source_digits
from equaxis.engine.validation import normalize_name
from equaxis.units import DIMENSIONLESS, Dimension, QuantityValue, UnitKind, parse_unit

from .plot import CurveSeries, FunctionSeries, PlotSeries, VariableSeries, VectorSeries

POINT = Struct("<dd")
MAX_PASS_PLOT_POINTS = 600_000
MAX_PASS_PLOT_OPERATIONS = 5_000_000
PLOT_TIME_SECONDS = 10
PLOT_TIMEOUT = "plot_timeout"
# Leave headroom for auto-range padding and the ViewBox's pixel transform.
MAX_RENDER_COORDINATE = 1e307
MIN_RENDER_SPAN = 1e-300
_INVALID_SAMPLE = frozenset({
    "division_by_zero", "numeric_error", "invalid_argument_value", "plot_complex", "plot_nonfinite",
})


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


@dataclass(frozen=True)
class _SamplingPlan:
    parameter: str
    scope: EvaluationContext
    x_source: Expression | None
    y_source: Expression
    start: Expr
    stop: Expr
    step: Expr
    source_digits: int | None


def _failure(code, message):
    return EngineError(Diagnostic(code, message))


def parse_plot_expression(source, *, limits, parser=parse):
    if not source.strip():
        raise _failure("plot_no_data", "Укажите выражение")
    node = parser(source, limits=limits)
    if isinstance(node, NumericResult):
        node = node.expression
    if not isinstance(node, Expression):
        raise _failure("plot_expression_required", "Источник должен быть выражением без присваивания или определения")
    return node


def plot_parameter(source: str) -> str:
    name = normalize_name(source.strip())
    if name is None or name in RESERVED_NAMES:
        raise _failure("plot_parameter", "Укажите допустимое, незарезервированное имя аргумента")
    return name


def _require_vector(value):
    if isinstance(value, (QuantityMatrixValue, QuantityValue)):
        raise _failure("plot_dimension", "Ось графика требует безразмерных данных")
    if not isinstance(value, MatrixValue) or min(value.shape) != 1:
        raise _failure("plot_vector_required", "Ожидается вектор-строка или вектор-столбец")
    return value


def _vector(source, context, settings, budget, parse):
    budget.consume(None)
    node = parse_plot_expression(source, limits=budget.limits, parser=parse)
    return _require_vector(evaluate(node, context, settings=settings, limits=budget.limits, _budget=budget))


def _variable(source, context, budget):
    budget.consume(None)
    value = context.get(source)
    if value is None:
        raise _failure("undefined_name", f"Не определена переменная {source}")
    return _require_vector(value)


def _coordinate(number, axis):
    try:
        coordinate = float(number)
    except TypeError as error:
        raise _failure("plot_complex", f"{axis}: координаты должны быть действительными") from error
    except (ValueError, OverflowError) as error:
        raise _failure("plot_nonfinite", f"{axis}: число вне диапазона координат графика") from error
    if not isfinite(coordinate) or abs(coordinate) > MAX_RENDER_COORDINATE or (coordinate == 0 and number.is_zero is False):
        raise _failure("plot_nonfinite", f"{axis}: число вне диапазона координат графика")
    return coordinate


def _checked_points(data, validity=None):
    low_x = low_y = float("inf")
    high_x = high_y = float("-inf")
    for index, (x, y) in enumerate(POINT.iter_unpack(data)):
        if validity is not None and not validity[index]:
            continue
        low_x, high_x = min(low_x, x), max(high_x, x)
        low_y, high_y = min(low_y, y), max(high_y, y)
    _check_span("X", low_x, high_x)
    _check_span("Y", low_y, high_y)
    return PlotPoints(bytes(data), None if validity is None else bytes(validity))


def _check_span(axis, low, high):
    if 0 < high - low < MIN_RENDER_SPAN:
        raise _failure("plot_nonfinite", f"{axis}: слишком малый диапазон для отрисовки")


def _vector_points(series, context, settings, budget, parse, *, remaining_points, cache):
    vectors = []
    variables = isinstance(series, VariableSeries)
    sources = (series.x_variable, series.y_variable) if variables else (series.x_source, series.y_source)
    for axis, source in zip(("X", "Y"), sources, strict=True):
        try:
            vectors.append(_variable(source, context, budget) if variables else _vector(source, context, settings, budget, parse))
        except EngineError as error:
            diagnostic = error.diagnostic
            raise _failure(diagnostic.code, f"{axis}: {diagnostic.message}") from error
    x, y = vectors
    count = len(x.matrix)
    if count != len(y.matrix):
        raise _failure("plot_length_mismatch", f"Длины векторов различаются: X — {count}, Y — {len(y.matrix)}")
    if not count:
        raise _failure("plot_no_data", "Нет точек для построения графика")
    if count > min(budget.limits.max_vector_elements, remaining_points):
        raise _failure("plot_point_limit", "Превышено допустимое число точек графиков на листе")
    # Charge the logical work for every graph, including cache hits.
    budget.consume(None, count)
    if variables:
        return cache.points(x, y, settings, budget)
    return cache.prepare(x, y, budget)


def _prepare_coordinates(x, y, budget, scales, axes):
    count = len(x.matrix)
    x_coordinates, y_coordinates = axes
    shared = x is y and scales[0] == scales[1]
    convert_x = x_coordinates is None
    convert_y = y_coordinates is None and not shared
    if convert_x:
        x_coordinates = array('d')
    if convert_y:
        y_coordinates = array('d')
    if convert_x or convert_y:
        x_cells = x.matrix.args[2] if convert_x else repeat(None, count)
        y_cells = y.matrix.args[2] if convert_y else repeat(None, count)
        # Keep the first error in sample order, with X taking priority at the same sample.
        for index, (x_value, y_value) in enumerate(zip(x_cells, y_cells, strict=True)):
            if index % 256 == 0:
                budget.consume(None, 0)
            if convert_x:
                x_coordinates.append(0.0 if index in x.undefined_indices else _scaled_coordinate(x_value, scales[0], "X", budget))
            if convert_y:
                y_coordinates.append(0.0 if index in y.undefined_indices else _scaled_coordinate(y_value, scales[1], "Y", budget))
    return x_coordinates, x_coordinates if shared else y_coordinates


def _pack_coordinates(x_coordinates, y_coordinates, x_holes, y_holes):
    count = len(x_coordinates)
    if not (x_holes or y_holes):
        _check_span("X", min(x_coordinates), max(x_coordinates))
        _check_span("Y", min(y_coordinates), max(y_coordinates))
        pairs = array('d', [0.0]) * (count * 2)
        pairs[::2], pairs[1::2] = x_coordinates, y_coordinates
        if byteorder != 'little':
            pairs.byteswap()
        return PlotPoints(pairs.tobytes())

    data = bytearray(count * POINT.size)
    validity = bytearray(count)
    for index, (x_coord, y_coord) in enumerate(zip(x_coordinates, y_coordinates, strict=True)):
        if index not in x_holes and index not in y_holes:
            POINT.pack_into(data, index * POINT.size, x_coord, y_coord)
            validity[index] = 1
    if not any(validity):
        raise _failure("plot_no_valid_samples", f"Нет пригодных точек из {count}")
    return _checked_points(data, validity)


def _scaled_coordinate(number, scale, axis, budget):
    if scale != 1:
        check_arithmetic("/", number, scale, budget.limits, None)
        number = number / scale
    return _coordinate(number, axis)


class VariablePlotCache:
    """Bounded coordinates for live immutable sources, with priority for complete pairs."""

    def __init__(self, *, max_bytes=8 * 1024 * 1024, max_entries=256):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.entries = OrderedDict()
        self.bytes = 0
        self.prepared = 0
        self.hits = 0
        self.axis_hits = 0
        self.converted = 0
        self.scaled = 0
        self.prepare_seconds = 0.0

    def points(self, x, y, settings, budget, scales=(1, 1)):
        key = id(x), id(y), settings, budget.limits, scales
        points = self._find(key, (x, y))
        if points is not None:
            self.hits += 1
            return points
        axis_keys = tuple((id(value), settings, budget.limits, scale) for value, scale in zip((x, y), scales))
        points = self.prepare(x, y, budget, scales, axis_keys=axis_keys)
        self._remember(key, (x, y), points, len(points.data) + len(points.validity or b""))
        return points

    def prepare(self, x, y, budget, scales=(1, 1), *, axis_keys=None):
        self.prepared += 1
        started = perf_counter()
        try:
            values = x, y
            cached = (None, None) if axis_keys is None else tuple(self._find(key, (value,)) for key, value in zip(axis_keys, values))
            self.axis_hits += sum(axis is not None for axis in cached)
            axes = _prepare_coordinates(x, y, budget, scales, cached)
            for index, (value, old, axis, scale) in enumerate(zip(values, cached, axes, scales)):
                if old is not None or index == 1 and axis is axes[0]:
                    continue
                count = len(axis) - len(value.undefined_indices)
                self.converted += count
                if scale != 1:
                    self.scaled += count
                if axis_keys is not None:
                    self._remember(axis_keys[index], (value,), axis, getsizeof(axis))
            return _pack_coordinates(*axes, x.undefined_indices, y.undefined_indices)
        finally:
            self.prepare_seconds += perf_counter() - started

    def _find(self, key, values):
        if (entry := self.entries.get(key)) is not None:
            sources, result, _ = entry
            if all(source() is value for source, value in zip(sources, values, strict=True)):
                self.entries.move_to_end(key)
                return result
            self.remove(key)
        return None

    def _remember(self, key, values, result, size):
        if self.max_entries and size <= self.max_bytes:
            self.entries[key] = tuple(map(ref, values)), result, size
            self.bytes += size
            while len(self.entries) > self.max_entries or self.bytes > self.max_bytes:
                # Individual arrays use spare space. Keep the existing reuse of finished curves.
                oldest_axis = next((key for key, (sources, _, _) in self.entries.items() if len(sources) == 1), None)
                self.remove(oldest_axis if oldest_axis is not None else next(iter(self.entries)))

    def remove(self, key):
        self.bytes -= self.entries.pop(key)[2]

    def prune(self):
        for key, (sources, _, _) in tuple(self.entries.items()):
            if any(source() is None for source in sources):
                self.remove(key)


def _scalar(value, label) -> ScalarValue:
    if isinstance(value, (QuantityMatrixValue, QuantityValue)):
        raise _failure("plot_dimension", f"{label}: требуется безразмерное число")
    if not isinstance(value, ScalarValue):
        raise _failure("plot_scalar_required", f"{label}: требуется скалярное число")
    return value


def _prepare(label, source, budget, parser):
    budget.consume(None)
    try:
        return parse_plot_expression(source, limits=budget.limits, parser=parser)
    except EngineError as error:
        raise _failure(error.diagnostic.code, f"{label}: {error.diagnostic.message}") from error


def _bound(label, source, context, settings, budget, parser):
    node = _prepare(label, source, budget, parser)
    try:
        evaluated = evaluate(node, context, settings=replace(settings, mode=ComputationMode.EXACT),
                             limits=budget.limits, _budget=budget)
    except EngineError as error:
        raise _failure(error.diagnostic.code, f"{label}: {error.diagnostic.message}") from error
    value = _scalar(evaluated, label)
    try:
        real = value.number.is_real
        if real is None:
            real = approximate_number(value.number, settings.precision).is_real
    except (ArithmeticError, ValueError, TypeError) as error:
        raise _failure("plot_bound", f"{label}: требуется конечное действительное число") from error
    if real is not True:
        raise _failure("plot_bound", f"{label}: требуется конечное действительное число")
    return value


def _prepare_sampling(series, context, settings, budget, parser) -> _SamplingPlan:
    sampling = series.sampling
    parameter = plot_parameter(sampling.parameter)
    if isinstance(series, FunctionSeries):
        x_node = None
        y_node = _prepare("Функция", series.expression, budget, parser)
    else:
        x_node = _prepare("X", series.x_source, budget, parser)
        y_node = _prepare("Y", series.y_source, budget, parser)
    first = _bound("Начало", sampling.start, context, settings, budget, parser)
    last = _bound("Конец", sampling.stop, context, settings, budget, parser)
    if compare_numbers("==", first.number, last.number, None, settings.precision):
        raise _failure("plot_range", "Границы диапазона должны различаться")
    delta = budget.arithmetic("-", last.number, first.number, span=None)
    step = budget.arithmetic("/", delta, Integer(sampling.count - 1), span=None)
    source_digits = minimum_source_digits((first.significant_digits, last.significant_digits))
    # One private scope per series. User functions still use their own captured bindings.
    scope = EvaluationContext(context.snapshot(), _seed_origin=False, _unit_registry=context.unit_registry)
    return _SamplingPlan(parameter, scope, x_node, y_node, first.number, last.number, step, source_digits)


def _sample_coordinate(node, axis, argument, scope, settings, budget):
    try:
        number = argument if node is None else _scalar(
            evaluate(node, scope, settings=settings, limits=budget.limits, _budget=budget), axis,
        ).number
        return _coordinate(number, axis), None
    except EngineError as error:
        if error.diagnostic.code not in _INVALID_SAMPLE:
            raise
        return None, error.diagnostic.message


def _sampled_points(series, context, settings, budget, parser, *, remaining_points):
    count = series.sampling.count
    limits = budget.limits
    if count > min(limits.max_vector_elements, remaining_points):
        raise _failure("plot_point_limit", "Превышено допустимое число точек графиков")
    plan = _prepare_sampling(series, context, settings, budget, parser)
    budget.require(None, count)
    data = bytearray(count * POINT.size)
    validity = bytearray(count)
    first_error = None
    for index in range(count):
        budget.consume(None)
        if index == 0:
            argument = plan.start
        elif index == count - 1:
            argument = plan.stop
        else:
            offset = budget.arithmetic("*", Integer(index), plan.step, span=None)
            argument = budget.arithmetic("+", plan.start, offset, span=None)
        plan.scope.bind(plan.parameter, ScalarValue(argument, settings=settings, limits=limits,
                                                  significant_digits=plan.source_digits))
        x, x_error = _sample_coordinate(plan.x_source, "X", argument, plan.scope, settings, budget)
        y, y_error = _sample_coordinate(plan.y_source, "Y", argument, plan.scope, settings, budget)
        if x_error is None and y_error is None:
            POINT.pack_into(data, index * POINT.size, x, y)
            validity[index] = 1
        elif first_error is None:
            first_error = x_error or y_error
    if first_error is None:
        return _checked_points(data)
    if not any(validity):
        raise _failure("plot_no_valid_samples", f"Нет пригодных точек из {count}. {first_error}")
    return _checked_points(data, validity)


def evaluate_series(series: PlotSeries, context, settings, budget, parse, *, remaining_points, cache=None):
    if isinstance(series, (VectorSeries, VariableSeries)):
        return _vector_points(series, context, settings, budget, parse, remaining_points=remaining_points,
                              cache=cache if cache is not None else VariablePlotCache())
    return _sampled_points(series, context, settings, budget, parse, remaining_points=remaining_points)


def _dimensioned_vector(context, name, axis, budget):
    budget.consume(None)
    value = context.get(name)
    if value is None:
        raise _failure("undefined_name", f"{axis}: не определена переменная {name}")
    if not isinstance(value, (MatrixValue, QuantityMatrixValue)) or min(value.shape) != 1:
        raise _failure("plot_vector_required", f"{axis}: ожидается вектор-строка или вектор-столбец")
    if len(value.unknown_dimension_indices) == len(value.matrix):
        raise _failure("plot_no_valid_samples", f"{axis}: вектор {name} не содержит определённых координат")
    if isinstance(value, MatrixValue):
        return value, (DIMENSIONLESS, UnitKind.LINEAR)
    signature = value.homogeneous_dimension, value.homogeneous_kind
    if signature[0] is None:
        # A hole can carry metadata but does not override the dimensions of defined cells.
        known = {value.cell_unit(i).signature for i in range(len(value.matrix)) if i not in value.undefined_indices}
        if not known:
            known = {value.cell_unit(i).signature for i in range(len(value.matrix)) if i not in value.unknown_dimension_indices}
        if len(known) != 1:
            raise _failure("plot_mixed_dimensions", f"{axis}: вектор {name} не имеет единой физической размерности")
        signature = next(iter(known))
    return value, signature


def _explicit_axis(source, context, axis, budget):
    if source is None:
        return None
    try:
        unit = parse_unit(source, registry=context.unit_registry, budget=budget)
    except EngineError as error:
        raise _failure(error.diagnostic.code, f"{axis}: {error.diagnostic.message}") from error
    if unit.kind is not UnitKind.ANGLE and (unit.kind is not UnitKind.LINEAR or unit.dimension == DIMENSIONLESS):
        raise _failure("plot_axis_unit", f"{axis}: требуется линейная физическая или угловая единица")
    return PlotAxis(unit.dimension, unit.source), unit.scale


def _auto_axis(signature, registry):
    dimension, kind = signature
    if kind is UnitKind.ANGLE:
        return PlotAxis(dimension, "rad"), 1
    if dimension == DIMENSIONLESS:
        return PlotAxis(dimension), 1
    return PlotAxis(dimension, automatic_unit_source(dimension, registry=registry)), 1


def evaluate_curves(series: CurveSeries, context, settings, budget_for_curve, *, remaining_points, cache):
    """Choose common axes from explicit constraints and the first drawable pair."""
    try:
        budget = budget_for_curve()
        fixed = (_explicit_axis(series.x_unit, context, "X", budget), _explicit_axis(series.y_unit, context, "Y", budget))
    except EngineError as error:
        return PlotResult(tuple(CurveResult(curve.id, diagnostic=error.diagnostic) for curve in series.curves))

    chosen = fixed
    results = []
    for curve in series.curves:
        budget = budget_for_curve()
        try:
            x, x_signature = _dimensioned_vector(context, curve.x_variable, "X", budget)
            y, y_signature = _dimensioned_vector(context, curve.y_variable, "Y", budget)
            count = len(x.matrix)
            if count != len(y.matrix):
                raise _failure("plot_length_mismatch", f"Длины векторов различаются: X — {count}, Y — {len(y.matrix)}")
            if count > min(budget.limits.max_vector_elements, remaining_points):
                raise _failure("plot_point_limit", "Превышено допустимое число точек графиков на листе")
            trial = []
            for axis, signature, selected in zip(("X", "Y"), (x_signature, y_signature), chosen, strict=True):
                if selected is not None and signature != (selected[0].dimension, selected[0].kind):
                    suffix = selected[0].unit or "без единицы"
                    raise _failure("plot_axis_dimension", f"{axis}: вид или размерность кривой несовместимы с осью ({suffix})")
                trial.append(selected or _auto_axis(signature, context.unit_registry))
            scales = tuple(pair[1] for pair in trial)
            budget.consume(None, count * (1 + sum(scale != 1 for scale in scales)))
            points = cache.points(x, y, settings, budget, scales)
        except EngineError as error:
            results.append(CurveResult(curve.id, diagnostic=error.diagnostic))
        else:
            chosen = tuple(trial)
            remaining_points -= len(points)
            results.append(CurveResult(curve.id, points=points))
    axes = tuple(pair[0] for pair in chosen) if any(result.points is not None for result in results) else None
    return PlotResult(tuple(results), axes)

"""Shared formatting of cached immutable values, without executing source expressions."""

from collections.abc import Sequence
from dataclasses import replace

from sympy import Expr, Float, ImmutableMatrix
from equaxis.units import SI_REGISTRY, UnitKind
from equaxis.units.definitions import MAX_UNIT_SOURCE_LENGTH
from equaxis.units.constants import BUILTIN_CONSTANTS
from equaxis.units.parser import parse_unit, parse_unit_syntax
from equaxis.units.registry import UnitRegistry
from .context import BooleanValue, MatrixValue, QuantityMatrixValue, QuantityValue, ScalarValue, Value
from .diagnostics import Diagnostic, EngineError
from .formatting import _format_quantity, _format_quantity_matrix, _matrix_cells, _quantity_matrix_units, format_matrix, format_value
from .limits import EvaluationBudget, check_output_length, fail_limit
from .matrix_display import CellUnits, MatrixDisplayUnits, compatible_cell_units, matrix_display_unit, unit_source
from .presentation import (
    MAX_VECTOR_COPY_BYTES, VECTOR_PREVIEW_EDGE, VECTOR_PREVIEW_THRESHOLD, IsolatedResult, IsolatedStatus,
    MatrixCellPresentation, MatrixPresentation, NumericPresentation, PresentationKind,
    QuantityMatrixCellPresentation, QuantityMatrixPresentation, QuantityPresentation, UnitPresentation, VectorPreview,
)
from .presentation_text import clipboard_matrix_text, result_text, unit_text
from .quantity_matrix_arithmetic import QuantityMatrixArithmetic
from .settings import ComputationMode, DisplaySettings
from .sequence import ResultValue
from .symbolic import SymbolicUndefined, SymbolicValue
from .symbolic_matrix import SymbolicMatrix
from .symbolic_presentation import parse_symbolic_presentation, symbolic_matrix_presentation, symbolic_presentation
from .undefined import UndefinedValue
from .vector_presentation import vector_copy_fits


def _presentation(value: Value, display: DisplaySettings, result: IsolatedResult, budget: EvaluationBudget,
                  *, overrides=None) -> IsolatedResult:
    presentation = _format_presentation(value, display, result, budget, overrides=overrides)
    if presentation.status == IsolatedStatus.VALUE and _is_numeric_approximation(value):
        return replace(presentation, approximate=True)
    return presentation


def _is_numeric_approximation(value: Value) -> bool:
    if isinstance(value, (ScalarValue, QuantityValue)) and value.explicit_approximation:
        return True
    if isinstance(value, (MatrixValue, QuantityMatrixValue)):
        return any(number.has(Float) for number in value.matrix)
    if isinstance(value, (BooleanValue, UndefinedValue)) or value.settings.mode is ComputationMode.EXACT:
        return False
    number = value.canonical if isinstance(value, QuantityValue) else value.number
    return value.significant_digits is None and number.has(Float)


def _format_presentation(value: Value, display: DisplaySettings, result: IsolatedResult,
                         budget: EvaluationBudget, *, overrides) -> IsolatedResult:
    limits = budget.limits
    try:
        if (isinstance(value, (MatrixValue, QuantityMatrixValue)) and min(value.shape) == 1
                and max(value.shape) > VECTOR_PREVIEW_THRESHOLD):
            return vector_presentation(value, display, result, budget, overrides=overrides)
        if isinstance(value, QuantityValue):
            text, number, symbol = _format_quantity(value, display, limits, budget)
            unit = UnitPresentation.from_syntax(parse_unit_syntax(symbol)) if symbol else None
            return replace(result, text=text, kind=PresentationKind.QUANTITY, dimension=value.dimension,
                           quantity=QuantityPresentation(
                number, unit, value.kind,
            ))
        if isinstance(value, QuantityMatrixValue):
            return _quantity_matrix(value, display, result, budget, _quantity_matrix_units(value, display, budget, overrides))
        if isinstance(value, MatrixValue):
            text, cells = format_matrix(value, display, limits)
            presentation = tuple(
                MatrixCellPresentation(cell, PresentationKind.UNDEFINED) if index in value.undefined_indices
                else _number_presentation(number, cell, display)
                for index, (number, cell) in enumerate(zip(value.matrix, cells, strict=True))
            )
            return replace(result, text=text, kind=PresentationKind.MATRIX, matrix=MatrixPresentation(
                value.rows, value.cols, presentation,
            ))
        text = format_value(value, display, limits=limits, _budget=budget)
    except EngineError as error:
        return replace(result, diagnostic=error.diagnostic, status=IsolatedStatus.FORMAT_ERROR)
    except (ArithmeticError, ValueError, TypeError, RecursionError) as error:
        return replace(result, diagnostic=Diagnostic("numeric_error", str(error)), status=IsolatedStatus.FORMAT_ERROR)
    if isinstance(value, BooleanValue):
        return replace(result, text=text, kind=PresentationKind.BOOLEAN)
    if isinstance(value, UndefinedValue):
        return replace(result, text=text, kind=PresentationKind.UNDEFINED)
    number = _number_presentation(value.number, text, display)
    constant_id = next((item.identifier for item in BUILTIN_CONSTANTS.values()
                        if item.unit is None and item.number is value.number), None)
    return replace(result, text=text, kind=number.kind, fraction=number.fraction, constant_id=constant_id)


def _quantity_matrix(
    value: QuantityMatrixValue, display: DisplaySettings, result: IsolatedResult, budget: EvaluationBudget,
    selection: MatrixDisplayUnits, *, indices: tuple[int, ...] | None = None,
) -> IsolatedResult:
    parts: list[tuple[NumericPresentation, str]] = []
    text = _format_quantity_matrix(value, display, budget, collect=lambda *part: parts.append(part),
                                   units=selection, indices=indices)
    units: dict[str, UnitPresentation | None] = {"": None}

    def unit(symbol: str) -> UnitPresentation | None:
        if symbol not in units:
            units[symbol] = UnitPresentation.from_syntax(parse_unit_syntax(symbol))
        return units[symbol]

    common = unit(selection.common_source)
    cells = tuple(QuantityMatrixCellPresentation(number, None if common is not None else unit(symbol))
                  for number, symbol in parts)
    if indices is None:
        rows, cols = value.shape
    else:
        rows, cols = (1, len(indices)) if value.rows == 1 else (len(indices), 1)
    matrix = QuantityMatrixPresentation(rows, cols, cells, common)
    dimension = value.homogeneous_dimension
    default = unit_source(selection.default, dimension, value.homogeneous_kind) if dimension is not None else None
    return replace(result, text=text, kind=PresentationKind.QUANTITY_MATRIX, quantity_matrix=matrix,
                   dimension=dimension, matrix_default_unit=default)


def _sample(value: MatrixValue, indices: Sequence[int]) -> MatrixValue:
    digits = value.cell_significant_digits
    return MatrixValue(ImmutableMatrix(1, len(indices), [value.matrix[i] for i in indices]),
                       settings=value.settings, limits=value.limits,
                       cell_significant_digits=tuple(digits[i] for i in indices) if digits is not None else None,
                       undefined_indices=frozenset(j for j, i in enumerate(indices) if i in value.undefined_indices),
                       unknown_dimension_indices=frozenset(j for j, i in enumerate(indices) if i in value.unknown_dimension_indices))


def vector_presentation(
    value: MatrixValue | QuantityMatrixValue, display: DisplaySettings, result: IsolatedResult,
    budget: EvaluationBudget, *, overrides=None,
) -> IsolatedResult:
    size = len(value.matrix)
    edge = VECTOR_PREVIEW_EDGE
    common = None
    sample = None
    matrix_sample = None
    dimension = None
    default_unit = None
    if isinstance(value, QuantityMatrixValue):
        selection = _quantity_matrix_units(value, display, budget, overrides)
        display_sample = _quantity_matrix(value, display, IsolatedResult(), budget, selection,
                                          indices=(*range(edge), *range(size - edge, size)))
        sample = display_sample.quantity_matrix
        common = sample.common_unit
        dimension = display_sample.dimension
        default_unit = display_sample.matrix_default_unit
        rows, cols = (1, edge) if value.rows == 1 else (edge, 1)
        half = replace(sample, rows=rows, cols=cols, common_unit=None)
        head = replace(display_sample, quantity_matrix=replace(half, cells=sample.cells[:edge]))
        tail = replace(display_sample, quantity_matrix=replace(half, cells=sample.cells[edge:]))
    else:
        head = _presentation(_sample(value, range(edge)), display, IsolatedResult(), budget)
        tail = _presentation(_sample(value, range(size - edge, size)), display, IsolatedResult(), budget)
    if head.diagnostic is not None or tail.diagnostic is not None:
        return replace(result, diagnostic=head.diagnostic or tail.diagnostic, status=IsolatedStatus.FORMAT_ERROR)
    if head.matrix is not None and tail.matrix is not None:
        rows, cols = (1, 2 * edge) if value.rows == 1 else (2 * edge, 1)
        matrix_sample = replace(head.matrix, rows=rows, cols=cols, cells=head.matrix.cells + tail.matrix.cells)
    suffix = f" {unit_text(common)}" if common is not None else ""
    text = f'{result_text(head)} … {result_text(tail)}{suffix}  ({value.rows}×{value.cols})'
    check_output_length(len(text), budget.limits.max_output_length)

    # Complete text is bounded independently of visible text. No full cell layout or
    # canonical array crosses the process boundary. Failure never turns into truncation.
    copy_text = number_text = None
    policy = replace(budget.limits, max_output_length=MAX_VECTOR_COPY_BYTES)
    complete = numbers = None
    if isinstance(value, MatrixValue):
        # Every cell has at least one character. Count the brackets and
        # separators of the actual clipboard layout before formatting cells.
        minimum_length = 3 * size if value.rows == 1 else 6 * size - 1
        if minimum_length <= MAX_VECTOR_COPY_BYTES:
            try:
                cells = _matrix_cells(value, display, policy)
            except EngineError:
                pass
            else:
                complete = clipboard_matrix_text(value.rows, value.cols, cells)
    else:
        copy_budget = EvaluationBudget(policy)
        copy_budget.remaining = budget.remaining
        try:
            full = _quantity_matrix(value, display, IsolatedResult(), copy_budget, selection)
        except EngineError:
            full = None
        budget.consume(None, budget.remaining - copy_budget.remaining)
        if full is not None:
            complete = result_text(full)
            numbers = result_text(full, numbers_only=True)
            numbers = None if numbers == complete else numbers
    if complete is not None and vector_copy_fits(complete, numbers):
        copy_text, number_text = complete, numbers
    return replace(result, text=text, kind=PresentationKind.VECTOR_PREVIEW,
                   vector_preview=VectorPreview(value.rows, value.cols, common, copy_text, number_text,
                                                len(value.undefined_indices), sample, matrix_sample),
                   dimension=dimension, matrix_default_unit=default_unit)


def _with_display_unit(value: Value, source: str, registry: UnitRegistry, budget: EvaluationBudget) -> Value:
    if not isinstance(source, str) or not 0 < len(source) <= MAX_UNIT_SOURCE_LENGTH:
        fail_limit("unit_syntax_error", "Недопустимая запись единицы результата")
    if not isinstance(value, (QuantityValue, QuantityMatrixValue)):
        fail_limit("invalid_unit_conversion", "Результат не содержит физической величины")
    if isinstance(value, QuantityMatrixValue) and value.homogeneous_dimension is None:
        fail_limit("incompatible_dimensions", "Смешанная матрица не имеет общей единицы результата")
    target = parse_unit(source, registry=registry, budget=budget)
    if isinstance(value, QuantityMatrixValue):
        return QuantityMatrixArithmetic(budget, value.settings, None).convert(value, target)
    if target.dimension != value.dimension:
        fail_limit("incompatible_dimensions", "Единица результата имеет другую размерность")
    if not value.compatible_with(target):
        fail_limit("incompatible_quantity_kinds", "Единица результата имеет другой вид величины")
    return replace(value, preferred_unit=target)


def _format_unit_choice(
    value: ResultValue, previous: ResultValue, active: str | None, requested: str | None, registry: UnitRegistry,
    display: DisplaySettings, result: IsolatedResult, budget: EvaluationBudget, *, cell_units: CellUnits = (),
) -> tuple[IsolatedResult, ResultValue, str | None]:
    overrides = {}
    if cell_units:
        if isinstance(value, QuantityMatrixValue):
            overrides, discarded = compatible_cell_units(
                value.shape, lambda index: value.cell_unit(index).signature, cell_units, registry, budget,
            )
        elif isinstance(value, SymbolicMatrix):
            overrides, discarded = compatible_cell_units(
                value.shape, lambda index: (value.cells[index].dimension, value.cells[index].kind),
                cell_units, registry, budget,
            )
        else:
            discarded = tuple((row, col) for row, col, _ in cell_units)
        result = replace(result, discarded_cell_units=discarded)
    if isinstance(value, SymbolicMatrix):
        return _symbolic_matrix(value, active, requested, registry, display, result, budget, overrides)
    if isinstance(value, (SymbolicValue, SymbolicUndefined)):
        issue = None
        previous_active = active
        active = None
        presented = value
        dimension = None
        selectable = isinstance(value, SymbolicValue) and value.dimensional and value.remainder is None
        try:
            if requested is not None and selectable:
                if requested == previous_active:
                    presented, active = previous, requested
                else:
                    try:
                        target = parse_unit(requested, registry=registry, budget=budget)
                        if target.dimension != value.dimension:
                            fail_limit("incompatible_dimensions", "Единица результата несовместима с размерностью величины")
                        if target.kind is not value.kind:
                            fail_limit("incompatible_quantity_kinds", "Единица результата имеет другой вид величины")
                        presented, active = replace(value, preferred_unit=target), requested
                    except EngineError as error:
                        issue = error.diagnostic
                        presented, active = previous, previous_active
            elif requested is not None:
                issue = Diagnostic("invalid_unit_conversion", "У результата нет доступной общей единицы")
            if isinstance(value, SymbolicUndefined):
                text = "undefined"
                symbolic = parse_symbolic_presentation(text, budget.limits)
            else:
                text, symbolic = symbolic_presentation(presented, budget, base=active is None and display.unit_mode == "base")
                dimension = value.dimension if selectable else None
        except EngineError as error:
            return replace(result, status=IsolatedStatus.FORMAT_ERROR, diagnostic=error.diagnostic), value, None
        return replace(result, text=text, symbolic=symbolic, kind=PresentationKind.SYMBOLIC,
                       approximate=not isinstance(value, SymbolicUndefined) and value.approximate,
                       unit_issue=issue, dimension=dimension), presented, active
    if requested == active:
        return _presentation(previous, display, result, budget, overrides=overrides), previous, active
    if requested is None:
        return _presentation(value, display, result, budget, overrides=overrides), value, None
    try:
        presented = _with_display_unit(value, requested, registry, budget)
        reply = _presentation(presented, display, result, budget, overrides=overrides)
        if reply.status == IsolatedStatus.FORMAT_ERROR:
            raise EngineError(reply.diagnostic)
    except EngineError as error:
        fallback = _presentation(previous, display, result, budget, overrides=overrides)
        return replace(fallback, unit_issue=error.diagnostic), previous, active
    return reply, presented, requested


def _symbolic_matrix(value, active, requested, registry, display, result, budget, overrides):
    base = display.unit_mode == "base"
    first = value.cells[0]
    dimension, kind = first.dimension, first.kind
    if (dimension is None or dimension.is_dimensionless and kind is UnitKind.LINEAR
            or any((cell.dimension, cell.kind) != (dimension, kind) for cell in value.cells)):
        dimension = None
    target = None
    issue = None
    try:
        if requested is not None:
            try:
                if dimension is None:
                    fail_limit("incompatible_dimensions", "Смешанная матрица не имеет общей единицы результата")
                target = matrix_display_unit(requested, dimension, registry, budget, kind=kind)
            except EngineError as error:
                issue = error.diagnostic
                requested = active if dimension is not None else None
                if requested is not None:
                    target = matrix_display_unit(requested, dimension, registry, budget, kind=kind)
        default = target
        if default is None and dimension is not None and not base:
            default = first.preferred_unit or SI_REGISTRY.coherent_display_unit(dimension, kind)
        units = MatrixDisplayUnits.select(dimension, len(value.cells), default, overrides, kind=kind)
        text, symbolic, preview = symbolic_matrix_presentation(value, budget, base=base, units=units)
    except EngineError as error:
        return replace(result, status=IsolatedStatus.FORMAT_ERROR, diagnostic=error.diagnostic), value, None
    return replace(result, text=text, symbolic=symbolic, kind=PresentationKind.SYMBOLIC,
                   approximate=value.approximate, vector_preview=preview, unit_issue=issue,
                   dimension=dimension,
                   matrix_default_unit=unit_source(default, dimension, kind) if dimension is not None else None), value, requested


def _number_presentation(number: Expr, text: str, display: DisplaySettings) -> MatrixCellPresentation:
    if display.number_format == "fraction" and number.is_Rational and "/" in text:
        numerator, denominator = text.split("/", 1)
        return MatrixCellPresentation(text, PresentationKind.FRACTION, (numerator, denominator))
    kind = PresentationKind.REAL if number.is_real is True else PresentationKind.COMPLEX
    return MatrixCellPresentation(text, kind)



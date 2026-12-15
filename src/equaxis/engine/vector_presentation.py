"""Bounded vector previews and complete clipboard text, separate from canonical values."""

from dataclasses import dataclass, replace
from collections.abc import Sequence
import json
from typing import TYPE_CHECKING

import sympy as sp

from .context import MatrixValue, QuantityMatrixValue
from .limits import EvaluationBudget, EvaluationLimits
from .presentation import QuantityMatrixPresentation, UnitPresentation
from .settings import DisplaySettings

if TYPE_CHECKING:
    from .isolated import IsolatedResult, MatrixPresentation

VectorValue = MatrixValue | QuantityMatrixValue

VECTOR_PREVIEW_THRESHOLD = 64
VECTOR_PREVIEW_EDGE = 6
# Encoded clipboard strings share the existing 512 KiB result frame with the preview.
MAX_VECTOR_COPY_BYTES = 256 * 1024


@dataclass(frozen=True)
class VectorPreview:
    rows: int
    cols: int
    unit: UnitPresentation | None = None
    copy_text: str | None = None
    number_text: str | None = None
    undefined_count: int = 0
    quantity_sample: QuantityMatrixPresentation | None = None
    matrix_sample: 'MatrixPresentation | None' = None


def is_large_vector(value: object) -> bool:
    return (isinstance(value, (MatrixValue, QuantityMatrixValue)) and min(value.shape) == 1
            and max(value.shape) > VECTOR_PREVIEW_THRESHOLD)


def _sample(value: MatrixValue, indices: Sequence[int]) -> MatrixValue:
    digits = value.cell_significant_digits
    return MatrixValue(sp.ImmutableMatrix(1, len(indices), [value.matrix[i] for i in indices]),
                       settings=value.settings, limits=value.limits,
                       cell_significant_digits=tuple(digits[i] for i in indices) if digits is not None else None,
                       undefined_indices=frozenset(j for j, i in enumerate(indices) if i in value.undefined_indices),
                       unknown_dimension_indices=frozenset(j for j, i in enumerate(indices) if i in value.unknown_dimension_indices))


def vector_presentation(value: VectorValue, display: DisplaySettings, result: 'IsolatedResult',
                        budget: EvaluationBudget, *, overrides=None) -> 'IsolatedResult':
    from .isolated import IsolatedResult, IsolatedStatus, PresentationKind
    from .presentation_text import _matrix_text, result_text, unit_text
    from .result_formatting import _presentation, _quantity_matrix
    from .diagnostics import EngineError
    from .formatting import _matrix_cells, _quantity_matrix_units, check_output_length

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
                complete = _matrix_text(value.rows, value.cols, cells)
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
    if complete is not None and len(json.dumps([complete, numbers], ensure_ascii=True)) <= MAX_VECTOR_COPY_BYTES:
        copy_text, number_text = complete, numbers
    return replace(result, text=text, kind=PresentationKind.VECTOR_PREVIEW,
                   vector_preview=VectorPreview(value.rows, value.cols, common, copy_text, number_text,
                                                len(value.undefined_indices), sample, matrix_sample),
                   dimension=dimension, matrix_default_unit=default_unit)


def decode_preview(data: object, limits: EvaluationLimits) -> VectorPreview:
    from .limits import check_matrix_size
    from .diagnostics import EngineError
    from .presentation import decode_unit
    if not isinstance(data, dict) or data.keys() - {'undefined_count'} != {'rows', 'cols', 'unit', 'copy_text', 'number_text'}:
        raise ValueError('Invalid vector preview fields')
    rows, cols = data['rows'], data['cols']
    if (type(rows) is not int or type(cols) is not int or min(rows, cols) != 1
            or max(rows, cols) <= VECTOR_PREVIEW_THRESHOLD):
        raise ValueError('Invalid vector preview shape')
    try:
        check_matrix_size(rows, cols, limits)
    except EngineError as error:
        raise ValueError('Vector preview exceeds resource policy') from error
    complete, numbers = data['copy_text'], data['number_text']
    if (any(item is not None and (not isinstance(item, str) or not item or '…' in item) for item in (complete, numbers))
            or complete is None and numbers is not None
            or len(json.dumps([complete, numbers], ensure_ascii=True).encode('ascii')) > MAX_VECTOR_COPY_BYTES):
        raise ValueError('Invalid complete vector clipboard text')
    count = data.get('undefined_count', 0)
    if type(count) is not int or not 0 <= count <= rows * cols:
        raise ValueError('Invalid undefined count')
    return VectorPreview(rows, cols, decode_unit(data['unit']), complete, numbers, count)

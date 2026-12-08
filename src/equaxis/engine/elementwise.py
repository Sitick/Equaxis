"""Pair scalar operands and matching matrix cells within the evaluation budget."""

from collections.abc import Callable
from dataclasses import replace
import sympy as sp

from .context import BooleanValue, EvaluationContext, Matrix, ORIGIN_NAME
from .diagnostics import Diagnostic, EngineError, LocalMathError
from .quantity_arithmetic import Numeric, numeric_number
from .quantity_matrix_arithmetic import MATRIX_TYPES, Operand, QuantityMatrixArithmetic
from .scalar_value import ScalarValue
from .undefined import UNDEFINED, UndefinedValue


def collect_cells(rows, cols, values, arithmetic):
    numbers, metadata, missing, unknown = [], [], set(), set()
    for index, value in enumerate(values):
        if isinstance(value, UndefinedValue):
            missing.add(index)
            if value.dimension is None:
                unknown.add(index)
            numbers.append(sp.S.Zero)
        else:
            numbers.append(numeric_number(value))
        metadata.append(arithmetic.scalar_metadata(value))
    return arithmetic.from_elements(rows, cols, numbers, metadata, missing=frozenset(missing), unknown=frozenset(unknown))


def map_cells(
    operands: tuple[Operand | BooleanValue, ...], operation: Callable[..., Numeric],
    arithmetic: QuantityMatrixArithmetic, context: EvaluationContext, *, allow_undefined: bool = False,
) -> Matrix:
    span = arithmetic.span
    arrays = tuple(value for value in operands if isinstance(value, MATRIX_TYPES))
    shape = arrays[0].shape
    if any(array.shape != shape for array in arrays):
        shapes = ", ".join(f"{array.rows}×{array.cols}" for array in arrays)
        raise EngineError(Diagnostic("matrix_dimension_mismatch", f"Формы массивов не совпадают: {shapes}", span))
    rows, cols = shape
    budget = arithmetic.budget
    # Each output cell takes a dispatch and a metadata entry, besides its scalar operations.
    budget.require(span, 2 * rows * cols)
    def cells():
        for index in range(rows * cols):
            row, col = divmod(index, cols)
            try:
                budget.consume(span)
                arguments = tuple(
                    arithmetic.cell(value, row, col) if isinstance(value, MATRIX_TYPES) else value
                    for value in operands
                )
                yield operation(*arguments)
            except EngineError as error:
                if allow_undefined and isinstance(error, LocalMathError):
                    yield error.undefined if error.undefined is not None else UNDEFINED
                    continue
                origin = context.get(ORIGIN_NAME)
                if not isinstance(origin, ScalarValue):
                    raise
                offset = int(origin.number)
                if rows == 1 or cols == 1:
                    position = f"элемент {row + col + offset}"
                else:
                    position = f"строка {row + offset}, столбец {col + offset}"
                raise EngineError(replace(error.diagnostic, message=f"{position}: {error.diagnostic.message}")) from error
    return collect_cells(rows, cols, cells(), arithmetic)

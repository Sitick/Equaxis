"""Additional scalar/vector operations; existing matrix algorithms are untouched."""

from dataclasses import replace

from .context import MatrixValue, QuantityMatrixValue, QuantityValue
from .diagnostics import EngineError
from .numerics import calculate_number
from .elementwise import collect_cells
from .quantity_arithmetic import QuantityArithmetic, numeric_number, source_digits
from .quantity_matrix_arithmetic import QuantityMatrixArithmetic
from .scalar_value import with_source_precision
from .undefined import UndefinedValue


_MATRICES = (MatrixValue, QuantityMatrixValue)


def scalar_vector_operation(operator, left, right, settings, budget, span):
    left_matrix, right_matrix = isinstance(left, _MATRICES), isinstance(right, _MATRICES)
    if left_matrix == right_matrix:
        return None
    if operator not in ('+', '-') and not (operator == '/' and right_matrix):
        return None
    vector = left if left_matrix else right
    if len(vector.matrix) <= 1 or vector.rows != 1 and vector.cols != 1:
        return None
    budget.require(span, 2 * len(vector.matrix))
    matrices = QuantityMatrixArithmetic(budget, settings, span)
    scalars = QuantityArithmetic(budget, settings, span)
    values = []
    for index in range(len(vector.matrix)):
        row, col = divmod(index, vector.cols)
        cell = matrices.cell(vector, row, col)
        a, b = (cell, right) if left_matrix else (left, cell)
        try:
            budget.consume(span)
            if isinstance(a, (QuantityValue, UndefinedValue)) or isinstance(b, (QuantityValue, UndefinedValue)):
                result = scalars.binary(operator, a, b)
            else:
                number = calculate_number(operator, numeric_number(a), numeric_number(b), budget.limits, span, settings.precision)
                result = with_source_precision(number, source_digits((a,b)), settings, budget.limits)
            values.append(result)
        except EngineError as error:
            raise EngineError(replace(error.diagnostic,
                message=error.diagnostic.message + f' (элемент {row + 1}, {col + 1})')) from error
    return collect_cells(vector.rows, vector.cols, values, matrices)

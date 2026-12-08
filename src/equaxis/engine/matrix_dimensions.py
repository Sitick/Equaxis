"""Factor linear entry dimensions into the dimensions of rows and columns."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import TypeAlias

from equaxis.units import Dimension

from .ast import Span
from .context import Matrix, MatrixValue
from .diagnostics import Diagnostic, EngineError
from .limits import EvaluationBudget


Exponents: TypeAlias = tuple[Fraction, ...]
_ZERO: Exponents = (Fraction(0),) * 7


def _subtract(left: Exponents, right: Exponents) -> Exponents:
    return tuple(a - b for a, b in zip(left, right, strict=True))


def _sum_vectors(factors: tuple[Exponents, ...]) -> Exponents:
    return tuple(sum(axis, Fraction(0)) for axis in zip(*factors, strict=True))


def _exponents(matrix: Matrix, row: int, column: int) -> Exponents:
    if isinstance(matrix, MatrixValue):
        return _ZERO
    return matrix.cell_unit(row * matrix.cols + column).dimension.exponents


@dataclass(frozen=True, slots=True)
class DimensionFactors:
    rows: tuple[Exponents, ...]
    columns: tuple[Exponents, ...]

    @classmethod
    def from_matrix(cls, matrix: Matrix, budget: EvaluationBudget, span: Span | None) -> "DimensionFactors":
        budget.consume(span, matrix.rows + matrix.cols)
        rows = tuple(_exponents(matrix, row, 0) for row in range(matrix.rows))
        columns = tuple(_subtract(rows[0], _exponents(matrix, 0, col)) for col in range(matrix.cols))
        if not isinstance(matrix, MatrixValue) and matrix.homogeneous_dimension is None:
            budget.consume(span, len(matrix.matrix))
            # First row and column determine all factors, including those of zero entries.
            for row in range(1, matrix.rows):
                for col in range(1, matrix.cols):
                    if _subtract(rows[row], columns[col]) != _exponents(matrix, row, col):
                        raise EngineError(Diagnostic(
                            "unfactorable_matrix_dimensions",
                            f"Размерности матрицы не факторизуются по строкам и столбцам. Ячейка ({row + 1}, {col + 1})",
                            span,
                        ))
        return cls(rows, columns)

    def determinant(self, budget: EvaluationBudget, span: Span | None) -> Dimension:
        budget.consume(span, len(self.rows) + len(self.columns))
        return _checked(_subtract(_sum_vectors(self.rows), _sum_vectors(self.columns)), span)

    def inverse(self, budget: EvaluationBudget, span: Span | None) -> Iterable[Dimension]:
        budget.consume(span, len(self.rows) * len(self.columns))
        return (_checked(_subtract(col, row), span) for col in self.columns for row in self.rows)

    def solve(self, rhs: Matrix, budget: EvaluationBudget, span: Span | None) -> Iterable[Dimension]:
        budget.consume(span, len(rhs.matrix) + len(self.columns) * rhs.cols)
        # Each right-hand side can have its own common dimension multiplier.
        shifts = tuple(_subtract(self.rows[0], _exponents(rhs, 0, col)) for col in range(rhs.cols))
        for row in range(1, rhs.rows):
            for col, shift in enumerate(shifts):
                if _subtract(self.rows[row], shift) != _exponents(rhs, row, col):
                    raise EngineError(Diagnostic(
                        "incompatible_dimensions",
                        f"Несовместимая размерность правой части в ячейке ({row + 1}, {col + 1})",
                        span,
                    ))
        return (_checked(_subtract(column, shift), span) for column in self.columns for shift in shifts)


def _checked(exponents: Exponents, span: Span | None) -> Dimension:
    # Gauge factors are internal differences. Apply physical exponent limits to their invariant results.
    try:
        return Dimension(exponents)
    except EngineError as error:
        raise EngineError(replace(error.diagnostic, span=span)) from error

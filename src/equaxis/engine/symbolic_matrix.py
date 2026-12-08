"""Immutable dimensionless matrices confined to terminal symbolic evaluation."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

import sympy as sp

from .matrix_arithmetic import MatrixArithmetic
from .undefined import UndefinedValue

if TYPE_CHECKING:
    from .symbolic import SymbolicValue


@dataclass(frozen=True)
class SymbolicMatrix:
    rows: int
    cols: int
    cells: tuple["SymbolicValue | UndefinedValue", ...]
    formal: bool = False

    @property
    def shape(self) -> tuple[int, int]:
        return self.rows, self.cols

    @property
    def approximate(self) -> bool:
        return any(cell.approximate for cell in self.cells if not isinstance(cell, UndefinedValue))

    @property
    def transformed(self) -> bool:
        return any(cell.transformed for cell in self.cells if not isinstance(cell, UndefinedValue))


class SymbolicMatrixArithmetic(MatrixArithmetic):
    """Reuse the bounded shape, product and power algorithms with exact scalar operations."""

    def __init__(self, budget, span, scalar, validate, check_domain, cell_diagnostic):
        super().__init__(budget, span, precision=15)
        self._operate = scalar
        self._validate = validate
        self._check_domain = check_domain
        self._cell_diagnostic = cell_diagnostic

    def _build(self, rows, cols, elements, *, cost=None):
        iterator = iter(elements)

        def cells():
            for index in range(rows * cols):
                with self._cell_diagnostic((rows, cols), index):
                    cell = next(iterator)
                yield cell

        return super()._build(rows, cols, cells(), cost=cost)

    def _scalar(self, op, left, right):
        self.budget.consume(self.span)
        return self._operate(op, left, right)

    def _conjugate_number(self, value):
        self.budget.consume(self.span)
        return self._validate(sp.conjugate(value))

    def determinant(self, matrix):
        self._square(matrix)
        # Berkowitz uses no symbolic pivot divisions. Its worst-case work is quartic.
        self.budget.consume(self.span, matrix.rows**4)
        return self._validate(matrix.det(method="berkowitz"))

    def inverse(self, matrix):
        self._square(matrix)
        determinant = self.determinant(matrix)
        if determinant.is_zero is True or determinant.equals(0) is True:
            self._fail("singular_matrix", "Вырожденная матрица не имеет обратной")
        self._check_domain(determinant)
        self.budget.consume(self.span, matrix.rows**4)
        try:
            # Keep stored Float operands out of the exact rational domain.
            inverse = matrix.inv(method="GE" if matrix.has(sp.Float) else "DM")
        except sp.matrices.exceptions.NonInvertibleMatrixError:
            self._fail("singular_matrix", "Вырожденная матрица не имеет обратной")
        return self._build(*matrix.shape, map(self._validate, inverse))

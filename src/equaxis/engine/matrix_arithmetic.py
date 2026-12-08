"""Bounded arithmetic on validated immutable matrices."""

from collections.abc import Iterable
from typing import NoReturn

import sympy as sp

from .ast import Span
from .diagnostics import Diagnostic, EngineError
from .limits import EvaluationBudget, check_matrix_size, check_number
from .numerics import calculate_number, compare_numbers, retain_float, stored_number


def matrix_index(value: object, size: int, origin: int, span: Span | None) -> int:
    if not isinstance(value, sp.Integer):
        raise EngineError(Diagnostic("invalid_matrix_index", "Индекс должен быть точным целым числом", span))
    if not origin <= value < origin + size:
        raise EngineError(Diagnostic(
            "matrix_index_out_of_bounds", f"Допустимые индексы: от {origin} до {origin + size - 1}", span,
        ))
    return int(value) - origin


class MatrixArithmetic:
    def __init__(self, budget: EvaluationBudget, span: Span | None, precision: int) -> None:
        self.budget = budget
        self.span = span
        self.precision = precision

    def _fail(self, code: str, message: str) -> NoReturn:
        raise EngineError(Diagnostic(code, message, self.span))

    def _scalar(self, op: str, left: sp.Expr, right: sp.Expr) -> sp.Expr:
        self.budget.consume(self.span)
        return calculate_number(op, left, right, self.budget.limits, self.span, self.precision,
                                preserve_float=self.budget.preserve_float)

    def _build(
        self, rows: int, cols: int, elements: Iterable[sp.Expr], *, cost: int | None = None,
    ) -> sp.ImmutableMatrix:
        check_matrix_size(rows, cols, self.budget.limits, self.span)
        if cost is None:
            self.budget.consume(self.span, rows * cols)
        else:
            self.budget.require(self.span, cost)
        return sp.ImmutableMatrix(rows, cols, list(elements))

    def _dimensions(self, rows: sp.Expr, cols: sp.Expr) -> tuple[int, int]:
        if not all(isinstance(n, sp.Integer) and n > 0 for n in (rows, cols)):
            self._fail("invalid_matrix_shape", "Размеры матрицы должны быть точными положительными целыми")
        m, n = int(rows), int(cols)
        check_matrix_size(m, n, self.budget.limits, self.span)
        return m, n

    def zeros(self, rows: sp.Expr, cols: sp.Expr) -> sp.ImmutableMatrix:
        return self.fill(rows, cols, sp.S.Zero)

    def ones(self, rows: sp.Expr, cols: sp.Expr) -> sp.ImmutableMatrix:
        return self.fill(rows, cols, sp.S.One)

    def fill(self, rows: sp.Expr, cols: sp.Expr, value: sp.Expr) -> sp.ImmutableMatrix:
        m, n = self._dimensions(rows, cols)
        return self._build(m, n, (value for _ in range(m * n)))

    def identity(self, size: sp.Expr) -> sp.ImmutableMatrix:
        n, _ = self._dimensions(size, size)
        self.budget.consume(self.span, n * n)
        return sp.ImmutableMatrix.eye(n)

    def length(self, vector: sp.ImmutableMatrix) -> int:
        if vector.rows != 1 and vector.cols != 1:
            self._fail("invalid_vector_shape", "Ожидается вектор-строка или вектор-столбец")
        return len(vector)

    def diag(self, vector: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        n = self.length(vector)
        return self._build(n, n, (vector[r] if r == c else sp.S.Zero for r in range(n) for c in range(n)))

    def transpose(self, matrix: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        cells = (matrix[r, c] for c in range(matrix.cols) for r in range(matrix.rows))
        return self._build(matrix.cols, matrix.rows, cells)

    def reshape(self, matrix: sp.ImmutableMatrix, rows: sp.Expr, cols: sp.Expr) -> sp.ImmutableMatrix:
        rows, cols = self._dimensions(rows, cols)
        if rows * cols != len(matrix):
            self._fail("matrix_dimension_mismatch", "Новая форма должна сохранять число элементов")
        return self._build(rows, cols, matrix)

    def _conjugate_number(self, value: sp.Expr) -> sp.Expr:
        self.budget.consume(self.span)
        result = sp.conjugate(value)
        check_number(result, self.budget.limits, self.span)
        return result

    def conjugate(self, matrix: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        return self._build(*matrix.shape, map(self._conjugate_number, matrix), cost=len(matrix))

    def adjoint(self, matrix: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        cells = (self._conjugate_number(matrix[r, c]) for c in range(matrix.cols) for r in range(matrix.rows))
        return self._build(matrix.cols, matrix.rows, cells, cost=len(matrix))

    def row(
        self, matrix: sp.ImmutableMatrix, index: object, *, origin: int, index_spans: tuple[Span | None, ...],
    ) -> sp.ImmutableMatrix:
        r = matrix_index(index, matrix.rows, origin, index_spans[0])
        return self._build(1, matrix.cols, (matrix[r, c] for c in range(matrix.cols)))

    def col(
        self, matrix: sp.ImmutableMatrix, index: object, *, origin: int, index_spans: tuple[Span | None, ...],
    ) -> sp.ImmutableMatrix:
        c = matrix_index(index, matrix.cols, origin, index_spans[0])
        return self._build(matrix.rows, 1, (matrix[r, c] for r in range(matrix.rows)))

    def submatrix(
        self, matrix: sp.ImmutableMatrix, r1: object, r2: object, c1: object, c2: object, *,
        origin: int, index_spans: tuple[Span | None, ...],
    ) -> sp.ImmutableMatrix:
        top, bottom, left, right = (
            matrix_index(value, size, origin, span)
            for value, size, span in zip(
                (r1, r2, c1, c2), (matrix.rows, matrix.rows, matrix.cols, matrix.cols), index_spans, strict=True,
            )
        )
        if bottom < top or right < left:
            end_span = index_spans[1] if bottom < top else index_spans[3]
            raise EngineError(Diagnostic(
                "invalid_matrix_index", "Конечный индекс области должен быть не меньше начального", end_span,
            ))
        cells = (matrix[r, c] for r in range(top, bottom + 1) for c in range(left, right + 1))
        return self._build(bottom - top + 1, right - left + 1, cells)

    def augment(self, left: sp.ImmutableMatrix, right: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        if left.rows != right.rows:
            self._fail("matrix_dimension_mismatch", "Для augment требуется одинаковое число строк")
        cells = (matrix[r, c] for r in range(left.rows) for matrix in (left, right) for c in range(matrix.cols))
        return self._build(left.rows, left.cols + right.cols, cells)

    def stack(self, top: sp.ImmutableMatrix, bottom: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        if top.cols != bottom.cols:
            self._fail("matrix_dimension_mismatch", "Для stack требуется одинаковое число столбцов")
        return self._build(top.rows + bottom.rows, top.cols, (cell for matrix in (top, bottom) for cell in matrix))

    def _sum(self, terms: Iterable[sp.Expr]) -> sp.Expr:
        values = iter(terms)
        total = next(values)
        for value in values:
            total = self._scalar("+", total, value)
        return total

    def dot(self, left: sp.ImmutableMatrix, right: sp.ImmutableMatrix) -> sp.Expr:
        n = self.length(left)
        if n != self.length(right):
            self._fail("matrix_dimension_mismatch", "Для dot требуется одинаковая длина векторов")
        self.budget.require(self.span, 3 * n - 1)
        return self._sum(self._scalar("*", self._conjugate_number(a), b) for a, b in zip(left, right, strict=True))

    def cross(self, left: sp.ImmutableMatrix, right: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        if self.length(left) != 3 or self.length(right) != 3:
            self._fail("invalid_vector_shape", "Для cross требуются векторы длины 3")
        cells = (
            self._scalar("-", self._scalar("*", left[j], right[k]), self._scalar("*", left[k], right[j]))
            for j, k in ((1, 2), (2, 0), (0, 1))
        )
        return self._build(3, 1, cells, cost=9)

    def norm(self, vector: sp.ImmutableMatrix) -> sp.Expr:
        self.length(vector)
        return self.norm_fro(vector)

    def norm_fro(self, matrix: sp.ImmutableMatrix) -> sp.Expr:
        self.budget.require(self.span, 3 * len(matrix))
        squares = (self._scalar("*", value, self._conjugate_number(value)) for value in matrix)
        return self._scalar("^", self._sum(squares), sp.S.Half)

    def negate(self, matrix: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        cells = (self._scalar("-", sp.S.Zero, value) for value in matrix)
        return self._build(*matrix.shape, cells, cost=len(matrix))

    def binary(
        self, op: str, left: sp.Expr | sp.ImmutableMatrix, right: sp.Expr | sp.ImmutableMatrix,
    ) -> sp.ImmutableMatrix:
        if isinstance(left, sp.ImmutableMatrix):
            if isinstance(right, sp.ImmutableMatrix):
                if op == "*":
                    return self.multiply(left, right)
                if op in ("+", "-"):
                    return self._elementwise(op, left, right)
            elif op == "^":
                return self._power(left, right)
            elif op in ("*", "/"):
                if op == "/" and right.is_zero is True:
                    self._fail("division_by_zero", "Деление на ноль")
                cells = (self._scalar(op, value, right) for value in left)
                return self._build(*left.shape, cells, cost=len(left))
        elif isinstance(right, sp.ImmutableMatrix) and op == "*":
            cells = (self._scalar("*", left, value) for value in right)
            return self._build(*right.shape, cells, cost=len(right))
        self._fail("invalid_argument_type", f"Операция {op} не поддерживает такое сочетание скаляров и матриц")

    def _elementwise(
        self, op: str, left: sp.ImmutableMatrix, right: sp.ImmutableMatrix,
    ) -> sp.ImmutableMatrix:
        if left.shape != right.shape:
            self._fail("matrix_dimension_mismatch", f"{op}: размеры матриц {left.shape} и {right.shape} различаются")
        scalar_op = "*" if op == "hadamard" else op
        cells = (self._scalar(scalar_op, a, b) for a, b in zip(left, right, strict=True))
        return self._build(*left.shape, cells, cost=len(left))

    def hadamard(self, left: sp.ImmutableMatrix, right: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        return self._elementwise("hadamard", left, right)

    def multiply(self, left: sp.ImmutableMatrix, right: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        if left.cols != right.rows:
            self._fail(
                "matrix_dimension_mismatch", f"Нельзя умножить матрицы размеров {left.shape} и {right.shape}",
            )

        def cell(row: int, col: int) -> sp.Expr:
            value = self._scalar("*", left[row, 0], right[0, col])
            for k in range(1, left.cols):
                product = self._scalar("*", left[row, k], right[k, col])
                value = self._scalar("+", value, product)
            return value

        cells = (cell(row, col) for row in range(left.rows) for col in range(right.cols))
        cost = left.rows * right.cols * (2 * left.cols - 1)
        return self._build(left.rows, right.cols, cells, cost=cost)

    def _power(self, base: sp.ImmutableMatrix, exponent: sp.Expr) -> sp.ImmutableMatrix:
        if base.rows != base.cols:
            self._fail("matrix_not_square", "Для возведения в степень требуется квадратная матрица")
        if not isinstance(exponent, sp.Integer):
            self._fail("invalid_argument_value", "Показатель матричной степени должен быть точным целым числом")
        power = int(exponent)
        if power == 0:
            return self.identity(sp.Integer(base.rows))

        remaining = abs(power)
        multiplications = remaining.bit_length() + remaining.bit_count() - 2
        self.budget.require(self.span, multiplications * len(base) * (2 * base.cols - 1))
        if power < 0:
            base = self.inverse(base)
        result = None
        while remaining:
            if remaining & 1:
                result = base if result is None else self.multiply(result, base)
            remaining >>= 1
            if remaining:
                base = self.multiply(base, base)
        assert result is not None
        return result

    def _square(self, matrix: sp.ImmutableMatrix) -> None:
        if matrix.rows != matrix.cols:
            self._fail("matrix_not_square", "Требуется квадратная матрица")

    def trace(self, matrix: sp.ImmutableMatrix) -> sp.Expr:
        self._square(matrix)
        self.budget.require(self.span, matrix.rows - 1)
        return self._sum(matrix[k, k] for k in range(matrix.rows))

    def determinant(self, matrix: sp.ImmutableMatrix) -> sp.Expr:
        self._square(matrix)
        self.budget.consume(self.span, len(matrix))
        pivots = self._eliminate(matrix.tolist(), matrix.cols, matrix.has(sp.Float))
        if len(pivots) < matrix.rows:
            if self.budget.preserve_float and matrix.has(sp.Float):
                return retain_float(sp.S.Zero, tuple(matrix))
            return sp.S.Zero
        result = sp.S.One
        for value, swapped in pivots:
            result = self._scalar("*", -result if swapped else result, value)
        return result

    def rank(self, matrix: sp.ImmutableMatrix) -> sp.Integer:
        self.budget.consume(self.span, len(matrix))
        rows = matrix.tolist()
        if matrix.has(sp.Float):
            self.budget.consume(self.span, len(matrix))
            # Rank is computed on stored values, without rounding during elimination.
            for row in rows:
                for col, value in enumerate(row):
                    exact = stored_number(value)
                    check_number(exact, self.budget.limits, self.span)
                    row[col] = exact
        return sp.Integer(len(self._eliminate(rows, matrix.cols, False, allow_missing=True)))

    def inverse(self, matrix: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        self._square(matrix)
        return self._solve(matrix, None)

    def solve(self, matrix: sp.ImmutableMatrix, rhs: sp.ImmutableMatrix) -> sp.ImmutableMatrix:
        self._square(matrix)
        if matrix.rows != rhs.rows:
            self._fail("matrix_dimension_mismatch", "Для lsolve требуется одинаковое число строк A и B")
        return self._solve(matrix, rhs)

    def _solve(self, matrix: sp.ImmutableMatrix, rhs: sp.ImmutableMatrix | None) -> sp.ImmutableMatrix:
        size = matrix.rows
        width = size if rhs is None else rhs.cols
        check_matrix_size(size, width, self.budget.limits, self.span)
        self.budget.consume(self.span, len(matrix) + size * width)
        rows = matrix.tolist()
        if rhs is None:
            for r, row in enumerate(rows):
                row.extend(sp.S.One if r == c else sp.S.Zero for c in range(size))
        else:
            for row, extra in zip(rows, rhs.tolist(), strict=True):
                row.extend(extra)
        code = "undecidable_matrix_inverse" if rhs is None else "undecidable_matrix_elimination"
        if len(self._eliminate(rows, size, matrix.has(sp.Float), reduced=True, undecidable_code=code)) < size:
            message = "Вырожденная матрица не имеет обратной" if rhs is None else "У системы нет единственного решения"
            self._fail("singular_matrix", message)
        self.budget.consume(self.span, size * width)
        return sp.ImmutableMatrix(size, width, [value for row in rows for value in row[size:]])

    def _eliminate(
        self, rows: list[list[sp.Expr]], width: int, approximate: bool, *, reduced: bool = False, allow_missing: bool = False,
        undecidable_code: str = "undecidable_matrix_elimination",
    ) -> list[tuple[sp.Expr, bool]]:
        pivots = []
        for col in range(width):
            first = len(pivots)
            if first == len(rows):
                break
            pivot = self._pivot(rows, first, col, approximate, undecidable_code)
            if pivot is None:
                if not allow_missing:
                    break
                continue
            rows[first], rows[pivot] = rows[pivot], rows[first]
            pivot_row = rows[first]
            pivot_value = pivot_row[col]
            pivots.append((pivot_value, first != pivot))
            if reduced and pivot_value != sp.S.One:
                pivot_row[col:] = [self._scalar("/", value, pivot_value) for value in pivot_row[col:]]
            for r in range(0 if reduced else first + 1, len(rows)):
                if r == first:
                    continue
                self.budget.consume(self.span)
                row = rows[r]
                factor = row[col]
                if factor.is_zero is True:
                    continue
                if not reduced:
                    factor = self._scalar("/", factor, pivot_value)
                for j in range(col + 1, len(row)):
                    row[j] = self._scalar("-", row[j], self._scalar("*", factor, pivot_row[j]))
                row[col] = sp.S.Zero
        return pivots

    def _pivot(
        self, rows: list[list[sp.Expr]], start: int, col: int, approximate: bool, undecidable_code: str,
    ) -> int | None:
        uncertain = False
        selected = None
        magnitude = sp.S.Zero
        for row in range(start, len(rows)):
            self.budget.consume(self.span)
            candidate = rows[row][col]
            zero = candidate.is_zero
            if zero is False:
                if not approximate:
                    return row
                # Partial pivoting avoids dividing through a tiny leading entry.
                self.budget.consume(self.span)
                absolute = sp.Abs(candidate)
                check_number(absolute, self.budget.limits, self.span)
                if selected is None or self._greater_magnitude(absolute, magnitude, undecidable_code):
                    selected, magnitude = row, absolute
            uncertain |= zero is None
        if selected is not None:
            return selected
        if uncertain:
            self._fail(undecidable_code, "Не удалось подтвердить ненулевой ведущий элемент")
        return None

    def _greater_magnitude(self, left: sp.Expr, right: sp.Expr, code: str) -> bool:
        try:
            return compare_numbers(">", left, right, self.span, self.precision)
        except EngineError as error:
            if error.diagnostic.code in ("undecidable_comparison", "unordered_comparison"):
                raise EngineError(Diagnostic(code, "Не удалось сравнить модули ведущих элементов", self.span)) from error
            raise

    def equal(self, left: sp.ImmutableMatrix, right: sp.ImmutableMatrix) -> bool:
        if left.shape != right.shape:
            return False
        for a, b in zip(left, right, strict=True):
            self.budget.consume(self.span)
            if not compare_numbers("==", a, b, self.span, self.precision):
                return False
        return True

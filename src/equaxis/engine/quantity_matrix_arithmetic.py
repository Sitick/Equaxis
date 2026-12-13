"""Dimension checks around the existing numerical matrix algorithms."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import NoReturn, TypeAlias

import sympy as sp

from equaxis.units import DIMENSIONLESS, Dimension, QuantityValue, UnitKind
from equaxis.units.values import Unit

from .ast import Span
from .context import Matrix, MatrixCellUnit, MatrixValue, QuantityMatrixValue, SCALAR_CELL, require_defined
from .diagnostics import Diagnostic, EngineError
from .functions import BuiltinFunction, MatrixBuiltinFunction
from .limits import EvaluationBudget, check_matrix_size
from .matrix_arithmetic import MatrixArithmetic, matrix_index
from .matrix_dimensions import DimensionFactors
from .quantity_arithmetic import Numeric, numeric_number, source_digits
from .scalar_value import minimum_source_digits, with_source_precision
from .settings import CalculationSettings
from .undefined import UNDEFINED, UndefinedValue


MatrixMetadata: TypeAlias = MatrixCellUnit | tuple[MatrixCellUnit, ...]
Operand: TypeAlias = Matrix | Numeric
MATRIX_TYPES = (MatrixValue, QuantityMatrixValue)
_SUBMATRICES = frozenset({"row", "col", "submatrix"})
_PRESERVE = frozenset({"transpose", "reshape", "adjoint", "conjugate", "diag", *_SUBMATRICES})
_STRUCTURAL = _PRESERVE | {"augment", "stack", "rows", "cols", "size", "length"}


def cell_unit(matrix: Matrix, index: int) -> MatrixCellUnit:
    if isinstance(matrix, QuantityMatrixValue):
        return matrix.cell_unit(index)
    digits = matrix.cell_digits(index)
    return SCALAR_CELL if digits is None else MatrixCellUnit(significant_digits=digits)


def homogeneous_dimension(matrix: Matrix) -> Dimension | None:
    return matrix.homogeneous_dimension if isinstance(matrix, QuantityMatrixValue) else DIMENSIONLESS


def homogeneous_kind(matrix: Matrix) -> UnitKind | None:
    return matrix.homogeneous_kind if isinstance(matrix, QuantityMatrixValue) else UnitKind.LINEAR


def _raw(value: Operand) -> sp.Expr | sp.ImmutableMatrix:
    if isinstance(value, MATRIX_TYPES):
        return value.matrix
    return numeric_number(value)


def _digits(*values: int | None) -> int | None:
    return minimum_source_digits(values)


def _cells(matrix: Matrix) -> MatrixMetadata:
    if isinstance(matrix, QuantityMatrixValue):
        return matrix.metadata
    if matrix.cell_significant_digits is None:
        return SCALAR_CELL
    return tuple(cell_unit(matrix, index) for index in range(len(matrix.matrix)))


@dataclass(frozen=True)
class QuantityMatrixArithmetic:
    budget: EvaluationBudget
    settings: CalculationSettings
    span: Span | None

    @property
    def numeric(self) -> MatrixArithmetic:
        return MatrixArithmetic(self.budget, self.span, self.settings.precision)

    def fail(self, code: str, message: str) -> NoReturn:
        raise EngineError(Diagnostic(code, message, self.span))

    def scalar_metadata(self, value: Numeric) -> MatrixCellUnit:
        if isinstance(value, (QuantityValue, UndefinedValue)) and value.kind not in (UnitKind.LINEAR, UnitKind.ANGLE):
            self.fail("unsupported_quantity_matrix_kind", "Матрица требует линейных или угловых величин")
        if isinstance(value, UndefinedValue) and value.dimension is not None:
            return MatrixCellUnit(value.dimension, value.preferred_unit, kind=value.kind)
        if not isinstance(value, QuantityValue):
            digits = source_digits((value,))
            return SCALAR_CELL if digits is None else MatrixCellUnit(significant_digits=digits)
        return MatrixCellUnit(value.dimension, value.preferred_unit, value.significant_digits, value.kind)

    def from_elements(
        self, rows: int, cols: int, values: list[sp.Expr], metadata: list[MatrixCellUnit],
        *, missing: frozenset[int] = frozenset(), unknown: frozenset[int] = frozenset(),
    ) -> Matrix:
        check_matrix_size(rows, cols, self.budget.limits, self.span)
        self.budget.require(self.span, rows * cols)
        if unknown:
            known = {cell.signature for index, cell in enumerate(metadata) if index not in unknown}
            if len(known) == 1:
                sample = next(cell for index, cell in enumerate(metadata) if index not in unknown)
                for index in unknown:
                    metadata[index] = replace(sample, significant_digits=None)
                unknown = frozenset()
        return self.build(sp.ImmutableMatrix(rows, cols, values), tuple(metadata), missing, unknown)

    def build(self, numbers: sp.ImmutableMatrix, metadata: MatrixMetadata,
              missing=frozenset(), unknown=frozenset()) -> Matrix:
        if isinstance(metadata, MatrixCellUnit):
            scalar = metadata.signature == SCALAR_CELL.signature
        else:
            self.budget.consume(self.span, len(metadata))
            scalar = all(cell.signature == SCALAR_CELL.signature for cell in metadata)
        digits = None
        if scalar:
            if isinstance(metadata, tuple):
                digits = tuple(cell.significant_digits for cell in metadata)
            elif metadata.significant_digits is not None:
                digits = (metadata.significant_digits,) * len(numbers)
        numeric = MatrixValue(
            numbers, settings=self.settings, limits=self.budget.limits, cell_significant_digits=digits,
            undefined_indices=missing,
            unknown_dimension_indices=unknown,
        )
        if scalar:
            return numeric
        try:
            return QuantityMatrixValue(numeric, metadata)
        except EngineError as error:
            raise EngineError(replace(error.diagnostic, span=self.span)) from error

    def scalar_result(self, value: sp.Expr, cell: MatrixCellUnit) -> Numeric:
        approximate = value.has(sp.Float)
        if cell.signature == SCALAR_CELL.signature:
            return with_source_precision(value, cell.significant_digits, self.settings, self.budget.limits,
                                         explicit_approximation=approximate)
        return QuantityValue(
            value, cell.dimension, preferred_unit=cell.preferred_unit, significant_digits=cell.significant_digits, kind=cell.kind,
            settings=self.settings, limits=self.budget.limits, explicit_approximation=approximate,
        )

    def cell(self, matrix: Matrix, row: int, col: int) -> Numeric:
        index = row * matrix.cols + col
        cell = cell_unit(matrix, index)
        if index in matrix.undefined_indices:
            return UNDEFINED if index in matrix.unknown_dimension_indices else UndefinedValue(cell.dimension, cell.preferred_unit, cell.kind)
        return self.scalar_result(matrix.matrix[row, col], cell)

    def _changed(
        self, operator: str, left: Dimension, right: Dimension | int,
    ) -> Dimension:
        self.budget.consume(self.span)
        try:
            if isinstance(right, int):
                return left**right
            return left * right if operator == "*" else left / right
        except EngineError as error:
            raise EngineError(replace(error.diagnostic, span=self.span)) from error

    def _same_dimension(self, left: Dimension, right: Dimension, message: str) -> None:
        self.budget.consume(self.span)
        if left != right:
            self.fail("incompatible_dimensions", message)

    def _homogeneous(self, matrix: Matrix, name: str) -> Dimension:
        dimension = homogeneous_dimension(matrix)
        if dimension is None:
            self.fail("incompatible_dimensions", f"{name}: требуется общая размерность элементов")
        return dimension

    def _same_shape(self, left: Matrix, right: Matrix, name: str) -> None:
        if left.shape != right.shape:
            self.fail("matrix_dimension_mismatch", f"{name}: размеры матриц {left.shape} и {right.shape} различаются")

    def attach(self, matrix: Matrix, unit: Unit) -> Matrix:
        if isinstance(matrix, QuantityMatrixValue):
            self.fail("invalid_unit_attachment", "Единица уже задана. Для преобразования используйте to()")
        if unit.kind not in (UnitKind.LINEAR, UnitKind.ANGLE):
            self.fail("unsupported_quantity_matrix_kind", "Матрица требует линейную или угловую единицу")
        metadata = MatrixCellUnit(unit.dimension, unit, kind=unit.kind)
        numbers = self.numeric.binary("*", matrix.matrix, unit.scale)
        if matrix.cell_significant_digits is not None:
            return self.build(numbers, tuple(
                replace(metadata, significant_digits=digits) for digits in matrix.cell_significant_digits
            ), matrix.undefined_indices)
        return self.build(numbers, metadata, matrix.undefined_indices)

    def convert(self, matrix: QuantityMatrixValue, unit: Unit) -> QuantityMatrixValue:
        if unit.kind not in (UnitKind.LINEAR, UnitKind.ANGLE):
            self.fail("unsupported_quantity_matrix_kind", "Матрица требует линейную или угловую единицу")
        self._same_dimension(self._homogeneous(matrix, "to"), unit.dimension, "Несовместимая единица матрицы")
        if matrix.homogeneous_kind != unit.kind:
            self.fail("incompatible_quantity_kinds", "Единица матрицы имеет другой вид величины")
        if isinstance(matrix.metadata, MatrixCellUnit):
            metadata = replace(matrix.metadata, preferred_unit=unit)
        else:
            self.budget.consume(self.span, len(matrix.matrix))
            metadata = tuple(replace(cell, preferred_unit=unit) for cell in matrix.metadata)
        return QuantityMatrixValue(matrix.numeric, metadata)

    def assign(self, matrix: Matrix, row: int, col: int, value: Numeric) -> Matrix:
        metadata = self.scalar_metadata(value)
        offset = row * matrix.cols + col
        unknown = isinstance(value, UndefinedValue) and value.dimension is None
        if unknown:
            metadata = replace(cell_unit(matrix, offset), significant_digits=None)
        elif len(matrix.unknown_dimension_indices) < len(matrix.matrix) and (dimension := homogeneous_dimension(matrix)) is not None:
            self._same_dimension(
                dimension, metadata.dimension,
                f"Несовместимая размерность присваивания в ячейку ({row + 1}, {col + 1})",
            )
            if homogeneous_kind(matrix) != metadata.kind:
                self.fail("incompatible_quantity_kinds", "Присваиваемая ячейка имеет другой вид величины")
        self.budget.consume(self.span, len(matrix.matrix))
        numbers = list(matrix.matrix)
        numbers[offset] = sp.S.Zero if isinstance(value, UndefinedValue) else _raw(value)
        cells = [cell_unit(matrix, i) for i in range(len(numbers))]
        cells[offset] = metadata
        missing = matrix.undefined_indices | {offset} if isinstance(value, UndefinedValue) else matrix.undefined_indices - {offset}
        unknown_indices = matrix.unknown_dimension_indices - {offset}
        if unknown and offset in matrix.unknown_dimension_indices:
            unknown_indices |= {offset}
        return self.from_elements(*matrix.shape, numbers, cells, missing=missing, unknown=unknown_indices)

    def negate(self, matrix: Matrix) -> Matrix:
        return self.build(self.numeric.negate(matrix.matrix), _cells(matrix),
                          matrix.undefined_indices, matrix.unknown_dimension_indices)

    def equal(self, left: Matrix, right: Matrix) -> bool:
        require_defined(left, self.span)
        require_defined(right, self.span)
        if left.shape != right.shape:
            return False
        self._check_corresponding_dimensions(left, right)
        return self.numeric.equal(left.matrix, right.matrix)

    def binary(self, operator: str, left: Operand, right: Operand) -> Matrix:
        if isinstance(left, MATRIX_TYPES) and isinstance(right, MATRIX_TYPES):
            metadata = self._matrix_pair(operator, left, right)
        elif isinstance(left, MATRIX_TYPES) and operator == "^":
            self._require_linear_arrays(operator, left)
            exponent = numeric_number(right)
            if isinstance(right, QuantityValue) or not isinstance(exponent, sp.Integer):
                if isinstance(left, MatrixValue) and not isinstance(right, QuantityValue):
                    self.fail("invalid_argument_value", "Показатель матричной степени должен быть точным целым числом")
                self.fail("invalid_argument_type", "Степень матрицы должна быть точным безразмерным целым числом")
            metadata = self._power_metadata(left, exponent, source_digits((right,)))
        elif isinstance(left, MATRIX_TYPES) and not isinstance(right, MATRIX_TYPES) and operator in ("*", "/"):
            metadata = self._scale(operator, left, right)
        elif isinstance(right, MATRIX_TYPES) and not isinstance(left, MATRIX_TYPES) and operator == "*":
            metadata = self._scale(operator, right, left)
        else:
            self.fail("invalid_argument_type", f"Недопустимые аргументы матричной операции {operator}")
        require_defined(left, self.span)
        require_defined(right, self.span)
        numbers = self.numeric.binary(operator, _raw(left), _raw(right))
        return self.build(numbers, metadata)

    def _power_metadata(self, matrix: Matrix, power: sp.Integer, digits: int | None) -> MatrixMetadata:
        if matrix.rows != matrix.cols:
            self.fail("matrix_not_square", "Для возведения в степень требуется квадратная матрица")
        if power == 1:
            metadata = _cells(matrix)
        elif (dimension := homogeneous_dimension(matrix)) is not None:
            metadata = MatrixCellUnit(
                dimension if dimension.is_dimensionless else self._changed("^", dimension, int(power)),
                significant_digits=matrix.significant_digits if power else None,
            )
        elif power == -1:
            metadata = self._inverse_metadata(matrix)
        else:
            self.fail("unsupported_mixed_matrix_power", "Для смешанной матрицы поддерживаются только степени 1 и −1")
        if digits is None:
            return metadata
        if isinstance(metadata, MatrixCellUnit):
            return replace(metadata, significant_digits=_digits(metadata.significant_digits, digits))
        return tuple(replace(cell, significant_digits=_digits(cell.significant_digits, digits)) for cell in metadata)

    def _check_corresponding_dimensions(self, left: Matrix, right: Matrix) -> None:
        ld, rd = homogeneous_dimension(left), homogeneous_dimension(right)
        if ld is not None and rd is not None:
            self._same_dimension(ld, rd, "Размерности матриц должны совпадать")
            if homogeneous_kind(left) != homogeneous_kind(right):
                self.fail("incompatible_quantity_kinds", "Виды величин матриц должны совпадать")
            return
        self.budget.consume(self.span, len(left.matrix))
        for index in range(len(left.matrix)):
            if cell_unit(left, index).dimension != cell_unit(right, index).dimension:
                row, col = divmod(index, left.cols)
                self.fail("incompatible_dimensions", f"Несовместимые размерности ячейки ({row + 1}, {col + 1})")
            if cell_unit(left, index).kind != cell_unit(right, index).kind:
                self.fail("incompatible_quantity_kinds", "Виды соответствующих ячеек должны совпадать")

    def _matrix_pair(self, operator: str, left: Matrix, right: Matrix) -> MatrixMetadata:
        if operator in ("+", "-"):
            self._same_shape(left, right, operator)
            self._check_corresponding_dimensions(left, right)
            if isinstance(left, QuantityMatrixValue) and isinstance(left.metadata, MatrixCellUnit):
                if isinstance(right, QuantityMatrixValue) and isinstance(right.metadata, MatrixCellUnit):
                    return replace(left.metadata, significant_digits=_digits(left.significant_digits, right.significant_digits))
            self.budget.consume(self.span, len(left.matrix))
            return tuple(
                replace(cell_unit(left, i), significant_digits=_digits(
                    cell_unit(left, i).significant_digits, cell_unit(right, i).significant_digits,
                ))
                for i in range(len(left.matrix))
            )
        if operator in ("*", "hadamard"):
            self._require_linear_arrays(operator, left, right)
            if operator == "hadamard":
                self._same_shape(left, right, operator)
            elif left.cols != right.rows:
                self.fail("matrix_dimension_mismatch", f"Нельзя умножить матрицы размеров {left.shape} и {right.shape}")
            ld, rd = homogeneous_dimension(left), homogeneous_dimension(right)
            if ld is not None and rd is not None:
                if left.significant_digits is not None or right.significant_digits is not None:
                    dimension = self._changed("*", ld, rd)
                    if operator == "hadamard":
                        self.budget.consume(self.span, len(left.matrix))
                        return tuple(
                            MatrixCellUnit(dimension, significant_digits=_digits(
                                cell_unit(left, i).significant_digits, cell_unit(right, i).significant_digits,
                            )) for i in range(len(left.matrix))
                        )
                    return self._homogeneous_product(left, right, dimension)
                return MatrixCellUnit(
                    self._changed("*", ld, rd),
                )
            if operator == "hadamard":
                return tuple(self._product(cell_unit(left, i), cell_unit(right, i)) for i in range(len(left.matrix)))
            return self._multiplication_metadata(left, right)
        self.fail("invalid_argument_type", f"Недопустимая операция двух матриц: {operator}")

    def _homogeneous_product(self, left: Matrix, right: Matrix, dimension: Dimension) -> MatrixMetadata:
        check_matrix_size(left.rows, right.cols, self.budget.limits, self.span)
        self.budget.consume(self.span, len(left.matrix) + len(right.matrix))
        row_digits = [
            minimum_source_digits(cell_unit(left, row * left.cols + k).significant_digits for k in range(left.cols))
            for row in range(left.rows)
        ]
        col_digits = [
            minimum_source_digits(cell_unit(right, k * right.cols + col).significant_digits for k in range(right.rows))
            for col in range(right.cols)
        ]
        return tuple(
            MatrixCellUnit(dimension, significant_digits=_digits(row, col))
            for row in row_digits for col in col_digits
        )

    def _product(self, left: MatrixCellUnit, right: MatrixCellUnit) -> MatrixCellUnit:
        return MatrixCellUnit(
            self._changed("*", left.dimension, right.dimension), significant_digits=_digits(
                left.significant_digits, right.significant_digits,
            ),
        )

    def _sum_products(self, left: Matrix, right: Matrix, pairs: Iterable[tuple[int, int]], label: str) -> MatrixCellUnit:
        terms = (self._product(cell_unit(left, i), cell_unit(right, j)) for i, j in pairs)
        first = next(terms)
        digits = first.significant_digits
        for index, term in enumerate(terms, 2):
            self._same_dimension(
                first.dimension, term.dimension, f"{label}: несовместимы размерности слагаемых 1 и {index}",
            )
            digits = _digits(digits, term.significant_digits)
        return replace(first, significant_digits=digits)

    def _multiplication_metadata(self, left: Matrix, right: Matrix) -> tuple[MatrixCellUnit, ...]:
        check_matrix_size(left.rows, right.cols, self.budget.limits, self.span)
        self.budget.require(self.span, left.rows * right.cols * (2 * left.cols - 1))
        return tuple(
            self._sum_products(
                left, right, ((r * left.cols + k, k * right.cols + c) for k in range(left.cols)),
                f"Произведение, ячейка ({r + 1}, {c + 1})",
            )
            for r in range(left.rows) for c in range(right.cols)
        )

    def _scale(self, operator: str, matrix: Matrix, scalar: Numeric) -> MatrixMetadata:
        if isinstance(scalar, QuantityValue) and scalar.kind is UnitKind.ANGLE:
            self.fail("unsupported_quantity_matrix_kind", "Задайте угловую единицу массиву явно в фигурных скобках")
        cell = self.scalar_metadata(scalar)
        if cell.signature != SCALAR_CELL.signature:
            self._require_linear_arrays(operator, matrix)
        common = homogeneous_dimension(matrix)
        common_result = self._changed(operator, common, cell.dimension) if common is not None else None

        def scaled(source: MatrixCellUnit) -> MatrixCellUnit:
            dimension = common_result if common_result is not None else self._changed(operator, source.dimension, cell.dimension)
            preferred = source.preferred_unit if cell.dimension.is_dimensionless else (
                cell.preferred_unit if operator == "*" and source.dimension.is_dimensionless else None
            )
            return MatrixCellUnit(dimension, preferred, _digits(source.significant_digits, cell.significant_digits), source.kind)

        metadata = _cells(matrix)
        if isinstance(metadata, tuple):
            self.budget.consume(self.span, len(matrix.matrix))
            return tuple(map(scaled, metadata))
        return scaled(metadata)

    def statistics(self, matrix: Matrix, name: str, function: BuiltinFunction) -> Numeric:
        self._require_linear_arrays(name, matrix)
        require_defined(matrix, self.span)
        dimension = homogeneous_dimension(matrix)
        if name == "prod" and dimension is None:
            dimension = DIMENSIONLESS
            for index in range(len(matrix.matrix)):
                dimension = self._changed("*", dimension, cell_unit(matrix, index).dimension)
            preferred = None
        elif dimension is None:
            self.fail("incompatible_dimensions", f"{name}: требуется общая размерность элементов")
        else:
            preferred = cell_unit(matrix, 0).preferred_unit
            if name in ("prod", "variance", "sample_variance"):
                dimension = self._changed("^", dimension, len(matrix.matrix) if name == "prod" else 2)
                preferred = None
        self.budget.require(self.span, len(matrix.matrix))
        result = function.calculate(
            matrix.elements, self.span, precision=self.settings.precision, budget=self.budget, name=name, matrix_sample=True,
        )
        return self.scalar_result(result, MatrixCellUnit(dimension, preferred, matrix.significant_digits))

    def builtin(
        self, name: str, function: MatrixBuiltinFunction, values: tuple[Operand, ...],
        origin: int, spans: tuple[Span | None, ...],
    ) -> Matrix | Numeric:
        if name not in _STRUCTURAL and name != "fill":
            self._require_linear_arrays(name, *values)
        scalar_arguments = values[:2] if name == "fill" else values
        if any(isinstance(value, QuantityValue) for value in scalar_arguments):
            self.fail("unsupported_quantity_matrix", f"{name}: недопустимый размерный аргумент")
        for value, expected in zip(values, function.argument_types, strict=True):
            if expected is sp.ImmutableMatrix and not isinstance(value, MATRIX_TYPES):
                self.fail("invalid_argument_type", f"{name}: ожидается матрица")
            if expected is sp.Expr and isinstance(value, MATRIX_TYPES):
                self.fail("invalid_argument_type", f"{name}: ожидается число")
        meta = self._builtin_metadata(name, values, origin, spans)
        if name not in _STRUCTURAL:
            for value in values:
                require_defined(value, self.span)
        result = function.calculate(
            tuple(map(_raw, values)), self.span, precision=self.settings.precision, budget=self.budget,
            name=name, origin=origin, argument_spans=spans,
        )
        if isinstance(result, sp.ImmutableMatrix):
            missing = self._structural_mask(name, values, origin, spans, result.cols, "undefined_indices")
            unknown = self._structural_mask(name, values, origin, spans, result.cols, "unknown_dimension_indices")
            return self.build(result, meta, missing, unknown)
        assert isinstance(meta, MatrixCellUnit)
        return self.scalar_result(result, meta)

    def _require_linear_arrays(self, operation: str, *operands: Operand) -> None:
        if any(isinstance(value, QuantityMatrixValue) and value.has_angles for value in operands):
            self.fail("unsupported_quantity_matrix_kind", f"{operation}: операция над угловым массивом не поддерживается")

    def _structural_mask(self, name, values, origin, spans, columns, mask):
        if not any(isinstance(value, MATRIX_TYPES) and getattr(value, mask) for value in values):
            return frozenset()
        matrix = values[0]
        missing = getattr(matrix, mask)
        if name in ("conjugate", "reshape"):
            return missing
        if name in ("transpose", "adjoint"):
            return frozenset(index % matrix.cols * columns + index // matrix.cols for index in missing)
        if name == "diag":
            return frozenset(index * (columns + 1) for index in missing)
        if name == "stack":
            return missing | {len(matrix.matrix) + index for index in getattr(values[1], mask)}
        if name == "augment":
            right = values[1]
            return frozenset(
                row * columns + col + offset
                for source, offset in ((matrix, 0), (right, matrix.cols))
                for index in getattr(source, mask)
                for row, col in (divmod(index, source.cols),)
            )
        return frozenset(
            target for target, source in enumerate(self._slice_indices(name, matrix, values[1:], origin, spans[1:]))
            if source in missing
        )

    def _builtin_metadata(
        self, name: str, values: tuple[Operand, ...], origin: int, spans: tuple[Span | None, ...],
    ) -> MatrixMetadata:
        if name == "fill" and not isinstance(values[2], MATRIX_TYPES):
            return self.scalar_metadata(values[2])
        first = values[0]
        if not isinstance(first, MATRIX_TYPES):
            self.fail("invalid_argument_type", f"{name}: ожидается матрица")
        if name in ("rows", "cols", "size", "length"):
            return SCALAR_CELL
        if name in _PRESERVE:
            return self._preserved(name, first, values, origin, spans)
        if name in ("augment", "stack", "dot", "cross", "hadamard", "lsolve"):
            second = values[1]
            assert isinstance(second, MATRIX_TYPES)
            return self._two_matrix_builtin(name, first, second)
        dimension = homogeneous_dimension(first)
        precision = first.significant_digits
        if name == "rank":
            if dimension is None:
                DimensionFactors.from_matrix(first, self.budget, self.span)
            return SCALAR_CELL
        if name == "det":
            self._square(first)
            result_dim = self._changed("^", dimension, first.rows) if dimension is not None else (
                DimensionFactors.from_matrix(first, self.budget, self.span).determinant(self.budget, self.span)
            )
            return MatrixCellUnit(result_dim, significant_digits=precision)
        if name == "inv":
            return self._inverse_metadata(first)
        if name == "trace":
            self._square(first)
            return self._common_cells(first, range(0, len(first.matrix), first.cols + 1), "trace")
        if name in ("norm", "norm_fro"):
            self._homogeneous(first, name)
            return replace(cell_unit(first, 0), significant_digits=precision)
        self.fail("unsupported_quantity_matrix", f"{name}: операция для физических матриц не поддерживается")

    def _square(self, matrix: Matrix) -> None:
        if matrix.rows != matrix.cols:
            self.fail("matrix_not_square", "Требуется квадратная матрица")

    def _inverse_metadata(self, matrix: Matrix) -> MatrixMetadata:
        self._square(matrix)
        precision = matrix.significant_digits
        dimension = homogeneous_dimension(matrix)
        if dimension is not None:
            return MatrixCellUnit(self._changed("^", dimension, -1), significant_digits=precision)
        factors = DimensionFactors.from_matrix(matrix, self.budget, self.span)
        return tuple(MatrixCellUnit(dim, significant_digits=precision) for dim in factors.inverse(self.budget, self.span))

    def _common_cells(self, matrix: Matrix, indices: Iterable[int], name: str) -> MatrixCellUnit:
        cells = (cell_unit(matrix, index) for index in indices)
        first = next(cells)
        digits = first.significant_digits
        for cell in cells:
            self._same_dimension(first.dimension, cell.dimension, f"{name}: размерности слагаемых должны совпадать")
            digits = _digits(digits, cell.significant_digits)
        return replace(first, significant_digits=digits)

    def _two_matrix_builtin(self, name: str, left: Matrix, right: Matrix) -> MatrixMetadata:
        if name == "hadamard":
            return self._matrix_pair(name, left, right)
        if name in ("augment", "stack"):
            if name == "augment":
                indices = (
                    (matrix, row * matrix.cols + col)
                    for row in range(left.rows) for matrix in (left, right) for col in range(matrix.cols)
                )
                if left.rows != right.rows:
                    self.fail("matrix_dimension_mismatch", "Для augment требуется одинаковое число строк")
                shape = left.rows, left.cols + right.cols
            else:
                indices = ((matrix, i) for matrix in (left, right) for i in range(len(matrix.matrix)))
                if left.cols != right.cols:
                    self.fail("matrix_dimension_mismatch", "Для stack требуется одинаковое число столбцов")
                shape = left.rows + right.rows, left.cols
            check_matrix_size(*shape, self.budget.limits, self.span)
            self.budget.consume(self.span, len(left.matrix) + len(right.matrix))
            return tuple(cell_unit(matrix, index) for matrix, index in indices)
        ld, rd = homogeneous_dimension(left), homogeneous_dimension(right)
        precision = _digits(left.significant_digits, right.significant_digits)
        if name == "lsolve":
            self._square(left)
            if left.rows != right.rows:
                self.fail("matrix_dimension_mismatch", "Для lsolve требуется одинаковое число строк A и B")
            if ld is not None and rd is not None:
                return MatrixCellUnit(self._changed("/", rd, ld), significant_digits=precision)
            check_matrix_size(left.cols, right.cols, self.budget.limits, self.span)
            factors = DimensionFactors.from_matrix(left, self.budget, self.span)
            return tuple(MatrixCellUnit(dim, significant_digits=precision) for dim in factors.solve(
                right, self.budget, self.span,
            ))
        nleft, nright = self.numeric.length(left.matrix), self.numeric.length(right.matrix)
        if name == "dot" and nleft != nright:
            self.fail("matrix_dimension_mismatch", "Для dot требуется одинаковая длина векторов")
        if name == "cross" and (nleft, nright) != (3, 3):
            self.fail("invalid_vector_shape", "Для cross требуются векторы длины 3")
        if ld is not None and rd is not None and (name == "dot" or precision is None):
            return MatrixCellUnit(self._changed("*", ld, rd), significant_digits=precision)
        if name == "dot":
            return self._sum_products(left, right, ((i, i) for i in range(nleft)), "dot")
        return tuple(
            self._sum_products(left, right, ((j, k), (k, j)), f"cross, компонента {index}")
            for index, (j, k) in enumerate(((1, 2), (2, 0), (0, 1)), 1)
        )

    def _preserved(
        self, name: str, matrix: Matrix, values: tuple[Operand, ...], origin: int, spans: tuple[Span | None, ...],
    ) -> MatrixMetadata:
        metadata = _cells(matrix)
        if name == "diag":
            n = self.numeric.length(matrix.matrix)
            self._homogeneous(matrix, "diag")
            if isinstance(metadata, tuple):
                check_matrix_size(n, n, self.budget.limits, self.span)
                self.budget.consume(self.span, n * n)
                first = replace(cell_unit(matrix, 0), significant_digits=None)
                return tuple(cell_unit(matrix, r) if r == c else first for r in range(n) for c in range(n))
        if isinstance(metadata, MatrixCellUnit) or name in ("conjugate", "reshape"):
            return metadata
        if name in ("transpose", "adjoint"):
            indices = (r * matrix.cols + c for c in range(matrix.cols) for r in range(matrix.rows))
        else:
            indices = self._slice_indices(name, matrix, values[1:], origin, spans[1:])
        self.budget.consume(self.span, len(matrix.matrix))
        return tuple(cell_unit(matrix, index) for index in indices)

    def _slice_indices(
        self, name: str, matrix: Matrix, values: tuple[Operand, ...], origin: int, spans: tuple[Span | None, ...],
    ) -> Iterable[int]:
        if name == "row":
            row = matrix_index(_raw(values[0]), matrix.rows, origin, spans[0])
            return (row * matrix.cols + c for c in range(matrix.cols))
        if name == "col":
            col = matrix_index(_raw(values[0]), matrix.cols, origin, spans[0])
            return (r * matrix.cols + col for r in range(matrix.rows))
        top, bottom, left, right = (
            matrix_index(_raw(value), size, origin, span)
            for value, size, span in zip(values, (matrix.rows, matrix.rows, matrix.cols, matrix.cols), spans, strict=True)
        )
        if bottom < top or right < left:
            end_span = spans[1] if bottom < top else spans[3]
            raise EngineError(Diagnostic(
                "invalid_matrix_index", "Конечный индекс области должен быть не меньше начального", end_span,
            ))
        return (r * matrix.cols + c for r in range(top, bottom + 1) for c in range(left, right + 1))

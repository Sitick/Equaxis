"""Exact evaluation of a checked Equaxis AST with formal free names."""

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cache
from typing import NoReturn, TypeVar

import sympy as sp

from equaxis.units import DIMENSIONLESS, Dimension, QuantityValue, UnitKind, parse_unit
from equaxis.units.constants import builtin_constant
from equaxis.units.parser import offset_unit_span
from equaxis.units.values import Unit

from .ast import (
    AttachUnit, Binary, Call, Comparison, ConstantReference, ConvertUnit, Derivative, DiscreteRange, Expression,
    Group, IndexExpression, Integral, Limit, MatrixLiteral, Name, Number, RangeExpression, SymbolicResult, Unary,
    Vectorize, infinity_sign,
)
from .calculus_limit import scalar_limit
from .context import (
    ORIGIN_NAME, RESERVED_NAMES, EvaluationContext, MatrixValue, QuantityMatrixValue, UserFunction,
    formal_symbol_argument,
)
from .diagnostics import Diagnostic, EngineError, LocalMathError
from .discrete_range import finite_indices, infinite_aggregate, integer_bound
from .equation import EquationConstraint, EquationOperands, NONNEGATIVE, NONZERO, POSITIVE, Unknown, solve_arguments, solve_equation
from .letter_equation import solve_parameter_equations
from .equation_dimensions import DimensionAnalysisUnavailable, EquationDimensions
from .equation_system import solve_system
from .functions import (
    AUTO_ELEMENTWISE, EXPLICIT_ELEMENTWISE, FUNCTIONS, MAX_TAYLOR_ORDER, POLE_FUNCTIONS, SERIES_TRANSFORMATIONS, SYMBOLIC_FUNCTIONS,
    SYMBOLIC_TRANSFORMATIONS, BuiltinFunction,
    SymbolicTransformation, resolve_function,
)
from .integration import antiderivative, definite_integral
from .limits import ARITHMETIC, EvaluationBudget, _children, check_arithmetic, check_matrix_size, check_number, make_number
from .matrix_arithmetic import matrix_index
from .numerics import calculate_number, retain_float, stored_number
from .quantity_arithmetic import QuantityArithmetic, _TRIGONOMETRIC, _dimensioned_argument_message
from .ranges import numerical_range
from .scalar_value import ScalarValue, minimum_source_digits
from .series import TaylorRemainder, build_taylor
from .settings import CalculationSettings
from .symbolic_matrix import SymbolicMatrix, SymbolicMatrixArithmetic
from .symbolic_transformations import (
    check_symbolic_size, differentiate_number, substitute, substitute_symbols, transform, validate_scalar_call,
)
from .validation import validate_ast
from .undefined import UNDEFINED, UndefinedValue


_LOG_BASES = {"log": 10, "log10": 10, "log2": 2}
MAX_DERIVATIVE_ORDER = 20
_MATRIX_FUNCTIONS = frozenset({"det", "inv", "rank", "trace", "dot", "cross", "transpose", "rows", "cols", "hadamard"})
_EXTRA_SCALAR_FUNCTIONS = EXPLICIT_ELEMENTWISE - SYMBOLIC_FUNCTIONS


@dataclass(frozen=True)
class SymbolicValue:
    number: sp.Expr
    approximate: bool = False
    transformed: bool = False
    significant_digits: int | None = None
    explicit_approximation: bool = False
    remainder: TaylorRemainder | None = None
    taylor: bool = False
    parameter: bool = False
    formal: bool = False
    guards: tuple[sp.Expr, ...] = ()
    dimension: Dimension = DIMENSIONLESS
    kind: UnitKind = UnitKind.LINEAR
    preferred_unit: Unit | None = None
    coordinates: tuple[tuple[sp.Symbol, Dimension, UnitKind], ...] = ()

    @property
    def dimensional(self) -> bool:
        return self.dimension != DIMENSIONLESS or self.kind is not UnitKind.LINEAR


@dataclass(frozen=True)
class SymbolicUndefined:
    """A missing scalar selected from a symbolic expression."""


_PointBindings = Mapping[sp.Expr, Callable[[], SymbolicValue]]
_PreparedValue = TypeVar("_PreparedValue")
SymbolicResultValue = SymbolicValue | SymbolicMatrix | UndefinedValue
_Cell = SymbolicValue | UndefinedValue


def _fixed_scalar_operand(expression: Expression, function: UserFunction, coordinate: str, limit: int) -> bool:
    """Prove that a scalar formal operand reads only the coordinate and lexical snapshots."""
    pending = [(expression, function, frozenset({coordinate}), frozenset(function.parameters))]
    while pending and len(pending) <= limit:
        node, owner, bound, varying = pending.pop()
        limit -= 1
        match node:
            case Name(identifier):
                if identifier not in bound and (identifier in varying or
                        not isinstance(owner.captured.get(identifier), (ScalarValue, QuantityValue))):
                    return False
            case Number() | ConstantReference():
                continue
            case Call(Name(name), arguments):
                if name in SYMBOLIC_FUNCTIONS and name != "root":
                    pending.extend((arg, owner, bound, varying) for arg in arguments)
                    continue
                callee = owner.captured.get(name)
                if (name in bound or name in varying or not isinstance(callee, UserFunction)
                        or not callee._snapshot_captures):
                    return False
                pending.append((callee.body, callee, frozenset(callee.parameters), frozenset()))
                pending.extend((arg, owner, bound, varying) for arg in arguments)
            case Group() | Unary() | Binary() | AttachUnit() | ConvertUnit():
                pending.extend((child, owner, bound, varying) for child in _children(node))
            case _:
                # Nested analysis, pointwise transformations, arrays, and solvers can
                # inspect the current call point or change the symbolic context.
                return False
    return not pending


def _fail(code: str, message: str, node: Expression) -> NoReturn:
    raise EngineError(Diagnostic(code, message, node.span))


def _unsupported(node: Expression) -> NoReturn:
    _fail("unsupported_symbolic_operation", "Операция или тип значения не поддерживается в символьном контексте", node)


def _approximate_call(name: str, handler, arguments: tuple[sp.Expr, ...], *, formal_calculus: bool) -> sp.Expr:
    """Keep transcendental operations formal when an operand contains stored Float data."""
    if name in _LOG_BASES:
        if formal_calculus:
            # Keep the base explicit when passing the logarithm to SymPy calculus.
            return sp.log(arguments[0], evaluate=False) / sp.log(_LOG_BASES[name])
        return sp.log(arguments[0], _LOG_BASES[name], evaluate=False)
    if name == "root":
        value, degree = arguments
        if value.is_negative is True and degree.is_odd is True:
            return -sp.root(-value, degree, evaluate=False)
        return sp.root(value, degree, evaluate=False)
    if name == "complex":
        return handler(*arguments)
    return handler(*arguments, evaluate=False)


class SymbolicContext:
    def __init__(self, budget: EvaluationBudget, *, allow_free_names: bool = True, numeric_precision: int | None = None,
                 matrices: bool = False):
        self.budget = budget
        self.allow_free_names = allow_free_names
        self.numeric_precision = numeric_precision
        self.derivative_depth = 0
        self.integral_depth = 0
        self.analysis_depth = 0
        self.domain_checks: list[sp.Expr] | None = None
        self._points: dict[sp.Expr, Callable[[], SymbolicValue]] = {}
        self._checking_point = False
        self.matrices = matrices
        self.vectorizing = False
        self.optional_cells = False
        self.formal = False
        self._terminal_solver: Call | None = None
        self._coordinates: dict[tuple[str, Dimension, UnitKind], sp.Symbol] = {}

    @property
    def in_calculus(self) -> bool:
        return bool(self.derivative_depth or self.integral_depth or self.analysis_depth)

    def _resolve_unit(self, reference, scope: EvaluationContext) -> Unit:
        try:
            return parse_unit(reference.source, registry=scope.unit_registry, budget=self.budget)
        except EngineError as error:
            local = error.diagnostic.span
            if local is None or reference.span is None:
                raise
            raise EngineError(replace(error.diagnostic, span=offset_unit_span(local, reference.span))) from error

    @staticmethod
    def _calculus_kind(value, node: Expression) -> None:
        if value.kind is UnitKind.ABSOLUTE_TEMPERATURE:
            _fail("unsupported_affine_calculus", "Абсолютная температура не допускается в этой операции анализа", node)
        if value.kind is UnitKind.ANGLE:
            _fail("unsupported_angular_coordinate", "Операция анализа не поддерживает угловую координату", node)

    def _coordinate(self, variable: Name, model: SymbolicValue) -> SymbolicValue:
        if not model.dimensional:
            return SymbolicValue(sp.Symbol(variable.identifier))
        key = (variable.identifier, model.dimension, model.kind)
        if key not in self._coordinates:
            # The output must compare equal across independent evaluations.
            # '@' cannot occur in an Equaxis identifier.
            exponents = ",".join(map(str, model.dimension.exponents))
            self._coordinates[key] = sp.Symbol(f"{variable.identifier}@{model.kind}:{exponents}", real=True)
        return replace(model, number=self._coordinates[key], approximate=False, significant_digits=None,
                       explicit_approximation=False, preferred_unit=None)

    def _variable_model(self, declaration, variable, scope, local, points=(), *, code="incompatible_dimensions"):
        if isinstance(declaration, AttachUnit):
            unit = self._resolve_unit(declaration.unit, scope)
            model = SymbolicValue(sp.S.Zero, dimension=unit.dimension, kind=unit.kind)
        else:
            source = points[0] if points else local.get(variable.identifier)
            if isinstance(source, SymbolicValue):
                signature = source.dimension, source.kind
            elif not points and variable.identifier not in local:
                signature = scope.physical_signature(variable.identifier)
            else:
                signature = None
            dimension, kind = signature or (DIMENSIONLESS, UnitKind.LINEAR)
            model = SymbolicValue(sp.S.Zero, dimension=dimension, kind=kind)
        self._calculus_kind(model, declaration)
        for point in points:
            self._calculus_kind(point, declaration)
            if (point.dimension, point.kind) != (model.dimension, model.kind):
                _fail(code, "Размерность и вид величины должны совпадать с локальной переменной", declaration)
        return model

    def _finish_coordinates(self, value):
        if isinstance(value, SymbolicMatrix):
            return replace(value, cells=tuple(self._finish_coordinates(cell) for cell in value.cells))
        if not isinstance(value, SymbolicValue) or not self._coordinates:
            return value
        free = value.number.free_symbols
        remainder_name = value.remainder.variable if value.remainder is not None else None
        coordinates = tuple((symbol, dimension, kind) for (name, dimension, kind), symbol in self._coordinates.items()
                            if symbol in free or name == remainder_name)
        return replace(value, coordinates=coordinates)

    def _value(
        self, result: sp.Expr, node: Expression, *operands: SymbolicValue, transformed: bool = False,
        explicit_approximation: bool = False,
        dimension: Dimension = DIMENSIONLESS, kind: UnitKind = UnitKind.LINEAR, preferred_unit: Unit | None = None,
    ) -> SymbolicValue:
        if self.in_calculus:
            result = retain_float(result, tuple(operand.number for operand in operands))
        check_symbolic_size(result, self.budget.limits, node.span)
        check_number(result, self.budget.limits, node.span)
        if result.is_finite is False or result.has(sp.nan, sp.zoo, sp.oo, -sp.oo):
            _fail("numeric_error", "Символьная операция не дала конечного результата", node)
        return SymbolicValue(
            result, any(value.approximate for value in operands) or result.has(sp.Float),
            transformed or any(value.transformed for value in operands),
            minimum_source_digits(value.significant_digits for value in operands),
            explicit_approximation or any(value.explicit_approximation for value in operands),
            dimension=dimension, kind=kind, preferred_unit=preferred_unit,
        )

    def scalar_operand(self, value: object, node: Expression) -> SymbolicValue:
        if isinstance(value, ScalarValue):
            return self._value(
                value.number, node, SymbolicValue(value.number, value.is_approximate, significant_digits=value.significant_digits,
                                                 explicit_approximation=value.explicit_approximation),
            )
        if isinstance(value, QuantityValue):
            return self._value(
                value.canonical, node, SymbolicValue(value.canonical, value.canonical.has(sp.Float) or value.explicit_approximation,
                                                     significant_digits=value.significant_digits,
                                                     explicit_approximation=value.explicit_approximation),
                dimension=value.dimension, kind=value.kind, preferred_unit=value.preferred_unit,
            )
        self._unsupported_operand(node)

    def _unsupported_operand(self, node: Expression) -> NoReturn:
        if self.analysis_depth:
            _fail("unsupported_calculus_type", "Оператор требует скалярного выражения без единиц", node)
        if self.integral_depth:
            _fail("unsupported_integral_type", "Интеграл требует скалярного выражения без единиц", node)
        _unsupported(node)

    def _scalar(self, value: SymbolicResultValue, node: Expression) -> SymbolicValue:
        if isinstance(value, SymbolicValue):
            return value
        if isinstance(value, UndefinedValue):
            _fail("undefined_value", "Операция требует определённых значений", node)
        self._unsupported_operand(node)

    def _scalar_visit(self, node: Expression, scope: EvaluationContext, local) -> SymbolicValue:
        return self._scalar(self.visit(node, scope, local), node)

    def _origin(self, scope: EvaluationContext, node: Expression) -> int:
        value = scope.get(ORIGIN_NAME)
        if not isinstance(value, ScalarValue):
            _fail("undefined_name", "Неопределённое имя: ORIGIN", node)
        return int(value.number)

    @contextmanager
    def _cell_diagnostic(self, scope, shape, index):
        try:
            yield
        except EngineError as error:
            origin = scope.get(ORIGIN_NAME)
            if not isinstance(origin, ScalarValue):
                raise
            offset = int(origin.number)
            row, col = divmod(index, shape[1])
            position = (f"элемент {row + col + offset}" if min(shape) == 1
                        else f"строка {row + offset}, столбец {col + offset}")
            detail = error.diagnostic
            raise EngineError(replace(detail, message=f"{position}: {detail.message}")) from error

    def _cell(self, operation, node, scope, shape, index, *, optional=False) -> _Cell:
        self.budget.consume(node.span)
        checks = self.domain_checks
        start = len(checks) if checks is not None else 0
        try:
            with self._cell_diagnostic(scope, shape, index):
                try:
                    value = operation()
                except LocalMathError as error:
                    if not optional:
                        raise
                    value = error.undefined if error.undefined is not None else UNDEFINED
                if checks is not None and isinstance(value, SymbolicValue):
                    value = replace(value, guards=value.guards + tuple(checks[start:]))
                return value
        finally:
            if checks is not None:
                del checks[start:]

    def _map(self, node, scope, operands, operation, *, optional=False, missing=None) -> SymbolicResultValue:
        arrays = tuple(value for value in operands if isinstance(value, SymbolicMatrix))
        if not arrays:
            if any(isinstance(value, UndefinedValue) for value in operands):
                return missing(*operands) if missing is not None else next(
                    value for value in operands if isinstance(value, UndefinedValue)
                )
            return operation(*operands)
        shape = arrays[0].shape
        if any(value.shape != shape for value in arrays):
            _fail("matrix_dimension_mismatch", "Формы массивов не совпадают", node)
        count = shape[0] * shape[1]
        self.budget.require(node.span, count)

        def cell(index):
            values = tuple(value.cells[index] if isinstance(value, SymbolicMatrix) else value for value in operands)
            if any(isinstance(value, UndefinedValue) for value in values):
                return missing(*values) if missing is not None else next(
                    value for value in values if isinstance(value, UndefinedValue)
                )
            result = operation(*values)
            guards = tuple(guard for value in values for guard in value.guards)
            return replace(result, guards=guards + result.guards) if guards else result

        return SymbolicMatrix(*shape, tuple(
            self._cell(lambda: cell(index), node, scope, shape, index, optional=optional)
            for index in range(count)
        ))

    def _matrix_literal(self, node: MatrixLiteral, scope: EvaluationContext, local) -> SymbolicMatrix:
        shape = node.rows, node.cols
        check_matrix_size(*shape, self.budget.limits, node.span)
        with self._vector_mode(False):
            def operand(element):
                value = self.visit(element, scope, local)
                if isinstance(value, (SymbolicValue, UndefinedValue)) and value.kind not in (UnitKind.LINEAR, UnitKind.ANGLE):
                    _fail("unsupported_quantity_matrix_kind", "Матрица требует линейных или угловых величин", element)
                return value if isinstance(value, UndefinedValue) else self._scalar(value, element)

            return SymbolicMatrix(*shape, tuple(
                self._cell(lambda: operand(element), element, scope, shape, index)
                for index, element in enumerate(node.elements)
            ))

    def _homogeneous_operand(self, operand, node):
        if isinstance(operand, SymbolicMatrix):
            signatures = {(cell.dimension, cell.kind) for cell in operand.cells if cell.dimension is not None}
            if len(signatures) > 1:
                _fail("unsupported_symbolic_matrix_dimension", "Поэлементный анализ требует однородной размерности матрицы", node)

    @contextmanager
    def _vector_mode(self, enabled: bool, optional: bool = False):
        previous = self.vectorizing, self.optional_cells
        self.vectorizing, self.optional_cells = enabled, optional
        try:
            yield
        finally:
            self.vectorizing, self.optional_cells = previous

    def _index(self, node: IndexExpression, scope: EvaluationContext, local) -> _Cell:
        value = self.visit(node.base, scope, local)
        if not isinstance(value, SymbolicMatrix):
            _fail("invalid_argument_type", "Индексирование требует матрицу", node.base)
        origin = self._origin(scope, node)

        def offset(index, size):
            control = self._control_argument(index, scope, local)
            if control.dimensional:
                _fail("invalid_index", "Индекс должен быть безразмерным целым числом", index)
            return matrix_index(control.number, size, origin, index.span)

        if len(node.indices) == 2:
            row, col = node.indices
            index = offset(row, value.rows) * value.cols + offset(col, value.cols)
        elif min(value.shape) == 1:
            index = offset(node.indices[0], max(value.shape))
        else:
            _fail("matrix_index_count", "Для матрицы требуется индекс строки и столбца", node)
        return value.cells[index]

    def _raw_matrix(self, value: SymbolicMatrix, node: Expression) -> sp.ImmutableMatrix:
        if any(isinstance(cell, SymbolicValue) and cell.dimensional for cell in value.cells):
            _fail("unsupported_symbolic_matrix_dimension", "Операция требует численной размерной матрицы", node)
        self.budget.consume(node.span, len(value.cells))
        return sp.ImmutableMatrix(*value.shape, [self._scalar(cell, node).number for cell in value.cells])

    def _formal_divisor(self, number: sp.Expr, node: Expression) -> None:
        if number.free_symbols and number.is_zero is not False:
            self.formal = True
            if self.domain_checks is not None:
                self.domain_checks.append(sp.Pow(number, -1, evaluate=False))

    def _matrix_arithmetic(self, node: Expression, scope: EvaluationContext) -> SymbolicMatrixArithmetic:
        return SymbolicMatrixArithmetic(
            self.budget, node.span,
            lambda op, a, b: self._scalar_binary(op, SymbolicValue(a), SymbolicValue(b), node, node, node).number,
            lambda value: self._value(value, node).number, lambda value: self._formal_divisor(value, node),
            lambda shape, index: self._cell_diagnostic(scope, shape, index),
        )

    def _matrix_result(self, result, node, *operands) -> SymbolicResultValue:
        inputs = tuple(cell for value in operands
                       for cell in (value.cells if isinstance(value, SymbolicMatrix) else (value,)))
        approximate = any(cell.approximate for cell in inputs)
        guards = tuple(guard for cell in inputs for guard in cell.guards)

        def cell(number):
            value = self._value(number, node)
            return replace(value, approximate=approximate or value.approximate, guards=guards)

        if isinstance(result, sp.ImmutableMatrix):
            self.budget.consume(node.span, len(result))
            return SymbolicMatrix(*result.shape, tuple(map(cell, result)))
        if self.domain_checks is not None:
            self.domain_checks.extend(guards)
        return cell(result)

    def _matrix_builtin(self, node: Call, scope: EvaluationContext, local) -> SymbolicResultValue:
        name = node.function.identifier
        resolve_function(name, len(node.arguments), node.span)
        operands = tuple(self.visit(arg, scope, local) for arg in node.arguments)
        if self.vectorizing and any(isinstance(value, SymbolicMatrix) for value in operands):
            _fail("unsupported_vectorized_function", f"{name}: вынесите операцию над массивом за пределы vectorize()", node)
        if any(not isinstance(value, SymbolicMatrix) for value in operands):
            _fail("invalid_argument_type", f"{name}: ожидается матрица", node)
        matrix = operands[0]
        if name in ("rows", "cols"):
            return SymbolicValue(sp.Integer(matrix.rows if name == "rows" else matrix.cols))
        if name == "transpose":
            self.budget.consume(node.span, len(matrix.cells))
            return SymbolicMatrix(matrix.cols, matrix.rows, tuple(
                matrix.cells[row * matrix.cols + col] for col in range(matrix.cols) for row in range(matrix.rows)
            ))
        if name == "hadamard":
            return self._map(node, scope, operands, lambda a, b: self._scalar_binary("*", a, b, node, node, node))
        raw = tuple(self._raw_matrix(value, node) for value in operands)
        arithmetic = self._matrix_arithmetic(node, scope)
        if name == "rank":
            if raw[0].free_symbols:
                _fail("unsupported_symbolic_rank", "Ранг матрицы со свободными параметрами не поддерживается", node)
            return SymbolicValue(arithmetic.rank(raw[0]))
        method = {"det": arithmetic.determinant, "inv": arithmetic.inverse, "trace": arithmetic.trace,
                  "dot": arithmetic.dot, "cross": arithmetic.cross}[name]
        return self._matrix_result(method(*raw), node, *operands)

    def _prepare(
        self, operation: str, node: Expression, scope: EvaluationContext,
        inputs: tuple[sp.Expr, ...], formals: tuple[sp.Symbol, ...],
        build: Callable[[], _PreparedValue], expressions: Callable[[_PreparedValue], Iterable[sp.Expr]],
        *, controls: tuple = (), enabled: bool = True,
    ) -> tuple[_PreparedValue, tuple[sp.Symbol, ...]]:
        if scope.function is None or not enabled:
            return build(), formals
        # The token partitions definitions within the request. The operation
        # still keys on the AST and the mathematical inputs read on this call.
        return self.budget.prepared.prepare(operation, id(scope.function), node, self.budget,
                                            inputs, formals, build, expressions, controls=controls)

    def _formal_operand(
        self, operation: str, node: Expression, expression: Expression, scope: EvaluationContext,
        local: Mapping[str, SymbolicValue], variable: Name, model: SymbolicValue, formal: sp.Symbol,
        *, numeric: bool, checks: list[sp.Expr] | None = None,
    ) -> tuple[SymbolicResultValue, sp.Symbol]:
        def visit():
            return self.visit(expression, scope, {**local, variable.identifier: replace(model, number=formal)})

        owner = scope.function
        if (not numeric or local or type(scope) is not EvaluationContext or owner is None or
                not owner._snapshot_captures or scope.unit_registry is not owner._unit_registry or
                not self.budget.can_replay_operand):
            return visit(), formal
        prepared = self.budget.prepared
        if not prepared.reuse_operands:
            if prepared.metrics is not None:
                prepared.metrics.operand_walks[operation] += 1
            return visit(), formal

        def build():
            value = visit()
            return value, tuple(checks or ()), self.formal

        def retain(result):
            return isinstance(result[0], SymbolicValue) and _fixed_scalar_operand(
                expression, owner, variable.identifier, prepared.max_entry_weight,
            )

        def expressions(result):
            value, guards, _ = result
            yield value.number
            yield from value.guards
            yield from guards
            if value.preferred_unit is not None:
                yield value.preferred_unit.scale
                yield value.preferred_unit.offset

        (value, guards, used_formal), (prepared_formal,) = prepared.prepare(
            operation, id(owner), node, self.budget, (), (formal,), build, expressions,
            controls=(self.budget.depth, model.dimension, model.kind, self.numeric_precision, self.budget.preserve_float),
            owner=owner, retain=retain,
        )
        if checks is not None:
            checks[:] = guards
        self.formal |= used_formal
        return value, prepared_formal

    def _name(self, node: Name, scope: EvaluationContext, local: dict[str, SymbolicValue]) -> SymbolicResultValue:
        name = node.identifier
        if name in local:
            value = local[name]
            return replace(value, parameter=False) if isinstance(value, SymbolicValue) and value.parameter else value
        binding = scope.get(name)
        if isinstance(binding, ScalarValue):
            return self.scalar_operand(binding, node)
        if self.matrices and isinstance(binding, QuantityMatrixValue):
            matrix = binding.matrix
            check_matrix_size(matrix.rows, matrix.cols, self.budget.limits, node.span)
            self.budget.consume(node.span, len(matrix))
            cells = []
            for index, number in enumerate(matrix):
                unit = binding.cell_unit(index)
                cells.append(UndefinedValue(unit.dimension, unit.preferred_unit, unit.kind) if index in binding.undefined_indices
                             else SymbolicValue(number, number.has(sp.Float), significant_digits=unit.significant_digits,
                                                dimension=unit.dimension, preferred_unit=unit.preferred_unit, kind=unit.kind))
            return SymbolicMatrix(matrix.rows, matrix.cols, tuple(cells))
        if self.matrices and isinstance(binding, MatrixValue):
            check_matrix_size(binding.rows, binding.cols, self.budget.limits, node.span)
            self.budget.consume(node.span, len(binding.matrix))
            return SymbolicMatrix(binding.rows, binding.cols, tuple(
                UNDEFINED if index in binding.undefined_indices else SymbolicValue(
                    number, number.has(sp.Float), significant_digits=binding.cell_digits(index),
                )
                for index, number in enumerate(binding.matrix)
            ))
        if self.matrices and isinstance(binding, UndefinedValue):
            return binding
        if isinstance(binding, UserFunction):
            _fail("function_as_value", f"Функция {name} требует вызова", node)
        if scope.is_unavailable(name):
            _fail("unavailable_name", f"Имя {name} недоступно после ошибочного определения", node)
        if name in RESERVED_NAMES:
            _fail("reserved_name", f"Зарезервированное имя нельзя использовать как свободный символ: {name}", node)
        if binding is not None:
            return self.scalar_operand(binding, node)
        if not self.allow_free_names:
            _fail("undefined_name", f"Неопределённое имя: {name}", node)
        return SymbolicValue(sp.Symbol(name))

    def _point_number(self, number: sp.Expr, node: Expression, *, required: bool = True) -> sp.Expr:
        # A nested function can receive an expression in an enclosing function's
        # formal parameters. Resolve the inner bindings before the outer ones.
        for symbol, binding in reversed(self._points.items()):
            if symbol not in number.free_symbols:
                continue
            try:
                value = binding()
            except EngineError as error:
                if required or error.diagnostic.code not in ("undefined_name", "unavailable_name"):
                    raise
                continue
            number = substitute(number, symbol, value.number, self.budget, node.span)
        return number

    def _control_argument(
        self, node: Expression, scope: EvaluationContext, local: dict[str, SymbolicValue],
    ) -> SymbolicValue:
        value = self._scalar_visit(node, scope, local)
        return replace(value, number=self._point_number(value.number, node))

    @contextmanager
    def _transformation_operand(
        self, scope: EvaluationContext, local: dict[str, SymbolicValue], *, check_point: bool,
        variable: Name | None = None, outward: Callable[[], SymbolicValue] | None = None,
        model: SymbolicValue | None = None,
    ) -> Iterator[tuple[dict[str, SymbolicValue], _PointBindings]]:
        formal_locals = dict(local)
        bindings: dict[sp.Expr, Callable[[], SymbolicValue]] = {}
        parameters = {name: SymbolicValue(value.number, value.is_approximate,
                                         significant_digits=value.significant_digits,
                                         explicit_approximation=value.explicit_approximation)
                      for name, value in scope.parameters().items() if name not in local and isinstance(value, ScalarValue)}
        parameters.update((name, SymbolicValue(value.canonical, value.canonical.has(sp.Float),
                                               significant_digits=value.significant_digits, dimension=value.dimension,
                                               kind=value.kind, preferred_unit=value.preferred_unit))
                          for name, value in scope.parameters().items()
                          if name not in local and isinstance(value, QuantityValue))
        parameters.update((name, value) for name, value in local.items() if isinstance(value, SymbolicValue) and value.parameter)
        for name, value in parameters.items():
            if variable is None or name != variable.identifier:
                formal = sp.Dummy(name)
                formal_locals[name] = replace(value, number=formal, parameter=False)
                bindings[formal] = lambda value=value: value
        if variable is not None:
            assert model is not None
            formal_locals[variable.identifier] = replace(model, number=sp.Dummy(variable.identifier))
            if outward is not None:
                bindings[formal_locals[variable.identifier].number] = outward
        self._points.update(bindings)
        previous = self._checking_point
        self._checking_point = check_point
        try:
            yield formal_locals, bindings
        finally:
            self._checking_point = previous
            for symbol in bindings:
                del self._points[symbol]

    def derivative(
        self, node: Derivative, scope: EvaluationContext, local: dict[str, SymbolicValue],
        *, evaluate_argument: Callable[[Expression], SymbolicValue] | None = None,
    ) -> SymbolicValue:
        variable = formal_symbol_argument(node.variable, allow_unit=True)
        identifier = variable.identifier
        formal = sp.Dummy(identifier)
        self.derivative_depth += 1
        try:
            return self._differentiate(node, scope, local, variable, formal, evaluate_argument)
        finally:
            self.derivative_depth -= 1

    def _differentiate(
        self, node: Derivative, scope: EvaluationContext, local: dict[str, SymbolicValue],
        variable: Name, formal: sp.Symbol, evaluate_argument: Callable[[Expression], SymbolicValue] | None,
    ) -> SymbolicValue:
        def argument(expression: Expression) -> SymbolicValue:
            if evaluate_argument is not None:
                return evaluate_argument(expression)
            if expression is node.order:
                return self._control_argument(expression, scope, local)
            return self._scalar_visit(expression, scope, local)

        order = 1
        if node.order is not None:
            degree = argument(node.order)
            if degree.dimensional or degree.approximate or not isinstance(degree.number, sp.Integer) or not 1 <= degree.number <= MAX_DERIVATIVE_ORDER:
                _fail("invalid_derivative_order", f"Порядок производной должен быть точным целым от 1 до {MAX_DERIVATIVE_ORDER}", node.order)
            order = int(degree.number)

        point = argument(node.point) if node.point is not None else None
        model = self._variable_model(node.variable, variable, scope, local, () if point is None else (point,),
                                     code="incompatible_derivative_point")

        @cache
        def outward() -> SymbolicValue:
            if point is not None:
                return point
            if variable.identifier in local or not self.allow_free_names:
                value = self._scalar(self._name(variable, scope, local), variable)
                if (value.dimension, value.kind) != (model.dimension, model.kind):
                    _fail("incompatible_derivative_point", "Точка производной несовместима с размерностью переменной", variable)
                return value
            return self._coordinate(variable, model)

        # A nested numerical transformation can need the point even if the
        # derived expression is constant. The derivative itself stays formal.
        check_point = self._checking_point
        self._checking_point = False
        if self.numeric_precision is not None:
            self._points[formal] = outward
        try:
            operand, prepared_formal = self._formal_operand(
                node.notation, node, node.expression, scope, local, variable, model, formal,
                numeric=evaluate_argument is not None,
            )
        finally:
            self._points.pop(formal, None)
            self._checking_point = check_point
        formal = prepared_formal
        self._homogeneous_operand(operand, node.expression)
        def differentiate(cell: SymbolicValue) -> SymbolicValue:
            if cell.kind is UnitKind.ABSOLUTE_TEMPERATURE:
                self._calculus_kind(cell, node.expression)
            dimension = cell.dimension / model.dimension**order if model.dimensional else cell.dimension
            kind = cell.kind if not model.dimensional else UnitKind.LINEAR
            result, (prepared_formal,) = self._prepare(
                node.notation, node, scope, (cell.number,), (formal,),
                lambda: differentiate_number(cell.number, formal, order, self.budget, node.span),
                lambda number: (number,), controls=(order, model.dimension, model.kind, cell.dimension, cell.kind),
                enabled=not isinstance(operand, SymbolicMatrix),
            )
            replacement = outward() if node.point is not None else None
            if prepared_formal in result.free_symbols:
                replacement = replacement or outward()
                result = substitute(result, prepared_formal, replacement.number, self.budget, node.span)
                return self._value(result, node, cell, replacement, transformed=True, dimension=dimension, kind=kind)
            return self._value(result, node, cell, transformed=True, dimension=dimension, kind=kind)

        def missing(cell):
            dimension = cell.dimension
            if dimension is not None and model.dimensional:
                return UndefinedValue(dimension / model.dimension**order)
            return cell

        return self._map(node, scope, (operand,), differentiate, missing=missing)

    def integral(
        self, node: Integral, scope: EvaluationContext, local: dict[str, SymbolicValue],
        *, evaluate_argument: Callable[[Expression], SymbolicValue] | None = None,
    ) -> SymbolicValue:
        variable = formal_symbol_argument(node.variable, allow_unit=True)
        if node.bounds is None and self.numeric_precision is not None:
            _fail("indefinite_integral_requires_symbolic", "Для первообразной используйте -> или задайте пределы интеграла", node)
        self.integral_depth += 1
        try:
            formal = sp.Dummy(variable.identifier, real=True) if node.bounds is not None else sp.Dummy(variable.identifier)
            bounds = (tuple(self._integral_bound(bound, scope, local, evaluate_argument) for bound in node.bounds)
                      if node.bounds is not None else None)
            finite = tuple(bound for bound in bounds or () if bound.number not in (sp.oo, -sp.oo))
            model = self._variable_model(node.variable, variable, scope, local, finite, code="incompatible_integral_bounds")
            operand = self.visit(node.expression, scope, {**local, variable.identifier: replace(model, number=formal)})
            self._homogeneous_operand(operand, node.expression)

            def integrate(cell: SymbolicValue) -> SymbolicValue:
                self._calculus_kind(cell, node.expression)
                dimension = cell.dimension * model.dimension if model.dimensional else cell.dimension
                kind = cell.kind if not model.dimensional else UnitKind.LINEAR
                if bounds is None:
                    result = antiderivative(cell.number, formal, self.budget, node.span)
                    outward = local.get(variable.identifier)
                    symbol = (outward.number if isinstance(outward, SymbolicValue) and isinstance(outward.number, sp.Dummy)
                              and (outward.dimension, outward.kind) == (model.dimension, model.kind)
                              else self._coordinate(variable, model).number)
                    result = substitute(result, formal, symbol, self.budget, node.span)
                    return self._value(result, node, cell, transformed=True, dimension=dimension, kind=kind)
                lower, upper = (bound.number for bound in bounds)
                result, approximated = definite_integral(cell.number, formal, lower, upper, self.budget, node.span,
                                                         precision=self.numeric_precision)
                return self._value(result, node, cell, *bounds, transformed=True, explicit_approximation=approximated,
                                   dimension=dimension, kind=kind)

            def missing(cell):
                if cell.dimension is not None and model.dimensional:
                    return UndefinedValue(cell.dimension * model.dimension)
                return cell

            result = self._map(node, scope, (operand,), integrate, missing=missing)
            if bounds is not None and bounds[0].number == bounds[1].number and not bounds[0].number.free_symbols:
                # Substitution can expose errors hidden when the formal operand simplified.
                self.visit(node.expression, scope, {**local, variable.identifier: bounds[0]})
            return result
        finally:
            self.integral_depth -= 1

    def _integral_bound(
        self, node: Expression, scope: EvaluationContext, local: dict[str, SymbolicValue],
        evaluate_argument: Callable[[Expression], SymbolicValue] | None,
    ) -> SymbolicValue:
        if sign := infinity_sign(node):
            self.budget.consume(node.span)
            return SymbolicValue(sp.oo if sign > 0 else -sp.oo)
        value = self._scalar_visit(node, scope, local) if evaluate_argument is None else evaluate_argument(node)
        if value.number.is_real is False or (not value.number.free_symbols and value.number.is_real is not True):
            _fail("invalid_integral_bound", "Предел интеграла должен быть вещественным скаляром", node)
        return value

    def limit(
        self, node: Limit, scope: EvaluationContext, local: dict[str, SymbolicValue],
        *, evaluate_argument: Callable[[Expression], SymbolicValue] | None = None, terminal: bool = False,
    ) -> SymbolicValue:
        variable = formal_symbol_argument(node.variable, allow_unit=True)
        formal = sp.Dummy(variable.identifier, real=True)
        self.analysis_depth += 1
        try:
            if sign := infinity_sign(node.point):
                if node.direction is not None:
                    _fail("invalid_limit_direction", "Для бесконечной точки направление уже задано", node.point)
                self.budget.consume(node.point.span)
                point = SymbolicValue(sp.oo if sign > 0 else -sp.oo)
            else:
                point = self._control_argument(node.point, scope, local) if evaluate_argument is None else evaluate_argument(node.point)
                if point.number.is_real is False:
                    _fail("invalid_limit_point", "Точка стремления должна быть вещественной", node.point)
                if point.number.is_real is not True:
                    _fail("unconfirmed_limit", "Не удалось подтвердить вещественность точки стремления", node.point)
            finite = () if point.number in (sp.oo, -sp.oo) else (point,)
            model = self._variable_model(node.variable, variable, scope, local, finite, code="incompatible_limit_point")
            operand = self._scalar_visit(node.expression, scope, {**local, variable.identifier: replace(model, number=formal)})
            result = scalar_limit(operand.number, formal, point.number, node.direction, self.budget, node.span)
            if result in (sp.oo, -sp.oo):
                if not terminal:
                    _fail("infinite_limit", "Бесконечный предел можно вывести только отдельной символьной формулой", node)
                return self._finish_coordinates(replace(operand, number=result, approximate=operand.approximate or point.approximate))
            return self._value(result, node, operand, point, transformed=True, dimension=operand.dimension,
                               kind=operand.kind, preferred_unit=operand.preferred_unit)
        finally:
            self.analysis_depth -= 1

    def _discrete_infinite(
        self, node: DiscreteRange, variable: Name, lower: int, scope: EvaluationContext, local: dict[str, SymbolicValue],
    ) -> SymbolicValue:
        formal = sp.Dummy(variable.identifier, integer=True, positive=lower > 0 or None,
                          nonnegative=lower >= 0 or None)
        outer_checks = self.domain_checks
        self.domain_checks = checks = []
        try:
            operand = self._scalar_visit(node.expression, scope, {**local, variable.identifier: SymbolicValue(formal)})
            if node.notation == "prod_range" and operand.dimensional:
                _fail("unsupported_infinite_product_dimension", "Бесконечное произведение требует безразмерных множителей", node.expression)
            result = infinite_aggregate(node, operand.number, formal, lower, checks, self.budget)
            return self._value(result, node, operand, transformed=True, dimension=operand.dimension,
                               kind=operand.kind, preferred_unit=operand.preferred_unit)
        finally:
            self.domain_checks = outer_checks

    def discrete_range(
        self, node: DiscreteRange, scope: EvaluationContext, local: dict[str, SymbolicValue],
        *, evaluate_argument: Callable[[Expression], SymbolicValue] | None = None,
    ) -> SymbolicValue:
        def bound(expression: Expression) -> int:
            if infinity_sign(expression):
                return integer_bound(sp.oo, False, expression)
            value = self._control_argument(expression, scope, local) if evaluate_argument is None else evaluate_argument(expression)
            if value.dimensional:
                _fail("invalid_discrete_bound", "Граница должна быть безразмерным целым числом", expression)
            return integer_bound(value.number, value.approximate, expression)

        variable = formal_symbol_argument(node.variable)
        self.analysis_depth += 1
        try:
            lower = bound(node.lower)
            if infinity_sign(node.upper) == 1:
                self.budget.consume(node.upper.span)
                return self._discrete_infinite(node, variable, lower, scope, local)
            upper = bound(node.upper)
            multiply = node.notation == "prod_range"
            operation = "*" if multiply else "+"
            total = SymbolicValue(sp.S.One if multiply else sp.S.Zero)
            for position, index in enumerate(finite_indices(lower, upper, node, self.budget)):
                operand = self._scalar_visit(node.expression, scope, {**local, variable.identifier: SymbolicValue(sp.Integer(index))})
                self.budget.consume(node.span)
                if not multiply and position == 0:
                    total = operand
                else:
                    total = self._scalar_binary(operation, total, operand, node, node.expression, node.expression)
            return total
        finally:
            self.analysis_depth -= 1

    def taylor(
        self, node: Call, scope: EvaluationContext, local: dict[str, SymbolicValue],
        *, evaluate_argument: Callable[[Expression], SymbolicValue] | None = None,
        terminal_series: bool = False,
    ) -> SymbolicValue:
        def argument(expression: Expression) -> SymbolicValue:
            return self._control_argument(expression, scope, local) if evaluate_argument is None else evaluate_argument(expression)

        notation = node.function.identifier
        if len(node.arguments) != 4:
            _fail("argument_count", f"{notation}: ожидается 4 аргумента", node)
        expression, variable_node, center_node, order_node = node.arguments
        variable = formal_symbol_argument(variable_node, allow_unit=True)
        self.analysis_depth += 1
        try:
            order = argument(order_node)
            if order.dimensional or order.approximate or not isinstance(order.number, sp.Integer) or not 0 <= order.number <= MAX_TAYLOR_ORDER:
                _fail("invalid_taylor_order", f"Порядок должен быть точным целым от 0 до {MAX_TAYLOR_ORDER}", order_node)
            center = argument(center_node)
            if center.number.is_number is not True or center.number.is_real is not True or center.number.is_finite is not True:
                _fail("invalid_taylor_center", "Центр разложения должен быть конечным вещественным числом", center_node)
            model = self._variable_model(variable_node, variable, scope, local, (center,), code="invalid_taylor_center")

            formal = sp.Dummy(variable.identifier, real=True)
            outer_checks, check_point = self.domain_checks, self._checking_point
            self.domain_checks = checks = []
            self._checking_point = False
            try:
                operand, formal = self._formal_operand(
                    notation, node, expression, scope, local, variable, model, formal,
                    numeric=evaluate_argument is not None, checks=checks,
                )
            finally:
                self.domain_checks = outer_checks
                self._checking_point = check_point
            if notation == "series" and isinstance(operand, SymbolicMatrix):
                self._unsupported_operand(expression)
            self._homogeneous_operand(operand, expression)

            def expand(cell: SymbolicValue) -> SymbolicValue:
                self._calculus_kind(cell, expression)
                # Other parameters can determine analyticity at the selected center.
                number = self._point_number(cell.number, expression, required=False)
                guards = [self._point_number(check, expression, required=False) for check in (*checks, *cell.guards)]
                degree = int(order.number)
                polynomial, _ = self._prepare(
                    notation, node, scope, (number, center.number, *guards), (formal,),
                    lambda: build_taylor(number, formal, center.number, degree, guards, self.budget, node.span),
                    lambda value: value.coefficients, controls=(degree, model.dimension, model.kind, cell.dimension, cell.kind),
                    enabled=not isinstance(operand, SymbolicMatrix),
                )
                inputs = (cell, center)
                if len(polynomial.coefficients) <= 1:
                    result = polynomial.coefficients[0]
                else:
                    if evaluate_argument is not None:
                        outward = evaluate_argument(variable)
                    elif variable.identifier in local or not self.allow_free_names:
                        outward = self._scalar(self._name(variable, scope, local), variable)
                    else:
                        outward = self._coordinate(variable, model)
                    if (outward.dimension, outward.kind) != (model.dimension, model.kind):
                        _fail("invalid_taylor_center", "Аргумент полинома несовместим с размерностью центра", variable)
                    inputs += (outward,)
                    offset = self.budget.arithmetic("-", outward.number, center.number, span=node.span)
                    if evaluate_argument is not None:
                        assert self.numeric_precision is not None
                        result = polynomial.evaluate(offset, self.budget, node.span, self.numeric_precision,
                                                     preserve_float=self.budget.preserve_float)
                    else:
                        if outward.number.free_symbols and center.number != 0:
                            offset = sp.Add(outward.number, -center.number, evaluate=False)
                        result = polynomial.expression(offset)
                result = self._value(result, node, *inputs, transformed=True, dimension=cell.dimension,
                                     kind=cell.kind, preferred_unit=cell.preferred_unit)
                remainder = None
                if terminal_series and polynomial.remainder_order is not None:
                    self._coordinate(variable, model)
                    remainder = TaylorRemainder(variable.identifier, center.number, polynomial.remainder_order)
                return replace(result, remainder=remainder, taylor=True)

            return self._map(node, scope, (operand,), expand)
        finally:
            self.analysis_depth -= 1

    def _builtin(self, node: Call, scope: EvaluationContext, local: dict[str, SymbolicValue]) -> SymbolicResultValue:
        name = node.function.identifier
        builtin = resolve_function(name, len(node.arguments), node.span)
        assert isinstance(builtin, BuiltinFunction)
        operands = tuple(self.visit(arg, scope, local) for arg in node.arguments)
        arrays = any(isinstance(value, SymbolicMatrix) for value in operands)
        if arrays and name not in (EXPLICIT_ELEMENTWISE if self.vectorizing else AUTO_ELEMENTWISE):
            self._unsupported_operand(node)
        if name in _EXTRA_SCALAR_FUNCTIONS and name != "sign" and not arrays and not self.vectorizing:
            self._unsupported_operand(node)
        if not arrays:
            return self._scalar_builtin(node, builtin, tuple(self._scalar(value, node) for value in operands))
        return self._map(node, scope, operands, lambda *cells: self._scalar_builtin(node, builtin, cells),
                         optional=self.optional_cells)

    def _scalar_builtin(self, node: Call, builtin: BuiltinFunction, operands: tuple[SymbolicValue, ...]) -> SymbolicValue:
        name = node.function.identifier
        if name == "root":
            value, degree = operands
            operands = value, replace(degree, number=self._point_number(degree.number, node.arguments[1]))
        args = tuple(value.number for value in operands)
        dimension, kind, preferred = DIMENSIONLESS, UnitKind.LINEAR, None
        if any(value.dimensional for value in operands):
            first = operands[0]
            if name in _TRIGONOMETRIC and first.kind is UnitKind.ANGLE:
                pass
            elif name in ("abs", "re", "im", "conjugate"):
                if name == "im" and first.kind is UnitKind.ABSOLUTE_TEMPERATURE:
                    _fail("invalid_temperature_operation", "Мнимая часть абсолютной температуры не определена", node)
                dimension, kind, preferred = first.dimension, first.kind, first.preferred_unit
            elif name in ("sqrt", "root"):
                self._calculus_kind(first, node)
                degree = sp.S(2) if name == "sqrt" else args[1]
                if name == "root" and (operands[1].dimensional or not isinstance(degree, sp.Integer) or degree <= 0):
                    _fail("invalid_quantity_exponent", "Степень корня должна быть безразмерным положительным целым", node)
                dimension = QuantityArithmetic(
                    self.budget, CalculationSettings(), node.span,
                )._power_dimension(first.dimension, 1 / degree)
            else:
                _fail("dimensioned_argument", _dimensioned_argument_message(name), node)
        try:
            validate_scalar_call(name, args, node.span)
        except EngineError as error:
            if name in POLE_FUNCTIONS and error.diagnostic.code == "numeric_error":
                raise LocalMathError(error.diagnostic) from error
            raise
        negative_odd_root = False
        if self._checking_point and self._points and any(arg.free_symbols for arg in args):
            needs_point = builtin.validate is not None or name in POLE_FUNCTIONS
            point = tuple(self._point_number(arg, node, required=needs_point) for arg in args)
            if all(arg.is_number for arg in point):
                validate_scalar_call(name, point, node.span)
                builtin.calculate(point, node.span, precision=self.numeric_precision or 15, budget=self.budget, name=name)
                negative_odd_root = name == "root" and point[0].is_negative is True and point[1].is_odd is True
        self.budget.before_builtin(name, args, node.span)
        if negative_odd_root:
            result = -sp.root(-args[0], args[1])
        elif name not in _EXTRA_SCALAR_FUNCTIONS and any(arg.has(sp.Float) for arg in args):
            result = _approximate_call(name, builtin.handler, args, formal_calculus=self.in_calculus)
        else:
            result = builtin.handler(*args)
        if self.domain_checks is not None and result.free_symbols:
            self.domain_checks.append(result)
        if name in POLE_FUNCTIONS and result in (sp.nan, sp.zoo, sp.oo, -sp.oo):
            raise LocalMathError(Diagnostic("numeric_error", "Функция не определена для этих аргументов", node.span))
        return self._value(result, node, *operands, dimension=dimension, kind=kind, preferred_unit=preferred)

    def transformation(
        self, node: Call, scope: EvaluationContext, local: dict[str, SymbolicValue],
        *, evaluate_argument: Callable[[Expression], SymbolicValue] | None = None,
        terminal_series: bool = False,
    ) -> SymbolicValue:
        name = node.function.identifier
        if name in SERIES_TRANSFORMATIONS:
            return self.taylor(node, scope, local, evaluate_argument=evaluate_argument, terminal_series=terminal_series)
        operation = resolve_function(name, len(node.arguments), node.span)
        assert isinstance(operation, SymbolicTransformation)
        declaration = node.arguments[1] if operation.binds_symbol else None
        variable = formal_symbol_argument(declaration, allow_unit=True) if declaration is not None else None
        replacement = self._scalar_visit(node.arguments[2], scope, local) if not operation.preserves_domain else None
        model = (self._variable_model(declaration, variable, scope, local)
                 if variable is not None else None)
        if replacement is not None and (replacement.dimension, replacement.kind) != (model.dimension, model.kind):
            _fail("incompatible_dimensions", "Подстановка должна сохранять размерность и вид переменной", node.arguments[2])
        outward = None
        if variable is not None and operation.uses_outward_symbol:
            def outward() -> SymbolicValue:
                if variable.identifier in local or not self.allow_free_names:
                    value = self._scalar(self._name(variable, scope, local), variable)
                    if (value.dimension, value.kind) != (model.dimension, model.kind):
                        _fail("incompatible_dimensions", "Значение переменной несовместимо с её размерностью", declaration)
                    return value
                return self._coordinate(variable, model)

        checks = self.domain_checks
        previous_count = len(checks) if checks is not None else 0
        if not operation.preserves_domain:
            self.domain_checks = None
        try:
            with self._transformation_operand(scope, local, check_point=operation.preserves_domain,
                                              variable=variable, outward=outward, model=model) as (formal_locals, bindings):
                operand = self.visit(node.arguments[0], scope, formal_locals)
        finally:
            self.domain_checks = checks
        self._homogeneous_operand(operand, node.arguments[0])
        operands = ()
        arguments = (formal_locals[variable.identifier].number,) if variable is not None else ()
        if replacement is not None:
            arguments += (replacement.number,)
            operands = (replacement,)
        formals = tuple(bindings)
        if variable is not None and arguments[0] not in bindings:
            formals += (arguments[0],)
        def transformed(cell: SymbolicValue) -> SymbolicValue:
            result, prepared_formals = self._prepare(
                name, node, scope, (cell.number, *arguments), formals,
                lambda: transform(name, operation, cell.number, arguments, self.budget, node.span),
                lambda number: (number,),
                controls=(cell.dimension, cell.kind, model.dimension, model.kind) if model is not None else (cell.dimension, cell.kind),
                enabled=not isinstance(operand, SymbolicMatrix),
            )
            replacements = {prepared: bindings[formal]() for formal, prepared in zip(formals, prepared_formals, strict=True)
                            if formal in bindings and prepared in result.free_symbols}
            result = substitute_symbols(result, {symbol: value.number for symbol, value in replacements.items()},
                                        self.budget, node.span)
            return self._value(result, node, cell, *operands, *replacements.values(), transformed=True,
                               dimension=cell.dimension, kind=cell.kind, preferred_unit=cell.preferred_unit)

        result = self._map(node, scope, (operand,), transformed, optional=self.optional_cells)
        if checks is not None and operation.preserves_domain:
            for index in range(previous_count, len(checks)):
                guard = checks[index]
                bound = {symbol: binding().number for symbol, binding in bindings.items() if symbol in guard.free_symbols}
                checks[index] = substitute_symbols(guard, bound, self.budget, node.span, preserve_form=True)
        return result

    def _call(self, node: Call, scope: EvaluationContext, local) -> SymbolicResultValue:
        name = node.function.identifier
        if name == "solve":
            return self.solve(node, scope, local, terminal=node is self._terminal_solver)
        if name == "nsolve":
            _fail("nsolve_numeric_only", "nsolve: используйте численное вычисление или присвойте численный результат", node)
        if name in SYMBOLIC_FUNCTIONS or self.matrices and name in _EXTRA_SCALAR_FUNCTIONS:
            return self._builtin(node, scope, local)
        if self.matrices and name in _MATRIX_FUNCTIONS:
            return self._matrix_builtin(node, scope, local)
        builtin = FUNCTIONS.get(name)
        if isinstance(builtin, SymbolicTransformation):
            return self.transformation(node, scope, local)
        if builtin is not None:
            _fail("unsupported_symbolic_operation", f"Функция {name} не поддерживает символьное вычисление", node)
        if name in local:
            _fail("not_callable", f"Параметр {name} нельзя вызвать как функцию", node)
        function = scope.get(name)
        if scope.is_unavailable(name):
            _fail("unavailable_name", f"Функция {name} недоступна после ошибочного определения", node)
        if function is None:
            _fail("unknown_function", f"Неизвестная функция: {name}", node)
        if not isinstance(function, UserFunction):
            _fail("not_callable", f"Имя {name} обозначает значение, а не функцию", node)
        if len(node.arguments) != len(function.parameters):
            _fail("argument_count", f"{name}: ожидается {len(function.parameters)} аргументов, получено {len(node.arguments)}", node)
        with self.budget.call(node.span):
            args = tuple(self.visit(arg, scope, local) for arg in node.arguments)
            try:
                body_key = id(function.body)
                if body_key not in self.budget.checked_bodies:
                    validate_ast(function.body, limits=self.budget.limits)
                    self.budget.checked_bodies.add(body_key)
                body_scope = EvaluationContext(function.captured, _seed_origin=False, _function=function,
                                               _unit_registry=function._unit_registry)
                def call(*values):
                    parameters = (replace(value, parameter=True) if isinstance(value, SymbolicValue) else value
                                  for value in values)
                    bindings = dict(zip(function.parameters, parameters, strict=True))
                    with self._vector_mode(False):
                        result = self.visit(function.body, body_scope, bindings)
                    if self.vectorizing:
                        return self._scalar(result, node)
                    return result

                if self.vectorizing:
                    return self._map(node, scope, args, call, optional=self.optional_cells)
                return call(*args)
            except EngineError as error:
                detail = error.diagnostic
                raise EngineError(Diagnostic(
                    detail.code, f"{name}: {detail.message}", node.span, (name, *detail.function_path),
                )) from error

    def solve(self, node: Call, scope: EvaluationContext, local, *, terminal: bool = False) -> SymbolicMatrix:
        arguments = solve_arguments(node)
        domain = arguments.domain
        if arguments.symbolic:
            if not terminal:
                _fail("solve_symbolic_terminal", "solve: буквенный режим требует отдельный символьный результат →", node)
            scope = EvaluationContext(_seed_origin=False, _unit_registry=scope.unit_registry)
        unknowns = self.equation_unknowns(arguments.declarations, arguments.equations, scope, local, domain=domain)
        variables = tuple(unknown.number for unknown in unknowns)
        bindings = {**local, **{declaration.name.identifier: unknown
                               for declaration, unknown in zip(arguments.declarations, unknowns, strict=True)}}
        operands = _LetterEquationContext(self, domain) if arguments.symbolic else _EquationContext(self, domain)
        equations = tuple(operands.equation_operands(equation, scope, bindings) for equation in arguments.equations)
        parameters = False
        if arguments.symbolic:
            free = {symbol for equation in equations for expr in (
                equation.left, equation.right, *(guard.expression for guard in equation.constraints),
            ) for symbol in expr.free_symbols}
            parameters = not free.issubset(variables)
        if parameters:
            solutions = solve_parameter_equations(
                equations, variables, domain, self.budget, node.span, system=arguments.system,
            )
            if not arguments.system:
                roots = tuple(root for (root,) in solutions)
        elif arguments.system:
            solutions = solve_system(equations, variables, domain, self.budget, node.span)
        else:
            checked, = equations
            roots = solve_equation(checked.left, checked.right, variables[0], domain, checked.constraints, self.budget, node.span)
        if arguments.system:
            cells = tuple(self._equation_root(root, unknown, node)
                          for unknown, row in zip(unknowns, zip(*solutions, strict=True), strict=True) for root in row)
            return SymbolicMatrix(len(variables), len(solutions), cells, formal=parameters)
        check_matrix_size(len(roots), 1, self.budget.limits, node.span)
        cells = tuple(self._equation_root(root, unknowns[0], node) for root in roots)
        return SymbolicMatrix(len(cells), 1, cells, formal=parameters)

    def equation_unknowns(
        self, declarations: tuple[Unknown, ...], equations: tuple[Comparison, ...],
        scope: EvaluationContext, local, *, domain: sp.Set = sp.S.Reals,
        controls: tuple[tuple[SymbolicValue, ...], ...] = (),
    ) -> tuple[SymbolicValue, ...]:
        operation = "nsolve" if controls else "solve"
        probe = (_NumericEquationContext if controls else _EquationContext)(self, domain)
        dimensions = {}
        preferred = {}
        for index, declaration in enumerate(declarations):
            name, annotation = declaration.name, declaration.annotation
            supplied = controls[index] if controls else ()
            typed = next((value for value in supplied if value.dimensional), None)
            unit = None
            if annotation is not None:
                unit = probe._resolve_unit(annotation, scope)
                signature = unit.dimension, unit.kind
            elif typed is not None:
                signature = typed.dimension, typed.kind
                unit = typed.preferred_unit
            elif name.identifier in local:
                previous = local[name.identifier]
                signature = (previous.dimension, previous.kind) if isinstance(previous, SymbolicValue) else None
            else:
                signature = scope.physical_signature(name.identifier)
            if signature is not None:
                _check_equation_unit(*signature, domain is sp.S.Reals, operation, name)
                if (annotation is not None or typed is not None) and any(
                    (value.dimension, value.kind) != signature for value in supplied
                ):
                    _fail("incompatible_dimensions",
                          "nsolve: размерность приближения или границы должна совпадать с неизвестной", name)
            dimensions[name.identifier] = signature[0] if signature is not None else None
            preferred[name.identifier] = unit

        def known(expression, expression_scope, expression_locals):
            value = probe._scalar_visit(expression, expression_scope, expression_locals)
            number = value.number
            rational = (number.p, number.q) if number.is_Rational else None
            return (value.dimension, Fraction(*rational) if rational is not None else None,
                    probe._exact_zero(value))

        unavailable = None
        if None in dimensions.values():
            try:
                dimensions.update(EquationDimensions(
                    self.budget, operation, dimensions, known, probe._resolve_unit,
                ).infer(equations, scope, local))
            except DimensionAnalysisUnavailable as error:
                unavailable = error.expression

        assumptions = {"real": True} if domain is sp.S.Reals else {}
        unknowns = []
        for declaration in declarations:
            name = declaration.name
            dimension = dimensions[name.identifier] or DIMENSIONLESS
            _check_equation_unit(dimension, UnitKind.LINEAR, domain is sp.S.Reals, operation, name)
            unknowns.append(SymbolicValue(sp.Dummy(name.identifier, **assumptions), dimension=dimension,
                                          preferred_unit=preferred[name.identifier]))
        if unavailable is not None:
            # Keep existing valid dimensionless equations when a construct has no inference rule.
            bindings = {**local, **{decl.name.identifier: value
                                   for decl, value in zip(declarations, unknowns, strict=True)}}
            try:
                for equation in equations:
                    probe.equation_operands(equation, scope, bindings)
            except EngineError as error:
                if error.diagnostic.code in {"incompatible_dimensions", "dimensioned_argument",
                                             "invalid_unit_attachment", "invalid_quantity_exponent"}:
                    _fail("solve_unsupported_dimension_analysis",
                          f"{operation}: не удалось определить размерность. Укажите единицы неизвестных явно",
                          unavailable)
                raise
        return tuple(unknowns)

    def _equation_root(self, root: sp.Expr, unknown: SymbolicValue, node: Call) -> SymbolicValue:
        return self._value(root, node, dimension=unknown.dimension, kind=unknown.kind, preferred_unit=unknown.preferred_unit)

    def numeric_equations(
        self, equations: tuple[Comparison, ...], scope: EvaluationContext, variables: dict[str, SymbolicValue],
    ) -> tuple[EquationOperands, ...]:
        operands = _NumericEquationContext(self, sp.S.Reals)
        return tuple(operands.equation_operands(equation, scope, variables) for equation in equations)

    def _scalar_binary(self, operator, left, right, node, lhs, rhs) -> SymbolicValue:
        a, b = left.number, right.number
        dimension, kind, preferred = DIMENSIONLESS, UnitKind.LINEAR, None
        if left.dimensional or right.dimensional:
            arithmetic = QuantityArithmetic(self.budget, CalculationSettings(), node.span)
            left_units = UndefinedValue(left.dimension, left.preferred_unit, left.kind)
            right_units = UndefinedValue(right.dimension, right.preferred_unit, right.kind)
            if operator in ("+", "-"):
                dimension = left.dimension
                kind, preferred = arithmetic._additive_kind(operator, left_units, right_units)
            elif operator == "^":
                if right.dimensional or left.kind in (UnitKind.ABSOLUTE_TEMPERATURE, UnitKind.ANGLE):
                    _fail("invalid_quantity_exponent", "Недопустимая степень физической величины", node)
                dimension = arithmetic._power_dimension(left.dimension, b)
                if b == 1:
                    kind, preferred = left.kind, left.preferred_unit
            else:
                dimension = arithmetic._combine(operator, left.dimension, right.dimension)
                kind, preferred = arithmetic._multiplicative_kind(operator, left_units, right_units)
                if kind is not UnitKind.LINEAR:
                    scalar = b if not right.dimensional else a
                    if scalar.is_real is not True:
                        _fail("invalid_quantity_value", "Масштабирование требует вещественного множителя", node)
                    if kind is UnitKind.ABSOLUTE_TEMPERATURE and scalar.is_nonnegative is not True:
                        _fail("invalid_temperature_operation", "Масштаб абсолютной температуры должен быть неотрицательным", node)
        if self._checking_point and (a.free_symbols or b.free_symbols):
            point_a = self._point_number(a, lhs, required=operator == "^" and b.is_nonnegative is not True)
            point_b = self._point_number(b, rhs, required=operator == "/" or operator == "^" and b.is_number is not True)
            if point_a.is_number and point_b.is_number:
                self.budget.consume(node.span)
                calculate_number(operator, point_a, point_b, self.budget.limits, node.span, self.numeric_precision or 15)
            elif operator == "/" and point_b.is_zero is True:
                raise LocalMathError(Diagnostic("division_by_zero", "Деление на ноль", node.span),
                                     UndefinedValue(dimension, preferred, kind))
        if operator == "/" and b.is_zero is True or (
            operator == "^" and a.is_zero is True and b.is_negative is True
        ):
            raise LocalMathError(Diagnostic("division_by_zero", "Деление на ноль", node.span),
                                 UndefinedValue(dimension, preferred, kind))
        check_arithmetic(operator, a, b, self.budget.limits, node.span)
        if operator == "/":
            self._formal_divisor(b, rhs)
        elif operator == "^" and self.domain_checks is not None and (a.free_symbols or b.free_symbols):
            self.domain_checks.append(sp.Pow(a, b, evaluate=False))
        if operator == "^" and not isinstance(b, sp.Integer) and (a.has(sp.Float) or b.has(sp.Float)):
            result = sp.Pow(a, b, evaluate=False)
        else:
            result = ARITHMETIC[operator](a, b)
        return self._value(result, node, left, right, dimension=dimension, kind=kind, preferred_unit=preferred)

    def _binary(self, node: Binary, scope: EvaluationContext, local) -> SymbolicResultValue:
        operator, lhs, rhs = node.operator, node.left, node.right
        left, right = self.visit(lhs, scope, local), self.visit(rhs, scope, local)
        a_matrix, b_matrix = isinstance(left, SymbolicMatrix), isinstance(right, SymbolicMatrix)

        def scalar(a, b):
            return self._scalar_binary(operator, a, b, node, lhs, rhs)

        if not (a_matrix or b_matrix):
            if self.vectorizing and any(isinstance(value, UndefinedValue) for value in (left, right)):
                return UNDEFINED
            return scalar(self._scalar(left, lhs), self._scalar(right, rhs))
        if self.vectorizing:
            return self._map(node, scope, (left, right), scalar, optional=self.optional_cells)
        if a_matrix and b_matrix and operator in ("+", "-"):
            return self._map(node, scope, (left, right), scalar)
        if a_matrix != b_matrix:
            matrix = left if a_matrix else right
            vector = min(matrix.shape) == 1 and len(matrix.cells) > 1
            if vector and (operator in ("+", "-") or operator == "/" and b_matrix):
                return self._map(node, scope, (left, right), scalar)
            if operator == "*" or operator == "/" and a_matrix:
                if operator == "/" and isinstance(right, SymbolicValue) and right.number.is_zero is True:
                    _fail("division_by_zero", "Деление на ноль", node)
                return self._map(node, scope, (left, right), scalar)
        if any(isinstance(value, SymbolicValue) and value.dimensional for value in (left, right)):
            _fail("unsupported_symbolic_matrix_dimension", "Операция требует численной размерной матрицы", node)
        raw_left = self._raw_matrix(left, node) if a_matrix else self._scalar(left, lhs).number
        raw_right = self._raw_matrix(right, node) if b_matrix else self._scalar(right, rhs).number
        if a_matrix and not b_matrix and operator == "^" and right.approximate:
            _fail("invalid_argument_value", "Показатель матричной степени должен быть точным целым числом", rhs)
        result = self._matrix_arithmetic(node, scope).binary(operator, raw_left, raw_right)
        return self._matrix_result(result, node, left, right)

    def visit(self, node: Expression, scope: EvaluationContext, local) -> SymbolicResultValue:
        self.budget.consume(node.span)
        match node:
            case Number():
                return SymbolicValue(make_number(node, self.budget.limits))
            case Name():
                return self._name(node, scope, local)
            case Group(expression):
                return self.visit(expression, scope, local)
            case MatrixLiteral() if self.matrices:
                return self._matrix_literal(node, scope, local)
            case IndexExpression() if self.matrices:
                return self._index(node, scope, local)
            case Vectorize(expression, optional) if self.matrices:
                with self._vector_mode(True, optional):
                    return self.visit(expression, scope, local)
            case RangeExpression(start, stop, step) if self.vectorizing:
                controls = (start, stop) if step is None else (start, stop, step)
                operands = tuple(self._control_argument(control, scope, local) for control in controls)
                if any(value.dimensional for value in operands):
                    _fail("dimensioned_argument", "Границы и шаг диапазона должны быть безразмерными", node)
                result = numerical_range(self._matrix_arithmetic(node, scope), *(value.number for value in operands))
                return self._matrix_result(result, node, *operands)
            case ConstantReference(identifier):
                constant = builtin_constant(identifier.identifier)
                if constant is None:
                    _fail("unknown_constant", f"Неизвестная константа: {identifier.identifier}", identifier)
                if constant.unit is not None:
                    settings = CalculationSettings(self.numeric_precision or 15)
                    return self.scalar_operand(constant.to_value(settings, self.budget, node.span), node)
                return SymbolicValue(constant.number)
            case AttachUnit(operand, reference) | ConvertUnit(operand, reference):
                unit = self._resolve_unit(reference, scope)
                value = self.visit(operand, scope, local)
                if isinstance(value, SymbolicMatrix) and unit.kind not in (UnitKind.LINEAR, UnitKind.ANGLE):
                    _fail("unsupported_quantity_matrix_kind", "Матрица требует линейную или угловую единицу", reference)
                def apply_unit(cell: SymbolicValue) -> SymbolicValue:
                    if isinstance(node, ConvertUnit):
                        if not cell.dimensional:
                            _fail("invalid_unit_conversion", "Для to() требуется физическая величина", operand)
                        if (cell.dimension, cell.kind) != (unit.dimension, unit.kind):
                            _fail("incompatible_dimensions", "Несовместимая единица результата", reference)
                        return replace(cell, preferred_unit=unit)
                    if cell.dimensional:
                        _fail("invalid_unit_attachment", "У выражения уже есть физическая единица", operand)
                    if unit.kind is UnitKind.ABSOLUTE_TEMPERATURE and cell.number.free_symbols:
                        self._calculus_kind(unit, node)
                    if unit.kind is not UnitKind.LINEAR and not cell.number.free_symbols:
                        quantity = QuantityValue.from_unit(cell.number, unit, budget=self.budget, span=node.span)
                        return self._value(quantity.canonical, node, cell, dimension=unit.dimension, kind=unit.kind,
                                           preferred_unit=unit)
                    self.budget.consume(node.span)
                    return self._value(cell.number * unit.scale, node, cell, dimension=unit.dimension, kind=unit.kind,
                                       preferred_unit=unit)
                def missing(cell):
                    if isinstance(node, AttachUnit) and cell.dimension in (None, DIMENSIONLESS) and cell.kind is UnitKind.LINEAR:
                        return UndefinedValue(unit.dimension, unit, unit.kind)
                    if isinstance(node, ConvertUnit) and (unit.dimension, unit.kind) == (cell.dimension, cell.kind):
                        return replace(cell, preferred_unit=unit)
                    _fail("incompatible_dimensions", "Единица несовместима с размерностью отсутствующего значения", node)

                return self._map(node, scope, (value,), apply_unit, missing=missing)
            case Unary(operator, operand) if operator in ("+", "-"):
                if operator == "-" and isinstance(operand, AttachUnit) and isinstance(operand.operand, Number):
                    unit = self._resolve_unit(operand.unit, scope)
                    if unit.offset:
                        self.budget.consume(operand.span)
                        number = self._scalar_visit(operand.operand, scope, local).number
                        quantity = QuantityValue.from_unit(-number, unit, budget=self.budget, span=node.span)
                        return self.scalar_operand(quantity, node)
                value = self.visit(operand, scope, local)
                def negate(cell: SymbolicValue) -> SymbolicValue:
                    if cell.kind is UnitKind.ABSOLUTE_TEMPERATURE:
                        _fail("invalid_temperature_operation", "Отрицание абсолютной температуры недопустимо", node)
                    return self._value(-cell.number, node, cell, dimension=cell.dimension, kind=cell.kind,
                                       preferred_unit=cell.preferred_unit)
                return value if operator == "+" else self._map(node, scope, (value,), negate)
            case Binary(operator, _, _) if operator in ARITHMETIC:
                return self._binary(node, scope, local)
            case Call():
                return self._call(node, scope, local)
            case Derivative():
                return self.derivative(node, scope, local)
            case Integral():
                return self.integral(node, scope, local)
            case Limit():
                return self.limit(node, scope, local)
            case DiscreteRange():
                return self.discrete_range(node, scope, local)
            case _:
                self._unsupported_operand(node)


def _check_equation_unit(dimension: Dimension, kind: UnitKind, real: bool, operation: str, node: Expression) -> None:
    if kind is not UnitKind.LINEAR:
        _fail(f"{operation}_unsupported_units", f"{operation}: допустимы только линейные мультипликативные единицы", node)
    if not real and dimension != DIMENSIONLESS:
        _fail("solve_unsupported_units", "solve: размерные уравнения решаются в действительной области", node)


class _EquationContext(SymbolicContext):
    """Track scalar operand domains before symbolic simplification can erase them."""

    def __init__(self, parent: SymbolicContext, domain: sp.Set):
        super().__init__(parent.budget, allow_free_names=parent.allow_free_names,
                         numeric_precision=parent.numeric_precision, matrices=True)
        self._points.update(parent._points)
        self.real_domain = domain is sp.S.Reals
        self.constraints: list[EquationConstraint] = []

    operation = "solve"

    def equation_operands(self, equation: Comparison, scope: EvaluationContext, local) -> EquationOperands:
        start = len(self.constraints)
        left = self._scalar_visit(equation.left, scope, local)
        right = self._scalar_visit(equation.right, scope, local)
        left, right = self._compatible_operands(left, right, equation)
        return EquationOperands(left.number, right.number, tuple(self.constraints[start:]),
                                minimum_source_digits((left.significant_digits, right.significant_digits)))

    def _compatible_operands(self, left: SymbolicValue, right: SymbolicValue, node: Expression):
        self.budget.consume(node.span)
        if left.dimension != right.dimension:
            # Only exact dimensionless zero can take the dimension of its
            # counterpart. A typed zero keeps its original dimension.
            if self._exact_zero(left):
                left = replace(left, dimension=right.dimension, preferred_unit=right.preferred_unit)
            elif self._exact_zero(right):
                right = replace(right, dimension=left.dimension, preferred_unit=left.preferred_unit)
            else:
                _fail("incompatible_dimensions", f"{self.operation}: выражения должны иметь совместимые размерности", node)
        return left, right

    @staticmethod
    def _exact_zero(value: SymbolicValue) -> bool:
        return (not value.dimensional and value.number is sp.S.Zero and not value.approximate
                and not value.explicit_approximation and value.significant_digits is None)

    def _require(self, expression: sp.Expr, allowed: sp.Set, node: Expression) -> None:
        self.budget.consume(node.span)
        membership = allowed.contains(expression)
        if membership is sp.S.false:
            self._outside_domain(node)
        if membership is not sp.S.true:
            self.constraints.append(EquationConstraint(expression, allowed, node.span))

    def _unsupported_operand(self, node: Expression) -> NoReturn:
        _fail("solve_unavailable", "solve: не удалось построить точное скалярное уравнение", node)

    def _outside_domain(self, node: Expression) -> NoReturn:
        _fail("solve_no_solutions", "solve: в выбранной области нет решений", node)

    def _check_coefficient(self, cell: SymbolicValue, node: Expression) -> None:
        if cell.approximate or cell.explicit_approximation or cell.significant_digits is not None:
            _fail("solve_approximate_coefficients", "solve: уравнение требует точных коэффициентов", node)

    def _resolve_unit(self, reference, scope: EvaluationContext) -> Unit:
        unit = super()._resolve_unit(reference, scope)
        _check_equation_unit(unit.dimension, unit.kind, self.real_domain, self.operation, reference)
        return unit

    def _formal_divisor(self, number: sp.Expr, node: Expression) -> None:
        self._require(number, NONZERO, node)

    def visit(self, node: Expression, scope: EvaluationContext, local) -> SymbolicResultValue:
        if isinstance(node, (Derivative, Integral, Limit, DiscreteRange)):
            self._unsupported_operand(node)
        if isinstance(node, Call) and (node.function.identifier == "solve"
                                       or node.function.identifier in SYMBOLIC_TRANSFORMATIONS):
            self._unsupported_operand(node)
        value = super().visit(node, scope, local)
        cells = value.cells if isinstance(value, SymbolicMatrix) else (value,)
        for cell in cells:
            self.budget.consume(node.span)
            if isinstance(cell, SymbolicValue):
                _check_equation_unit(cell.dimension, cell.kind, self.real_domain, self.operation, node)
                self._check_coefficient(cell, node)
        if isinstance(node, Name) and isinstance(value, SymbolicValue):
            return replace(value, number=self._point_number(value.number, node, required=False))
        return value

    def _scalar_binary(self, operator, left, right, node, lhs, rhs) -> SymbolicValue:
        if operator in ("+", "-") and left.dimension != right.dimension:
            left, right = self._compatible_operands(left, right, node)
        base, exponent = left.number, right.number
        if operator == "/" and exponent.is_zero is True:
            self._require(exponent, NONZERO, rhs)
        elif operator == "^":
            self._power_domain(base, exponent, node)
        return super()._scalar_binary(operator, left, right, node, lhs, rhs)

    def _power_domain(self, base: sp.Expr, exponent: sp.Expr, node: Expression) -> None:
        if exponent.is_zero is True or base.is_positive is True:
            return
        if self.real_domain and exponent.is_integer is not True:
            if exponent.free_symbols and base.is_nonnegative is not True:
                self._unsupported_operand(node)
            if exponent.is_nonnegative is True:
                self._require(base, NONNEGATIVE, node)
            elif exponent.is_negative is True:
                self._require(base, POSITIVE, node)
            else:
                self._unsupported_operand(node)
        elif exponent.is_nonnegative is not True:
            if exponent.is_number or base.is_zero is False:
                self._require(base, NONZERO, node)
            else:
                self._unsupported_operand(node)

    def _scalar_builtin(self, node: Call, builtin: BuiltinFunction, operands: tuple[SymbolicValue, ...]) -> SymbolicValue:
        name = node.function.identifier
        argument = operands[0].number
        if name in ("ln", "log", "log10", "log2"):
            self._require(argument, POSITIVE if self.real_domain else NONZERO, node)
        elif name == "sqrt" and self.real_domain:
            self._require(argument, NONNEGATIVE, node)
        elif name in ("tan", "cot", "tanh", "coth"):
            denominator = {"tan": sp.cos, "cot": sp.sin, "tanh": sp.cosh, "coth": sp.sinh}[name]
            self._require(denominator(argument), NONZERO, node)
        elif name in ("atanh", "acoth"):
            self._require(argument - 1, NONZERO, node)
            self._require(argument + 1, NONZERO, node)
        elif name == "atan2":
            self._require(argument**2 + operands[1].number**2, NONZERO, node)
        if name == "root":
            degree = operands[1].number
            validate_scalar_call(name, (argument, degree), node.span)
            if degree.is_even is True and self.real_domain:
                self._require(argument, NONNEGATIVE, node)
            if degree.is_odd is True and argument.is_nonnegative is not True and argument.is_negative is not True:
                if argument.is_real is not True:
                    self._unsupported_operand(node)
                result = super()._scalar_builtin(node, builtin, operands)
                return self._value(sp.real_root(argument, degree), node, result, dimension=result.dimension)
        return super()._scalar_builtin(node, builtin, operands)


class _LetterEquationContext(_EquationContext):
    def _name(self, node: Name, scope: EvaluationContext, local) -> SymbolicResultValue:
        value = super()._name(node, scope, local)
        if self.real_domain and node.identifier not in local:
            return SymbolicValue(sp.Symbol(node.identifier, real=True))
        return value

    def _scalar_builtin(self, node: Call, builtin: BuiltinFunction, operands: tuple[SymbolicValue, ...]) -> SymbolicValue:
        name, argument = node.function.identifier, operands[0].number
        if self.real_domain:
            if name in ("asin", "acos"):
                self._require(1 - argument**2, NONNEGATIVE, node)
            elif name == "acosh":
                self._require(argument - 1, NONNEGATIVE, node)
            elif name == "atanh":
                self._require(1 - argument**2, POSITIVE, node)
            elif name == "acoth":
                self._require(argument**2 - 1, POSITIVE, node)
        return super()._scalar_builtin(node, builtin, operands)


class _NumericEquationContext(_EquationContext):
    operation = "nsolve"

    def _outside_domain(self, node: Expression) -> NoReturn:
        _fail("nsolve_domain", "nsolve: выражение не определено в действительной области поиска", node)

    def _unsupported_operand(self, node: Expression) -> NoReturn:
        _fail("nsolve_invalid_argument", "nsolve: требуется поддерживаемое действительное скалярное выражение", node)

    def _check_coefficient(self, cell: SymbolicValue, node: Expression) -> None:
        if cell.number.is_real is False:
            self._outside_domain(node)

    def visit(self, node: Expression, scope: EvaluationContext, local) -> SymbolicResultValue:
        value = super().visit(node, scope, local)
        # Use the exact value of each stored Float while constructing the equation.
        # Arithmetic at a sample must not inherit the precision of one coefficient.
        if isinstance(value, SymbolicValue) and value.number.has(sp.Float):
            number = stored_number(value.number)
            check_number(number, self.budget.limits, node.span)
            return replace(value, number=number)
        if isinstance(value, SymbolicMatrix):
            cells = tuple(replace(cell, number=stored_number(cell.number))
                          if isinstance(cell, SymbolicValue) and cell.number.has(sp.Float) else cell
                          for cell in value.cells)
            for cell in cells:
                if isinstance(cell, SymbolicValue):
                    check_number(cell.number, self.budget.limits, node.span)
            return replace(value, cells=cells)
        return value

    def _power_domain(self, base: sp.Expr, exponent: sp.Expr, node: Expression) -> None:
        if exponent.free_symbols and exponent.is_integer is not True:
            self._require(base, POSITIVE, node)
            return
        super()._power_domain(base, exponent, node)

    def _scalar_binary(self, operator, left, right, node, lhs, rhs) -> SymbolicValue:
        base, exponent = left.number, right.number
        if operator == "^" and exponent.free_symbols and exponent.is_integer is not True:
            if left.dimensional or right.dimensional:
                _fail("invalid_quantity_exponent", "Переменный показатель требует безразмерного основания и показателя", node)
            self._power_domain(base, exponent, node)
            # Trial points are stored binary rationals. A variable exponent on
            # a positive base need not construct a radical of that degree.
            self.budget.before_builtin("exp", (exponent,), node.span)
            return self._value(sp.exp(exponent * sp.log(base)), node, left, right)
        return super()._scalar_binary(operator, left, right, node, lhs, rhs)

    def _scalar_builtin(self, node: Call, builtin: BuiltinFunction, operands: tuple[SymbolicValue, ...]) -> SymbolicValue:
        name, argument = node.function.identifier, operands[0].number
        if name in ("asin", "acos"):
            self._require(1 - sp.Abs(argument), NONNEGATIVE, node)
        elif name == "acosh":
            self._require(argument - 1, NONNEGATIVE, node)
        elif name == "atanh":
            self._require(1 - sp.Abs(argument), POSITIVE, node)
        elif name == "acoth":
            self._require(sp.Abs(argument) - 1, POSITIVE, node)
        elif name in ("sign", "acot", "arg") or name == "atan2" and operands[1].number.is_positive is not True:
            self._require(argument, NONZERO, node)
        return super()._scalar_builtin(node, builtin, operands)


def evaluate_symbolic(node: SymbolicResult, scope: EvaluationContext, budget: EvaluationBudget) -> SymbolicValue | SymbolicMatrix | SymbolicUndefined:
    budget.consume(node.span)
    expression = node.expression
    if isinstance(node.transformation, Name):
        expression = Call(node.transformation, (expression,), span=node.transformation.span)
    elif isinstance(node.transformation, Call):
        expression = Call(node.transformation.function, (expression, *node.transformation.arguments),
                          span=node.transformation.span)
    context = SymbolicContext(budget, matrices=True)
    if isinstance(node.transformation, Call) and node.transformation.function.identifier in SERIES_TRANSFORMATIONS:
        budget.consume(expression.span)
        result = context.transformation(expression, scope, {}, terminal_series=expression.function.identifier == "series")
        return context._finish_coordinates(replace(result, formal=context.formal)) if not isinstance(result, UndefinedValue) else SymbolicUndefined()
    if node.transformation is None:
        unwrapped = expression
        while isinstance(unwrapped, Group):
            budget.consume(unwrapped.span)
            unwrapped = unwrapped.expression
        if unwrapped == Name("undefined"):
            _fail("reserved_name", "Зарезервированное имя: undefined", unwrapped)
        if isinstance(unwrapped, Limit):
            budget.consume(unwrapped.span)
            return context._finish_coordinates(context.limit(unwrapped, scope, {}, terminal=True))
        if isinstance(unwrapped, Call) and unwrapped.function.identifier == "solve":
            context._terminal_solver = unwrapped
    result = context.visit(expression, scope, {})
    return context._finish_coordinates(replace(result, formal=result.formal or context.formal)) if not isinstance(result, UndefinedValue) else SymbolicUndefined()

"""Explicit operations on typed values; user strings never become executable Python."""

from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import replace
from enum import Enum, auto
from typing import NoReturn, TypeAlias

import sympy as sp

from equaxis.units import DIMENSIONLESS, ParsedUnit, QuantityValue, UnitDefinition, UnitKind, parse_unit
from equaxis.units.constants import BuiltinConstant, builtin_constant
from equaxis.units.parser import offset_unit_span

from .ast import (
    Assignment, AttachUnit, Binary, Boolean, Call, Comparison, ConstantReference, ConvertUnit, Derivative, DiscreteRange, Integral, Limit, Expression, Factorial, FunctionDefinition,
    Group, infinity_sign, IndexAssignment, IndexExpression, MatrixLiteral, Name, Number, NumericResult, Statement, SymbolicResult, Unary,
    UnitDefinitionStatement, UnitReference, RangeExpression, Vectorize,
)
from .context import (
    Binding, BooleanValue, EvaluationContext, Matrix, MatrixValue, ORIGIN_NAME, QuantityMatrixValue,
    ScalarValue, UserFunction, Value, formal_symbol_argument, require_defined, validate_origin,
)
from .diagnostics import Diagnostic, EngineError, LocalMathError
from .discrete_range import finite_indices, integer_bound
from .elementwise import collect_cells, map_cells
from .equation import NumericalSolveArguments, check_initial_size, nsolve_arguments, solve_arguments
from .functions import (
    AUTO_ELEMENTWISE, EXPLICIT_ELEMENTWISE, FUNCTIONS, BuiltinFunction, MatrixBuiltinFunction,
    SymbolicTransformation, resolve_function,
)
from .limits import (
    ARITHMETIC, DEFAULT_LIMITS, EvaluationBudget, EvaluationLimits, check_number,
    check_matrix_size, check_precision, make_number, calculation_limits,
)
from .matrix_arithmetic import MatrixArithmetic, matrix_index
from .numerical_equation import find_root, find_system_root
from .numerics import calculate_number, compare_numbers, is_finite_number, retain_float, stored_number
from .quantity_arithmetic import Numeric, QuantityArithmetic, numeric_number, source_digits
from .quantity_matrix_arithmetic import MATRIX_TYPES, QuantityMatrixArithmetic
from .scalar_value import has_explicit_approximation, minimum_source_digits, raw_number, with_source_precision
from .settings import CalculationSettings, ComputationMode
from .symbolic import SymbolicContext, SymbolicUndefined, SymbolicValue, evaluate_symbolic
from .symbolic_matrix import SymbolicMatrix
from .symbolic_transformations import evaluate_transformed_number
from .validation import validate_ast
from .vector_arithmetic import scalar_vector_operation
from .undefined import UNDEFINED, UndefinedValue


_Evaluated: TypeAlias = Numeric | BooleanValue | Matrix


class _VectorMode(Enum):
    STRICT = auto()
    OPTIONAL = auto()
    CELL = auto()
    STRICT_CELL = auto()


_ARRAY_MODES = (_VectorMode.STRICT, _VectorMode.OPTIONAL)
_CELL_MODES = (_VectorMode.CELL, _VectorMode.STRICT_CELL)
_structural: ContextVar[bool] = ContextVar("structural_evaluation", default=False)
_STRUCTURAL_ARGUMENTS = {
    "zeros": (0, 1), "ones": (0, 1), "identity": (0,), "fill": (0, 1),
    "reshape": (1, 2), "row": (1,), "col": (1,), "submatrix": (1, 2, 3, 4),
    "range": (0, 1, 2), "round": (1,), "root": (1,), "factorial": (0,), "binomial": (0, 1),
}


def _fail(code: str, message: str, node: Statement | UnitReference) -> NoReturn:
    raise EngineError(Diagnostic(code, message, node.span))


def evaluate(
    node: Statement,
    context: Mapping[str, Binding] | EvaluationContext | None = None,
    *,
    settings: CalculationSettings = CalculationSettings(),
    limits: EvaluationLimits = DEFAULT_LIMITS,
    _budget: EvaluationBudget | None = None,
    _assigned_values: list[Value] | None = None,
) -> Binding | UnitDefinition | SymbolicValue | SymbolicMatrix | SymbolicUndefined:
    """Return a computed value or definition without modifying the supplied context."""
    limits = calculation_limits(settings, limits) if _budget is None else limits
    try:
        validate_ast(node, limits=limits)
        output_marker = node if isinstance(node, NumericResult) else None
        if isinstance(node, NumericResult):
            node = node.expression
        check_precision(settings.precision, limits, node.span)
        scope = context if isinstance(context, EvaluationContext) else EvaluationContext(context)
        budget = EvaluationBudget(limits) if _budget is None else _budget
        budget.settings = settings
        if isinstance(node, SymbolicResult):
            return evaluate_symbolic(node, scope, budget)
        budget.preserve_float = settings.mode is not ComputationMode.EXACT
        if output_marker is not None and not isinstance(node, (Assignment, IndexAssignment)):
            budget.consume(output_marker.span)
        if isinstance(node, FunctionDefinition):
            return _define_function(node, scope, budget)
        if isinstance(node, UnitDefinitionStatement):
            return _define_unit(node, scope, settings, budget)
        if isinstance(node, IndexAssignment) and (_assigned_values is not None or output_marker is not None):
            budget.consume(node.span)
            updated, assigned = _index_assignment(node, scope, settings, budget)
            result = _value(updated, node, settings, limits)
            cell = _value(assigned, node.expression, settings, limits)
            if _assigned_values is not None:
                _assigned_values.append(cell)
            else:
                result = cell
        elif isinstance(node, Assignment) and node.target.identifier == ORIGIN_NAME:
            result = _value(_evaluate_structural(node, scope, settings, budget), node, settings, limits)
        else:
            result = _value(_evaluate(node, scope, settings, budget), node, settings, limits)
        if isinstance(node, Assignment) and node.target.identifier == ORIGIN_NAME:
            validate_origin(result, node.expression.span)
        return result
    except RecursionError as error:
        raise EngineError(Diagnostic("expression_too_deep", "Выражение слишком глубоко вложено", node.span)) from error
    except (ArithmeticError, ValueError, TypeError) as error:
        raise EngineError(Diagnostic("numeric_error", str(error), node.span)) from error


def _value(value: _Evaluated, node: Statement, settings: CalculationSettings, limits: EvaluationLimits) -> Value:
    if isinstance(value, (BooleanValue, MatrixValue, QuantityMatrixValue, QuantityValue, UndefinedValue)):
        return value
    _check_scalar(raw_number(value), node, settings, limits)
    if isinstance(value, ScalarValue):
        return replace(value, settings=settings, limits=limits)
    return ScalarValue(value, settings=settings, limits=limits)


def _check_scalar(
    value: sp.Expr, node: Statement, settings: CalculationSettings, limits: EvaluationLimits,
) -> None:
    check_number(value, limits, node.span)
    if not is_finite_number(value, precision=settings.precision):
        _fail("numeric_error", "Результат не является конечным числом", node)


def _variable(name: Name, context: EvaluationContext) -> Value:
    binding = context.get(name.identifier)
    if binding is None:
        _fail("undefined_name", f"Неопределённое имя: {name.identifier}", name)
    if isinstance(binding, UserFunction):
        _fail("function_as_value", f"Функция {name.identifier} требует вызова", name)
    return binding


def _user_function(call: Call, context: EvaluationContext) -> UserFunction:
    name = call.function.identifier
    binding = context.get(name)
    if binding is None:
        _fail("unknown_function", f"Неизвестная функция: {name}", call)
    if not isinstance(binding, UserFunction):
        _fail("not_callable", f"Имя {name} обозначает значение, а не функцию", call)
    return binding


def _resolve_unit(reference: UnitReference, context: EvaluationContext, budget: EvaluationBudget) -> ParsedUnit:
    try:
        return parse_unit(reference.source, registry=context.unit_registry, budget=budget)
    except EngineError as error:
        local, position = error.diagnostic.span, reference.span
        if local is None or position is None:
            raise
        raise EngineError(replace(error.diagnostic, span=offset_unit_span(local, position))) from error


def _constant(node: ConstantReference, budget: EvaluationBudget) -> BuiltinConstant:
    budget.consume(node.span)
    constant = builtin_constant(node.identifier.identifier)
    if constant is None:
        _fail("unknown_constant", f"Неизвестная константа: {node.identifier.identifier}", node.identifier)
    return constant


def _define_unit(
    node: UnitDefinitionStatement, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
) -> UnitDefinition:
    name = node.target.identifier
    context.unit_registry.check_new_name(name, node.target.span)
    # Building the next immutable registry requires visiting all current entries.
    budget.consume(node.span, len(context.unit_registry.units) + 1)
    value = _evaluate_structural(node.expression, context, settings, budget)
    if (
        not isinstance(value, QuantityValue) or value.kind is not UnitKind.LINEAR
        or value.significant_digits is not None or value.canonical.has(sp.Float)
        or value.canonical.is_positive is not True
    ):
        _fail("invalid_user_unit", "Единица требует положительный точный линейный масштаб", node.expression)
    try:
        return UnitDefinition(name, name, name, value.dimension, value.canonical)
    except EngineError as error:
        raise EngineError(replace(error.diagnostic, span=node.expression.span)) from error


def _define_function(node: FunctionDefinition, context: EvaluationContext, budget: EvaluationBudget) -> UserFunction:
    target = node.target.identifier
    parameters = tuple(parameter.identifier for parameter in node.parameters)
    captures: set[str] = set()
    pending = [(node.body, frozenset(parameters))]
    while pending:
        expression, local_names = pending.pop()
        children = ()
        match expression:
            case Name(identifier):
                if identifier not in local_names:
                    _variable(expression, context)
                    captures.add(identifier)
            case Derivative(_, operand, variable, point, order):
                identifier = formal_symbol_argument(variable, allow_unit=True).identifier
                if isinstance(variable, AttachUnit):
                    _resolve_unit(variable.unit, context, budget)
                if point is None and identifier not in local_names:
                    # The binding is optional until the differentiated result needs it.
                    context.get(identifier)
                    captures.add(identifier)
                pending.append((operand, local_names | {identifier}))
                children = tuple(child for child in (point, order) if child is not None)
            case Integral(operand, variable, bounds):
                identifier = formal_symbol_argument(variable, allow_unit=True).identifier
                if isinstance(variable, AttachUnit):
                    _resolve_unit(variable.unit, context, budget)
                elif not bounds or all(infinity_sign(bound) for bound in bounds):
                    if identifier not in local_names:
                        context.get(identifier)
                        captures.add(identifier)
                pending.append((operand, local_names | {identifier}))
                children = tuple(bound for bound in bounds or () if not infinity_sign(bound))
            case Limit(operand, variable, point, _) | DiscreteRange(_, operand, variable, point, _):
                identifier = formal_symbol_argument(variable, allow_unit=isinstance(expression, Limit)).identifier
                if isinstance(variable, AttachUnit):
                    _resolve_unit(variable.unit, context, budget)
                elif isinstance(expression, Limit) and infinity_sign(point) and identifier not in local_names:
                    context.get(identifier)
                    captures.add(identifier)
                pending.append((operand, local_names | {identifier}))
                bounds = (point,) if isinstance(expression, Limit) else (point, expression.upper)
                children = tuple(bound for bound in bounds if not infinity_sign(bound))
            case Call(Name("solve" | "nsolve" as solver), _):
                arguments = solve_arguments(expression) if solver == "solve" else nsolve_arguments(expression)
                solve_locals = local_names | {declaration.name.identifier for declaration in arguments.declarations}
                for declaration in arguments.declarations:
                    if declaration.annotation is not None:
                        _resolve_unit(declaration.annotation, context, budget)
                    elif declaration.name.identifier not in local_names:
                        identifier = declaration.name.identifier
                        if context.physical_signature(identifier) is not None:
                            captures.add(identifier)
                pending.extend((equation, solve_locals) for equation in reversed(arguments.equations))
                if isinstance(arguments, NumericalSolveArguments):
                    children = arguments.controls if isinstance(arguments.controls, tuple) else (arguments.controls,)
            case Call(Name(identifier), arguments):
                if identifier == target:
                    _fail("recursive_function", f"Самовызов функции {target} пока не поддерживается", expression)
                if identifier in local_names:
                    _fail("not_callable", f"Параметр {identifier} нельзя вызвать как функцию", expression)
                builtin = FUNCTIONS.get(identifier)
                if isinstance(builtin, SymbolicTransformation):
                    resolve_function(identifier, len(arguments), expression.span)
                    if builtin.binds_symbol:
                        declaration = arguments[1]
                        variable = formal_symbol_argument(declaration, allow_unit=True)
                        if isinstance(declaration, AttachUnit):
                            _resolve_unit(declaration.unit, context, budget)
                        if builtin.uses_outward_symbol and variable.identifier not in local_names:
                            context.get(variable.identifier)
                            captures.add(variable.identifier)
                        pending.extend((argument, local_names) for argument in reversed(arguments[2:]))
                        pending.append((arguments[0], local_names | {variable.identifier}))
                        continue
                elif builtin is None:
                    _user_function(expression, context)
                    captures.add(identifier)
                elif isinstance(builtin, MatrixBuiltinFunction) and builtin.uses_origin:
                    _index_origin(context, expression)
                    captures.add(ORIGIN_NAME)
                children = arguments
            case Binary(_, left, right) | Comparison(_, left, right):
                children = (left, right)
            case RangeExpression(start, stop, step):
                children = (start, stop) if step is None else (start, stop, step)
            case MatrixLiteral(_, _, elements):
                children = elements
            case IndexExpression(base, indices):
                _index_origin(context, expression)
                captures.add(ORIGIN_NAME)
                children = (base, *indices)
            case Group(operand) | Vectorize(operand) | Factorial(operand) | Unary(_, operand):
                children = (operand,)
            case AttachUnit(operand, unit) | ConvertUnit(operand, unit):
                _resolve_unit(unit, context, budget)
                children = (operand,)
            case ConstantReference():
                _constant(expression, budget)
        pending.extend((child, local_names) for child in reversed(children))
    return UserFunction(parameters, node.body, context.snapshot(captures), _unit_registry=context.unit_registry,
                        _snapshot_captures=True)


def _call_user_function(
    call: Call, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
    *, elementwise: _VectorMode | None = None,
) -> _Evaluated:
    function = _user_function(call, context)
    expected = len(function.parameters)
    count = len(call.arguments)
    name = call.function.identifier
    if count != expected:
        _fail("argument_count", f"{name}: ожидается {expected} аргументов, получено {count}", call)
    def invoke(arguments: tuple[Value, ...], *, cell_mode=None) -> _Evaluated:
        local_context = function.call_context(arguments)
        try:
            body_key = id(function.body)
            if body_key not in budget.checked_bodies:
                validate_ast(function.body, limits=budget.limits)
                budget.checked_bodies.add(body_key)
            value = _value(
                _evaluate(function.body, local_context, settings, budget, elementwise=cell_mode),
                function.body, settings, budget.limits,
            )
        except EngineError as error:
            diagnostic = error.diagnostic
            # The caller's result must refer to positions in the caller's source.
            raise EngineError(Diagnostic(
                diagnostic.code, f"{name}: {diagnostic.message}", call.span, (name, *diagnostic.function_path),
            )) from error
        return with_source_precision(value.number, value.significant_digits, settings, budget.limits,
                                     explicit_approximation=value.explicit_approximation) if isinstance(value, ScalarValue) else value

    with budget.call(call.span):
        arguments = tuple(
            _value(_evaluate(argument, context, settings, budget, elementwise=elementwise),
                   argument, settings, budget.limits)
            for argument in call.arguments
        )
        if elementwise in _ARRAY_MODES and any(isinstance(value, MATRIX_TYPES) for value in arguments):
            cell_mode = None
            if elementwise is _VectorMode.OPTIONAL:
                cell_mode = _VectorMode.CELL
            elif budget.preserve_float:
                cell_mode = _VectorMode.STRICT_CELL

            def invoke_cell(*cells: Numeric | BooleanValue) -> Numeric:
                values = tuple(_value(cell, call, settings, budget.limits) for cell in cells)
                result = invoke(values, cell_mode=cell_mode)
                if isinstance(result, (*MATRIX_TYPES, BooleanValue)):
                    _fail("invalid_vectorized_result", f"{name}: ожидается числовой скалярный результат", call)
                return result

            return map_cells(
                arguments, invoke_cell, QuantityMatrixArithmetic(budget, settings, call.span), context,
            )
        return invoke(arguments, cell_mode=elementwise if elementwise in _CELL_MODES else None)


def _number(value: _Evaluated, node: Statement) -> sp.Expr:
    require_defined(value, node.span)
    if isinstance(value, QuantityValue):
        _fail("dimensioned_argument", "Ожидается безразмерное число", node)
    return numeric_number(_numeric(value, node))


def _numeric(value: _Evaluated, node: Statement) -> Numeric:
    if isinstance(value, BooleanValue):
        _fail("invalid_argument_type", "Ожидается число, получено логическое значение", node)
    if isinstance(value, MATRIX_TYPES):
        _fail("invalid_argument_type", "Ожидается скалярное число, получена матрица", node)
    return value


def _boolean(value: _Evaluated, node: Statement) -> bool:
    require_defined(value, node.span)
    if isinstance(value, BooleanValue):
        return value.boolean
    if isinstance(value, ScalarValue) and not value.is_approximate:
        value = value.number
    if value is sp.S.Zero or value is sp.S.One:
        return value is sp.S.One
    _fail("invalid_argument_type", "Ожидается логическое значение или точное безразмерное число 0 либо 1", node)


def _compare(
    node: Comparison, left: _Evaluated, right: _Evaluated, precision: int, budget: EvaluationBudget,
) -> BooleanValue:
    require_defined(left, node.span)
    require_defined(right, node.span)
    operation = node.operator
    equality = operation in ("==", "!=")
    if isinstance(left, QuantityMatrixValue) or isinstance(right, QuantityMatrixValue):
        if not (equality and isinstance(left, MATRIX_TYPES) and isinstance(right, MATRIX_TYPES)):
            _fail("incompatible_comparison", "Для матриц доступны только == и != между двумя матрицами", node)
        arithmetic = QuantityMatrixArithmetic(budget, CalculationSettings(precision), node.span)
        same = arithmetic.equal(left, right)
        return BooleanValue(same if operation == "==" else not same)
    if isinstance(left, QuantityValue) or isinstance(right, QuantityValue):
        if isinstance(left, (BooleanValue, MatrixValue)) or isinstance(right, (BooleanValue, MatrixValue)):
            _fail("incompatible_comparison", "Физическую величину можно сравнивать только с числовой величиной", node)
        arithmetic = QuantityArithmetic(budget, CalculationSettings(precision), node.span)
        return BooleanValue(arithmetic.compare(operation, left, right))
    if isinstance(left, MatrixValue) or isinstance(right, MatrixValue):
        if not (equality and isinstance(left, MatrixValue) and isinstance(right, MatrixValue)):
            _fail("incompatible_comparison", "Для матриц доступны только == и != между двумя матрицами", node)
        same = MatrixArithmetic(budget, node.span, precision).equal(left.matrix, right.matrix)
        return BooleanValue(same if operation == "==" else not same)
    if isinstance(left, BooleanValue) or isinstance(right, BooleanValue):
        if equality and isinstance(left, BooleanValue) and isinstance(right, BooleanValue):
            same = left.boolean == right.boolean
            return BooleanValue(same if operation == "==" else not same)
        _fail("incompatible_comparison", "Сравнение требует два числа или два логических значения для == и !=", node)

    return BooleanValue(compare_numbers(operation, raw_number(left), raw_number(right), node.span, precision))


def _binary(
    node: Binary, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
    *, elementwise: _VectorMode | None = None,
) -> Numeric | Matrix:
    if node.operator not in ARITHMETIC:
        _fail("unsupported_operation", "Неизвестная операция", node)
    left = _evaluate(node.left, context, settings, budget, elementwise=elementwise)
    a = left if isinstance(left, MATRIX_TYPES) else _numeric(left, node.left)
    right = _evaluate(node.right, context, settings, budget, elementwise=elementwise)
    b = right if isinstance(right, MATRIX_TYPES) else _numeric(right, node.right)
    if isinstance(a, MATRIX_TYPES) or isinstance(b, MATRIX_TYPES):
        if elementwise in _ARRAY_MODES:
            return map_cells(
                (a, b), lambda left, right: _scalar_binary(node, left, right, settings, budget),
                QuantityMatrixArithmetic(budget, settings, node.span), context,
                allow_undefined=elementwise is _VectorMode.OPTIONAL,
            )
        lhs_matrix, rhs_matrix = isinstance(a, MATRIX_TYPES), isinstance(b, MATRIX_TYPES)
        has_missing = any(isinstance(value, UndefinedValue) or getattr(value, "undefined_indices", ())
                          for value in (a, b))
        if has_missing and (
            lhs_matrix and rhs_matrix and node.operator in ("+", "-")
            or lhs_matrix != rhs_matrix and (
                node.operator == "*" or node.operator == "/" and lhs_matrix
            )
        ):
            return map_cells(
                (a, b), lambda left, right: _scalar_binary(node, left, right, settings, budget),
                QuantityMatrixArithmetic(budget, settings, node.span), context,
            )
        added = scalar_vector_operation(node.operator, a, b, settings, budget, node.span)
        if added is not None:
            return added
        if any(
            isinstance(value, (QuantityMatrixValue, QuantityValue, UndefinedValue))
            or isinstance(value, (MatrixValue, ScalarValue)) and value.significant_digits is not None
            or isinstance(value, ScalarValue) and value.explicit_approximation
            or getattr(value, "undefined_indices", ())
            for value in (a, b)
        ):
            return QuantityMatrixArithmetic(budget, settings, node.span).binary(node.operator, a, b)
        matrix = MatrixArithmetic(budget, node.span, settings.precision).binary(
            node.operator, a.matrix if isinstance(a, MatrixValue) else a, b.matrix if isinstance(b, MatrixValue) else b,
        )
        return MatrixValue(matrix, settings=settings, limits=budget.limits)
    result = _scalar_binary(node, a, b, settings, budget)
    if (node.operator == "/" and settings.mode is ComputationMode.FAST and not _structural.get()
            and isinstance(a, sp.Rational) and isinstance(b, sp.Rational)
            and isinstance(result, sp.Rational) and result.q != 1):
        backend = _numeric_backend(node, settings, budget)
        rounded = backend.rational_division(result, budget.limits, node.span)
        if rounded is not None:
            return rounded
    return result


def _scalar_binary(
    node: Binary, a: Numeric, b: Numeric, settings: CalculationSettings, budget: EvaluationBudget,
) -> Numeric:
    if isinstance(a, (QuantityValue, UndefinedValue)) or isinstance(b, (QuantityValue, UndefinedValue)):
        return QuantityArithmetic(budget, settings, node.span).binary(node.operator, a, b)
    explicit = has_explicit_approximation((a, b))
    try:
        number = calculate_number(node.operator, raw_number(a), raw_number(b), budget.limits, node.span,
                                  settings.precision, preserve_float=budget.preserve_float or explicit)
    except LocalMathError as error:
        raise LocalMathError(error.diagnostic, UndefinedValue(DIMENSIONLESS)) from error
    return with_source_precision(number, source_digits((a, b)), settings, budget.limits, explicit_approximation=explicit)


def _signed(
    node: Unary, value: Numeric, settings: CalculationSettings, budget: EvaluationBudget,
) -> Numeric:
    if isinstance(value, (QuantityValue, UndefinedValue)):
        return QuantityArithmetic(budget, settings, node.span).unary(node.operator, value)
    number = raw_number(value)
    return with_source_precision(number if node.operator == "+" else -number, source_digits((value,)), settings, budget.limits,
                                 explicit_approximation=has_explicit_approximation((value,)))


def _evaluate_matrix(
    node: MatrixLiteral, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget, *, cell_mode=None,
) -> Matrix:
    check_matrix_size(node.rows, node.cols, budget.limits, node.span)
    arithmetic = QuantityMatrixArithmetic(budget, settings, node.span)
    def elements():
        for element in node.elements:
            value = _evaluate(element, context, settings, budget, elementwise=cell_mode)
            if isinstance(value, (BooleanValue, MatrixValue, QuantityMatrixValue)):
                _fail("invalid_matrix_element", "Элемент матрицы должен быть числовым скаляром", element)
            if isinstance(value, (QuantityValue, UndefinedValue)):
                replace(arithmetic, span=element.span).scalar_metadata(value)
            else:
                _check_scalar(numeric_number(value), element, settings, budget.limits)
            yield value
    values = list(elements())
    if any(isinstance(value, (QuantityValue, UndefinedValue)) for value in values):
        return collect_cells(node.rows, node.cols, values, arithmetic)
    return MatrixValue(sp.ImmutableMatrix(node.rows, node.cols, [numeric_number(value) for value in values]),
                       settings=settings, limits=budget.limits,
                       cell_significant_digits=tuple(source_digits((value,)) for value in values))


def _index_origin(context: EvaluationContext, node: Statement) -> int:
    value = context.get(ORIGIN_NAME)
    if value is None:
        _fail("undefined_name", "Неопределённое имя: ORIGIN", node)
    assert isinstance(value, ScalarValue)
    return int(value.number)


def _indexed_position(
    node: IndexExpression, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
    *, assigning: bool = False,
) -> tuple[Matrix, int, int]:
    matrix = _evaluate(node.base, context, settings, budget)
    if not isinstance(matrix, MATRIX_TYPES):
        if assigning:
            _fail("invalid_index_target", "Цель присваивания по индексу должна содержать матрицу", node.base)
        _fail("invalid_argument_type", "Индексирование требует матрицу", node.base)
    origin = _index_origin(context, node)

    def offset(index: Expression, size: int) -> int:
        try:
            value = raw_number(_evaluate_structural(index, context, settings, budget))
        except LocalMathError as error:
            raise EngineError(error.diagnostic) from error
        return matrix_index(value, size, origin, index.span)

    if len(node.indices) == 2:
        row, col = node.indices
        return matrix, offset(row, matrix.rows), offset(col, matrix.cols)
    index = node.indices[0]
    if matrix.cols == 1:
        return matrix, offset(index, matrix.rows), 0
    if matrix.rows == 1:
        return matrix, 0, offset(index, matrix.cols)
    _fail("matrix_index_count", "Для матрицы требуется индекс строки и столбца", node)


def _call_builtin(
    node: Call, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
    *, elementwise: _VectorMode | None = None,
) -> _Evaluated:
    name = node.function.identifier
    if isinstance(FUNCTIONS.get(name), SymbolicTransformation):
        return _evaluate_transformation(node, context, settings, budget, elementwise=elementwise)
    builtin = resolve_function(name, len(node.arguments), node.span)
    structural = _STRUCTURAL_ARGUMENTS.get(name, ()) if budget.preserve_float else ()

    def argument_value(index, argument):
        evaluate_argument = _evaluate_structural if index in structural else _evaluate
        return evaluate_argument(argument, context, settings, budget, elementwise=elementwise)

    if name in AUTO_ELEMENTWISE or elementwise in _ARRAY_MODES and name in EXPLICIT_ELEMENTWISE:
        assert isinstance(builtin, BuiltinFunction)
        operands = []
        for index, argument in enumerate(node.arguments):
            value = argument_value(index, argument)
            operands.append(value if isinstance(value, MATRIX_TYPES) else _numeric(value, node))
        if any(isinstance(value, MATRIX_TYPES) for value in operands):
            if budget.preserve_float and not _structural.get() and len(operands) == 1:
                array = operands[0]
                if isinstance(array, MatrixValue) and array.significant_digits is None and not array.undefined_indices:
                    count = len(array.matrix)
                    if budget.available >= 3 * count:
                        prepared = _numeric_backend(node, settings, budget).batch(
                            name, array.matrix, budget.limits, node.span,
                        )
                        if prepared is not None:
                            budget.consume(node.span, 3 * count)
                            return MatrixValue(sp.ImmutableMatrix(array.rows, array.cols, prepared),
                                               settings=settings, limits=budget.limits)
            return map_cells(
                tuple(operands), lambda *cells: _scalar_builtin(node, builtin, cells, settings, budget, array_cell=True),
                QuantityMatrixArithmetic(budget, settings, node.span), context,
                allow_undefined=elementwise is _VectorMode.OPTIONAL,
            )
        return _scalar_builtin(node, builtin, tuple(operands), settings, budget, array_cell=elementwise in _CELL_MODES)
    extended = isinstance(builtin, BuiltinFunction) and (
        builtin.matrix_samples or builtin.matrix_handler is not None
    )
    if isinstance(builtin, MatrixBuiltinFunction) or (extended and len(node.arguments) == 1):
        values = tuple(argument_value(index, argument) for index, argument in enumerate(node.arguments))
        if elementwise in _ARRAY_MODES and any(isinstance(value, MATRIX_TYPES) for value in values):
            _fail("unsupported_vectorized_function", f"{name}: вынесите операцию над массивом за пределы vectorize()", node)
        if name == "hadamard" and all(isinstance(value, MATRIX_TYPES) for value in values) and any(
            value.undefined_indices for value in values
        ):
            product = Binary("*", node.arguments[0], node.arguments[1], span=node.span)
            return map_cells(
                values, lambda a, b: _scalar_binary(product, a, b, settings, budget),
                QuantityMatrixArithmetic(budget, settings, node.span), context,
            )
        if any(
            isinstance(value, QuantityMatrixValue)
            or isinstance(value, MatrixValue) and (value.significant_digits is not None or value.undefined_indices)
            for value in values
        ) or (
            name == "fill" and isinstance(values[2], (QuantityValue, ScalarValue))
        ):
            arithmetic = QuantityMatrixArithmetic(budget, settings, node.span)
            handler = builtin if isinstance(builtin, MatrixBuiltinFunction) else builtin.matrix_handler
            if handler is not None:
                origin = _index_origin(context, node) if handler.uses_origin else 0
                return arithmetic.builtin(name, handler, values, origin, tuple(argument.span for argument in node.arguments))
            if isinstance(values[0], MATRIX_TYPES) and builtin.matrix_samples:
                return arithmetic.statistics(values[0], name, builtin)
        if any(isinstance(value, QuantityValue) for value in values):
            if isinstance(builtin, MatrixBuiltinFunction):
                _fail("unsupported_quantity_matrix", f"{name}: матричная операция с единицами не поддерживается", node)
            return QuantityArithmetic(budget, settings, node.span).builtin(
                name, builtin, tuple(_numeric(value, node) for value in values),
            )
        handler = builtin if isinstance(builtin, MatrixBuiltinFunction) else builtin.matrix_handler
        if handler is not None and (isinstance(builtin, MatrixBuiltinFunction) or isinstance(values[0], MatrixValue)):
            for value in values:
                require_defined(value, node.span)
            origin = _index_origin(context, node) if handler.uses_origin else 0
            result = handler.calculate(
                tuple(value.matrix if isinstance(value, MatrixValue) else raw_number(value) for value in values),
                node.span, precision=settings.precision, budget=budget, name=name, origin=origin,
                argument_spans=tuple(argument.span for argument in node.arguments),
            )
            if isinstance(result, sp.ImmutableMatrix):
                digits = source_digits(values) if name == 'range' else None
                return MatrixValue(result, settings=settings, limits=budget.limits,
                                   cell_significant_digits=(digits,) * len(result) if digits is not None else None)
            return result
        assert not isinstance(builtin, MatrixBuiltinFunction)
        value = values[0]
        if isinstance(value, MatrixValue) and builtin.matrix_samples:
            budget.require(node.span, value.rows * value.cols)
            return builtin.calculate(
                value.elements, node.span, precision=settings.precision, budget=budget, name=name, matrix_sample=True,
            )
        numbers = (_numeric(value, node),)
    else:
        scalar_values = []
        for index, argument in enumerate(node.arguments):
            value = argument_value(index, argument)
            if elementwise in _ARRAY_MODES and isinstance(value, MATRIX_TYPES):
                _fail("unsupported_vectorized_function", f"{name}: вынесите операцию над массивом за пределы vectorize()", node)
            scalar_values.append(_numeric(value, node))
        numbers = tuple(scalar_values)
    return _scalar_builtin(node, builtin, numbers, settings, budget)


def _scalar_builtin(
    node: Call, builtin: BuiltinFunction, numbers: tuple[Numeric, ...],
    settings: CalculationSettings, budget: EvaluationBudget, *, array_cell: bool = False,
) -> Numeric:
    name = node.function.identifier
    if builtin.matrix_samples:
        for number in numbers:
            require_defined(number, node.span)
    if any(isinstance(number, QuantityValue) or isinstance(number, UndefinedValue)
           and (number.dimension not in (None, DIMENSIONLESS) or number.kind is not UnitKind.LINEAR)
           for number in numbers):
        return QuantityArithmetic(budget, settings, node.span).builtin(name, builtin, numbers)
    if any(isinstance(number, UndefinedValue) for number in numbers):
        builtin.check_known_arguments(numbers, numeric_number, node.span, budget)
        if name in {"sqrt", "root", "abs", "re", "im", "conjugate"} and isinstance(numbers[0], UndefinedValue):
            return UndefinedValue(numbers[0].dimension)
        return UndefinedValue(DIMENSIONLESS)
    raw = tuple(map(raw_number, numbers))
    explicit = has_explicit_approximation(numbers)
    if (budget.preserve_float and (array_cell or settings.mode is ComputationMode.FAST)
            and not _structural.get() and len(raw) == 1 and source_digits(numbers) is None):
        backend = _numeric_backend(node, settings, budget)
        if backend.supports(name):
            budget.require(node.span, 1)
            result = backend.unary(name, raw[0], budget.limits, node.span)
            if result is not None:
                budget.before_builtin(name, raw, node.span)
                return with_source_precision(result, None, settings, budget.limits, explicit_approximation=explicit)
    try:
        result = builtin.calculate(
            raw, node.span, precision=settings.precision, budget=budget, name=name,
        )
    except LocalMathError as error:
        raise LocalMathError(error.diagnostic, UndefinedValue(DIMENSIONLESS)) from error
    if budget.preserve_float and not _structural.get():
        result = retain_float(result, raw)
    return with_source_precision(result, source_digits(numbers), settings, budget.limits, explicit_approximation=explicit)


def _numeric_backend(node, settings, budget):
    try:
        from .numeric_backend import backend_for
    except ImportError:
        _fail("numeric_backend_unavailable", "Численный вычислитель недоступен. Выберите точный режим.", node)
    return backend_for(budget, settings.precision)


def _evaluate_structural(node, context, settings, budget, *, elementwise=None):
    if settings.mode is ComputationMode.EXACT or _structural.get():
        return _evaluate(node, context, settings, budget, elementwise=elementwise)
    token = _structural.set(True)
    try:
        return _evaluate(node, context, settings, budget, elementwise=elementwise)
    finally:
        _structural.reset(token)


def _attach(
    node: AttachUnit, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
    *, negative_literal: bool = False, elementwise: _VectorMode | None = None,
) -> Numeric | Matrix:
    value = _evaluate(node.operand, context, settings, budget, elementwise=elementwise)
    if isinstance(value, MATRIX_TYPES):
        unit = _resolve_unit(node.unit, context, budget)
        return QuantityMatrixArithmetic(budget, settings, node.span).attach(value, unit)
    if isinstance(value, UndefinedValue) and value.dimension in (None, DIMENSIONLESS) and value.kind is UnitKind.LINEAR:
        unit = _resolve_unit(node.unit, context, budget)
        return UndefinedValue(unit.dimension, unit, unit.kind)
    if not isinstance(value, (sp.Expr, ScalarValue)):
        _fail("invalid_unit_attachment", "Единицу можно присоединить только к безразмерному числу", node.unit)
    unit = _resolve_unit(node.unit, context, budget)
    signed_coordinate = negative_literal and bool(unit.offset)
    if signed_coordinate:
        value = -raw_number(value)
    quantity = QuantityValue.from_unit(value, unit, settings=settings, budget=budget, span=node.span)
    arithmetic = QuantityArithmetic(budget, settings, node.span)
    if quantity.dimension.is_dimensionless and quantity.kind is UnitKind.LINEAR:
        number = -quantity.canonical if negative_literal else quantity.canonical
        return with_source_precision(number, quantity.significant_digits, settings, budget.limits)
    return arithmetic.unary("-", quantity) if negative_literal and not signed_coordinate else quantity


def _index_assignment(node: IndexAssignment, context: EvaluationContext, settings: CalculationSettings,
                      budget: EvaluationBudget) -> tuple[Matrix, _Evaluated]:
    """Return the new matrix and the assigned cell, evaluating indices and RHS once."""
    target, expression = node.target, node.expression
    budget.consume(target.span)
    matrix, row, col = _indexed_position(target, context, settings, budget, assigning=True)
    value = _evaluate(expression, context, settings, budget)
    if isinstance(value, (BooleanValue, MatrixValue, QuantityMatrixValue)):
        _fail("invalid_matrix_element", "Элемент матрицы должен быть числовым скаляром", expression)
    if isinstance(matrix, QuantityMatrixValue) or matrix.significant_digits is not None or matrix.undefined_indices or isinstance(
        value, (QuantityValue, ScalarValue, UndefinedValue),
    ):
        updated = QuantityMatrixArithmetic(budget, settings, expression.span).assign(matrix, row, col, value)
    else:
        _check_scalar(value, expression, settings, budget.limits)
        budget.consume(node.span, matrix.rows * matrix.cols)
        elements = list(matrix.matrix)
        elements[row * matrix.cols + col] = value
        updated = MatrixValue(sp.ImmutableMatrix(matrix.rows, matrix.cols, elements), settings=settings, limits=budget.limits)
    return updated, value


def _evaluate(
    node: Statement, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
    *, elementwise: _VectorMode | None = None,
) -> _Evaluated:
    try:
        return _evaluate_node(node, context, settings, budget, elementwise=elementwise)
    except LocalMathError as error:
        if elementwise is _VectorMode.CELL and not isinstance(node, Vectorize):
            return error.undefined if error.undefined is not None else UNDEFINED
        raise


def _evaluate_node(
    node: Statement, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
    *, elementwise: _VectorMode | None,
) -> _Evaluated:
    budget.consume(node.span)
    match node:
        case Number():
            return make_number(node, budget.limits)
        case Derivative():
            return _evaluate_derivative(node, context, settings, budget)
        case Integral():
            return _evaluate_integral(node, context, settings, budget)
        case Limit() | DiscreteRange():
            return _evaluate_analysis(node, context, settings, budget)
        case Boolean(value):
            return BooleanValue(value)
        case MatrixLiteral():
            return _evaluate_matrix(node, context, settings, budget,
                                    cell_mode=elementwise if elementwise in _CELL_MODES else None)
        case RangeExpression(start, stop, step):
            arguments = (start, stop) if step is None else (start, stop, step)
            return _call_builtin(Call(Name('range'), arguments, span=node.span), context, settings, budget)
        case IndexExpression():
            matrix, row, col = _indexed_position(node, context, settings, budget)
            return QuantityMatrixArithmetic(budget, settings, node.span).cell(matrix, row, col)
        case IndexAssignment(target, expression):
            return _index_assignment(node, context, settings, budget)[0]
        case Name():
            value = _variable(node, context)
            if isinstance(value, (BooleanValue, UndefinedValue)):
                return value
            if isinstance(value, MATRIX_TYPES):
                check_matrix_size(value.rows, value.cols, budget.limits, node.span)
                if value.settings != settings or value.limits != budget.limits:
                    budget.consume(node.span, value.rows * value.cols)
                    try:
                        if isinstance(value, QuantityMatrixValue):
                            return replace(value, numeric=replace(value.numeric, settings=settings, limits=budget.limits))
                        return replace(value, settings=settings, limits=budget.limits)
                    except EngineError as error:
                        raise EngineError(replace(error.diagnostic, span=node.span)) from error
                return value
            if isinstance(value, QuantityValue):
                return QuantityArithmetic(budget, settings, node.span).result(
                    value.canonical, value.dimension, value.preferred_unit,
                    kind=value.kind, significant_digits=value.significant_digits,
                    explicit_approximation=value.explicit_approximation,
                )
            check_number(value.number, budget.limits, node.span)
            return with_source_precision(value.number, value.significant_digits, settings, budget.limits,
                                         explicit_approximation=value.explicit_approximation)
        case Vectorize(expression, allow_undefined):
            try:
                mode = _VectorMode.OPTIONAL if allow_undefined else _VectorMode.STRICT
                return _evaluate(expression, context, settings, budget, elementwise=mode)
            except LocalMathError as error:
                raise EngineError(error.diagnostic) from error
        case Group(expression) | NumericResult(expression) | Assignment(_, expression):
            return _evaluate(expression, context, settings, budget, elementwise=elementwise)
        case Unary("-", AttachUnit(Number(), _) as attachment):
            # A directly signed affine coordinate precedes the offset. Grouping keeps ordinary negation.
            budget.consume(attachment.span)
            return _attach(attachment, context, settings, budget, negative_literal=True)
        case Unary(sign, operand):
            value = _evaluate(operand, context, settings, budget, elementwise=elementwise)
            if sign == "not":
                return BooleanValue(not _boolean(value, operand))
            if sign not in ("+", "-"):
                _fail("unsupported_operation", "Неизвестная унарная операция", node)
            if isinstance(value, MATRIX_TYPES):
                if sign == "+":
                    return value
                if elementwise in _ARRAY_MODES:
                    return map_cells(
                        (value,), lambda cell: _signed(node, cell, settings, budget),
                        QuantityMatrixArithmetic(budget, settings, node.span), context,
                        allow_undefined=elementwise is _VectorMode.OPTIONAL,
                    )
                if isinstance(value, QuantityMatrixValue) or value.significant_digits is not None or value.undefined_indices:
                    return QuantityMatrixArithmetic(budget, settings, node.span).negate(value)
                matrix = MatrixArithmetic(budget, node.span, settings.precision).negate(value.matrix)
                return MatrixValue(matrix, settings=settings, limits=budget.limits)
            return _signed(node, _numeric(value, operand), settings, budget)
        case Binary("and" | "or" | "xor" as operation, left, right):
            lhs = _boolean(_evaluate(left, context, settings, budget, elementwise=elementwise), left)
            if (operation == "and" and not lhs) or (operation == "or" and lhs):
                return BooleanValue(lhs)
            rhs = _boolean(_evaluate(right, context, settings, budget, elementwise=elementwise), right)
            return BooleanValue(lhs != rhs if operation == "xor" else rhs)
        case Binary():
            return _binary(node, context, settings, budget, elementwise=elementwise)
        case Comparison(_, left, right):
            a = _evaluate(left, context, settings, budget, elementwise=elementwise)
            b = _evaluate(right, context, settings, budget, elementwise=elementwise)
            return _compare(node, a, b, settings.precision, budget)
        case Factorial(operand):
            value = _evaluate_structural(operand, context, settings, budget, elementwise=elementwise)
            def factorial(cell: _Evaluated) -> Numeric:
                return _scalar_builtin(Call(Name("factorial"), (operand,), span=node.span),
                                       FUNCTIONS["factorial"], (_numeric(cell, node),), settings, budget)
            if elementwise in _ARRAY_MODES and isinstance(value, MATRIX_TYPES):
                return map_cells(
                    (value,), factorial, QuantityMatrixArithmetic(budget, settings, node.span),
                    context, allow_undefined=elementwise is _VectorMode.OPTIONAL,
                )
            return factorial(value)
        case AttachUnit():
            return _attach(node, context, settings, budget, elementwise=elementwise)
        case ConstantReference():
            constant = _constant(node, budget)
            if constant.unit is None:
                return constant.number
            return constant.to_value(settings, budget, node.span)
        case ConvertUnit(operand, reference):
            value = _evaluate(operand, context, settings, budget, elementwise=elementwise)
            if isinstance(value, UndefinedValue) and (
                value.preferred_unit is not None or value.dimension not in (None, DIMENSIONLESS)
            ):
                unit = _resolve_unit(reference, context, budget)
                if (value.dimension, value.kind) != (unit.dimension, unit.kind):
                    _fail("incompatible_dimensions", "Несовместимая единица результата", reference)
                return replace(value, preferred_unit=unit)
            if isinstance(value, QuantityMatrixValue):
                unit = _resolve_unit(reference, context, budget)
                return QuantityMatrixArithmetic(budget, settings, reference.span).convert(value, unit)
            if isinstance(value, MatrixValue):
                _fail("unsupported_quantity_matrix", "Преобразование единиц матрицы пока не поддерживается", node)
            if not isinstance(value, QuantityValue):
                _fail("invalid_unit_conversion", "Для to() требуется физическая величина", operand)
            unit = _resolve_unit(reference, context, budget)
            value.value_in(unit, budget=budget, span=reference.span)
            return replace(value, preferred_unit=unit)
        case Call(Name("solve"), _):
            symbolic = SymbolicContext(budget, allow_free_names=False, numeric_precision=settings.precision, matrices=True)
            return _calculus_value(symbolic.solve(node, context, {}), node, settings, budget)
        case Call(Name("nsolve"), _):
            return _evaluate_nsolve(node, context, settings, budget)
        case Call(function, _):
            if function.identifier not in FUNCTIONS:
                if function.identifier == "to" and context.get("to") is None:
                    _fail("invalid_unit_conversion", "Второй аргумент to() записывается в фигурных скобках", node)
                return _call_user_function(node, context, settings, budget, elementwise=elementwise)
            return _call_builtin(node, context, settings, budget, elementwise=elementwise)
    _fail("unsupported_node", "Неподдерживаемый узел AST", node)


def _evaluate_nsolve(
    node: Call, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
) -> Numeric | Matrix:
    arguments = nsolve_arguments(node)
    symbolic = SymbolicContext(budget, allow_free_names=False, numeric_precision=settings.precision, matrices=True)
    if isinstance(arguments.controls, tuple):
        controls = tuple(_nsolve_control(
            _evaluate_structural(argument, context, settings, budget) if not infinity_sign(argument) else None,
            argument, symbolic,
        ) for argument in arguments.controls)
    else:
        initial = arguments.controls
        vector = _evaluate_structural(initial, context, settings, budget)
        if not isinstance(vector, MATRIX_TYPES) or min(vector.shape) != 1:
            _fail("nsolve_invalid_argument", "nsolve: ожидается вектор действительных начальных приближений", initial)
        check_initial_size(len(arguments.equations), len(vector.matrix), initial.span)
        budget.consume(initial.span, len(vector.matrix))
        arithmetic = QuantityMatrixArithmetic(budget, settings, initial.span)
        controls = tuple(_nsolve_control(arithmetic.cell(vector, *divmod(index, vector.cols)), initial, symbolic)
                         for index in range(len(vector.matrix)))

    grouped_controls = tuple((control,) for control in controls) if arguments.system else (controls,)
    unknowns = symbolic.equation_unknowns(
        arguments.declarations, arguments.equations, context, {}, controls=grouped_controls,
    )
    variables = {declaration.name.identifier: unknown
                 for declaration, unknown in zip(arguments.declarations, unknowns, strict=True)}
    if arguments.system:
        equations = symbolic.numeric_equations(arguments.equations, context, variables)
        numbers = tuple(control.number for control in controls)
        roots = find_system_root(
            equations, tuple(unknown.number for unknown in unknowns), numbers, settings.precision, budget, node.span,
            step_scales=tuple(abs(number) if unknown.dimensional and number != 0 else sp.S.One
                              for unknown, number in zip(unknowns, numbers, strict=True)),
        )
        digits = minimum_source_digits(equation.significant_digits for equation in equations)
        cells = tuple(replace(unknown, number=root, explicit_approximation=True, significant_digits=digits)
                      for unknown, root in zip(unknowns, roots, strict=True))
        return _calculus_value(SymbolicMatrix(len(roots), 1, cells), node, settings, budget)

    unknown, = unknowns

    def original():
        equation, = symbolic.numeric_equations(arguments.equations, context, variables)
        return equation

    equation = original()
    result = find_root(equation, unknown.number, tuple(control.number for control in controls),
                       original, settings.precision, budget, node.span)
    return _calculus_value(replace(unknown, number=result, explicit_approximation=True,
                                   significant_digits=equation.significant_digits), node, settings, budget)


def _nsolve_control(value: object, argument: Expression, symbolic: SymbolicContext) -> SymbolicValue:
    if value is None:
        _fail("nsolve_invalid_argument", "nsolve: начальное приближение и границы должны быть конечными", argument)
    if not isinstance(value, (ScalarValue, QuantityValue, sp.Expr)):
        _fail("nsolve_invalid_argument", "nsolve: начальное приближение и границы должны быть действительными скалярами", argument)
    model = SymbolicValue(value) if isinstance(value, sp.Expr) else symbolic.scalar_operand(value, argument)
    number = model.number
    if number.is_real is not True or number.is_finite is False:
        _fail("nsolve_invalid_argument", "nsolve: начальное приближение и границы должны быть конечными действительными числами", argument)
    return replace(model, number=stored_number(number))


def _calculus_value(result, node, settings, budget):
    if isinstance(result, UndefinedValue):
        return result
    if isinstance(result, SymbolicMatrix):
        return collect_cells(
            result.rows, result.cols, (_calculus_value(cell, node, settings, budget) for cell in result.cells),
            QuantityMatrixArithmetic(budget, settings, node.span),
        )
    if result.dimensional:
        return QuantityValue(
            result.number, result.dimension, result.kind, result.preferred_unit,
            significant_digits=result.significant_digits, settings=settings, limits=budget.limits,
            explicit_approximation=result.explicit_approximation or result.approximate,
        )
    return with_source_precision(result.number, result.significant_digits, settings, budget.limits,
                                 explicit_approximation=result.explicit_approximation)


def _evaluate_derivative(
    node: Derivative, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
) -> Numeric:
    symbolic = SymbolicContext(budget, allow_free_names=False, numeric_precision=settings.precision, matrices=True)

    def argument(expression: Expression) -> SymbolicValue:
        evaluated = (_evaluate_structural(expression, context, settings, budget) if expression is node.order
                     else _evaluate(expression, context, settings, budget))
        value = _value(evaluated, expression, settings, budget.limits)
        return symbolic.scalar_operand(value, expression)

    try:
        result = symbolic.derivative(node, context, {}, evaluate_argument=argument)
    except LocalMathError:
        raise
    except EngineError as error:
        if error.diagnostic.code not in ("division_by_zero", "numeric_error"):
            raise
        # Optional vectorization can retain a singular sample as a dimensionless gap.
        raise LocalMathError(error.diagnostic, UndefinedValue(DIMENSIONLESS)) from error
    return _calculus_value(result, node, settings, budget)


def _evaluate_integral(
    node: Integral, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
) -> Numeric:
    symbolic = SymbolicContext(budget, allow_free_names=False, numeric_precision=settings.precision, matrices=True)

    def argument(expression: Expression) -> SymbolicValue:
        evaluated = _evaluate_structural(expression, context, settings, budget)
        return symbolic.scalar_operand(_value(evaluated, expression, settings, budget.limits), expression)

    result = symbolic.integral(node, context, {}, evaluate_argument=argument)
    return _calculus_value(result, node, settings, budget)


def _calculus_scalar(value: _Evaluated, node: Expression, *, quantities: bool = True) -> sp.Expr | ScalarValue | QuantityValue:
    require_defined(value, node.span)
    if quantities and isinstance(value, QuantityValue):
        return value
    if not isinstance(value, (sp.Expr, ScalarValue)):
        _fail("unsupported_calculus_type", "Оператор требует подходящего скалярного выражения", node)
    return value


def _structural_scalar_argument(
    context: EvaluationContext, settings: CalculationSettings, symbolic: SymbolicContext,
) -> Callable[[Expression], SymbolicValue]:
    budget = symbolic.budget

    def argument(expression: Expression) -> SymbolicValue:
        scalar = _calculus_scalar(_evaluate_structural(expression, context, settings, budget), expression)
        return symbolic.scalar_operand(_value(scalar, expression, settings, budget.limits), expression)

    return argument


def _evaluate_analysis(
    node: Limit | DiscreteRange, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
) -> Numeric:
    if isinstance(node, DiscreteRange) and infinity_sign(node.upper) != 1:
        return _evaluate_finite_discrete(node, context, settings, budget)
    symbolic = SymbolicContext(budget, allow_free_names=False, numeric_precision=settings.precision)
    argument = _structural_scalar_argument(context, settings, symbolic)

    if isinstance(node, Limit):
        result = symbolic.limit(node, context, {}, evaluate_argument=argument)
    else:
        result = symbolic.discrete_range(node, context, {}, evaluate_argument=argument)
    return _calculus_value(result, node, settings, budget)


def _evaluate_transformation(
    node: Call, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
    *, elementwise: _VectorMode | None,
) -> Numeric:
    symbolic = SymbolicContext(budget, allow_free_names=False, numeric_precision=settings.precision, matrices=True)
    argument = _structural_scalar_argument(context, settings, symbolic)

    def finish(result):
        if isinstance(result, (SymbolicMatrix, UndefinedValue)):
            if isinstance(result, UndefinedValue):
                return result
            return collect_cells(
                result.rows, result.cols, (finish(cell) for cell in result.cells),
                QuantityMatrixArithmetic(budget, settings, node.span),
            )
        number = result.number
        if not result.taylor and number.args:
            def calculate(operation: str, arguments: tuple[sp.Expr, ...]) -> sp.Expr:
                if operation in ARITHMETIC:
                    return calculate_number(operation, *arguments, budget.limits, node.span, settings.precision,
                                            preserve_float=budget.preserve_float)
                builtin = FUNCTIONS[operation]
                assert isinstance(builtin, BuiltinFunction)
                operands = tuple(with_source_precision(value, result.significant_digits, settings, budget.limits)
                                 for value in arguments)
                call = Call(Name(operation), (), span=node.span)
                return raw_number(_scalar_builtin(call, builtin, operands, settings, budget,
                                                  array_cell=elementwise in _CELL_MODES))

            number = evaluate_transformed_number(number, budget, node.span, calculate)
        explicit = result.explicit_approximation or result.approximate and not number.has(sp.Float)
        return _calculus_value(replace(result, number=number, explicit_approximation=explicit), node, settings, budget)

    try:
        result = symbolic.transformation(node, context, {}, evaluate_argument=argument)
        return finish(result)
    except LocalMathError:
        raise
    except EngineError as error:
        if error.diagnostic.code not in ("division_by_zero", "numeric_error"):
            raise
        raise LocalMathError(error.diagnostic, UndefinedValue(DIMENSIONLESS)) from error


def _evaluate_finite_discrete(
    node: DiscreteRange, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
) -> Numeric:
    def bound(expression: Expression) -> int:
        if infinity_sign(expression):
            return integer_bound(sp.oo, False, expression)
        value = _calculus_scalar(_evaluate_structural(expression, context, settings, budget), expression, quantities=False)
        number = raw_number(value)
        approximate = value.is_approximate if isinstance(value, ScalarValue) else number.has(sp.Float)
        return integer_bound(number, approximate, expression)

    variable = formal_symbol_argument(node.variable)
    lower, upper = bound(node.lower), bound(node.upper)
    multiply = node.notation == "prod_range"
    operation = Binary("*" if multiply else "+", node.expression, node.expression, span=node.span)
    total = sp.S.One if multiply else sp.S.Zero
    for position, index in enumerate(finite_indices(lower, upper, node, budget)):
        local = context.with_local(variable.identifier, ScalarValue(sp.Integer(index)))
        operand = _calculus_scalar(_evaluate(node.expression, local, settings, budget), node.expression)
        budget.consume(node.span)
        total = operand if not multiply and position == 0 and isinstance(operand, QuantityValue) else _scalar_binary(
            operation, total, operand, settings, budget,
        )
    return total

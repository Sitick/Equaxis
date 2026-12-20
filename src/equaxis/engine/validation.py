"""Syntax invariants for ASTs entering the evaluator or presentation layers."""

import re
import unicodedata

from .ast import (
    DERIVATIVE_ARITY, DISCRETE_OPERATORS, LIMIT_DIRECTIONS,
    Assignment, AttachUnit, Binary, Boolean, Call, Comparison, ConstantReference, ConvertUnit,
    Derivative, DiscreteRange, Integral, Limit, Factorial, FunctionDefinition,
    Group, IndexAssignment, IndexExpression, MatrixLiteral, Name, Node, Number, NumericResult, Span, Statement, SymbolicResult, Unary,
    UnitDefinitionStatement, UnitReference, RangeExpression, Vectorize,
)
from .identifiers import LOGICAL_KEYWORDS, ORIGIN_NAME, RESERVED_NAMES, formal_symbol_argument
from .diagnostics import Diagnostic, EngineError
from .functions import SYMBOLIC_TRANSFORMATIONS
from .limits import ARITHMETIC, DEFAULT_LIMITS, EvaluationLimits, check_ast
from .identifiers import GREEK_LETTERS


NAME_START = rf"[A-Za-zА-Яа-яЁё_{GREEK_LETTERS}]"
NAME_CHAR = rf"[A-Za-zА-Яа-яЁё_{GREEK_LETTERS}0-9\u0300-\u036f]"
NAME_PATTERN = rf"(?!(?:{'|'.join(LOGICAL_KEYWORDS)})(?!{NAME_CHAR})){NAME_START}{NAME_CHAR}*"
_EXPRESSIONS = (
    Number, Boolean, Name, Unary, Binary, Comparison, Factorial, Group, Call, MatrixLiteral, IndexExpression,
    AttachUnit, ConvertUnit, ConstantReference, RangeExpression, Vectorize, Derivative, Integral, Limit, DiscreteRange,
)
_STATEMENTS = (Assignment, IndexAssignment, FunctionDefinition, NumericResult, SymbolicResult, UnitDefinitionStatement)
_UNARY = ("+", "-", "not")
_BINARY = (*ARITHMETIC, "and", "or", "xor")
_COMPARISONS = ("==", "!=", "<", ">", "<=", ">=")


def normalize_name(text: str) -> str | None:
    name = unicodedata.normalize("NFC", text)
    return name if re.fullmatch(NAME_PATTERN, name) else None


class AstValidationError(EngineError):
    def __init__(self, diagnostic: Diagnostic, node: object):
        super().__init__(diagnostic)
        self.node = node


def _invalid(code: str, message: str, node: object) -> AstValidationError:
    span = node.span if isinstance(node, Node) and isinstance(node.span, Span) else None
    return AstValidationError(Diagnostic(code, message, span), node)


def _check_name(node: Name) -> None:
    name = node.identifier
    if not isinstance(name, str) or normalize_name(name) != name:
        raise _invalid("invalid_name", "Недопустимое или ненормализованное имя в AST", node)

def validate_symbolic_result(node: SymbolicResult) -> None:
    if type(node.expression) not in _EXPRESSIONS:
        raise _invalid("invalid_symbolic_result", "Оператор -> требует отдельное выражение", node)
    transformation = node.transformation
    if transformation is None:
        return
    if isinstance(transformation, Call):
        name, arguments = transformation.function, transformation.arguments
        if not isinstance(arguments, tuple):
            raise _invalid("invalid_ast", "Аргументы преобразования должны храниться в кортеже", transformation)
    else:
        name, arguments = transformation, ()
    if not isinstance(name, Name):
        raise _invalid("invalid_symbolic_result", "После -> требуется название преобразования", transformation)
    _check_name(name)
    operation = SYMBOLIC_TRANSFORMATIONS.get(name.identifier)
    if operation is None:
        raise _invalid("unknown_symbolic_transformation", f"Неизвестное преобразование: {name.identifier}", name)
    count = len(operation.parameters) - 1
    if isinstance(transformation, Call) and not count:
        raise _invalid("argument_count", f"{name.identifier} записывается после -> без скобок", transformation)
    if len(arguments) != count:
        raise _invalid("argument_count", f"{name.identifier}: требуется дополнительных аргументов — {count}", transformation)
    if count:
        try:
            formal_symbol_argument(arguments[0], allow_unit=name.identifier in ("taylor", "series", "subs", "collect", "apart"))
        except EngineError as error:
            raise AstValidationError(error.diagnostic, arguments[0]) from error



def validate_parameters(arguments: tuple[Statement, ...]) -> tuple[Name, ...]:
    parameters: list[Name] = []
    seen: set[str] = set()
    for argument in arguments:
        if type(argument) is not Name:
            raise _invalid("invalid_parameter", "Параметр должен быть именем", argument)
        _check_name(argument)
        name = argument.identifier
        if name in RESERVED_NAMES:
            raise _invalid("reserved_name", f"Зарезервированное имя параметра: {name}", argument)
        if name in seen:
            raise _invalid("duplicate_parameter", f"Повторяющийся параметр: {name}", argument)
        seen.add(name)
        parameters.append(argument)
    return tuple(parameters)


def _validate_node(node: Statement, depth: int) -> None:
    kind = type(node)
    if kind not in (*_EXPRESSIONS, *_STATEMENTS):
        raise _invalid("invalid_ast", "Неизвестный узел AST", node)
    if node.span is not None and not isinstance(node.span, Span):
        raise _invalid("invalid_ast", "Недопустимая позиция узла AST", node)
    if depth != 1 and kind in _STATEMENTS:
        raise _invalid("invalid_ast", "Оператор строки допустим только в корне AST", node)

    match node:
        case NumericResult(expression):
            if type(expression) not in (*_EXPRESSIONS, Assignment, IndexAssignment):
                raise _invalid("invalid_ast", "Вывод результата требует выражение или присваивание значения", node)
        case SymbolicResult():
            validate_symbolic_result(node)
        case Name():
            _check_name(node)
        case Number(literal) if not isinstance(literal, str):
            raise _invalid("invalid_number", "Литерал должен быть строкой", node)
        case Boolean(value) if type(value) is not bool:
            raise _invalid("invalid_ast", "Логический узел должен содержать bool", node)
        case AttachUnit(operand, unit) | ConvertUnit(operand, unit):
            if type(operand) not in _EXPRESSIONS or type(unit) is not UnitReference:
                raise _invalid("invalid_ast", "Ожидается выражение с отдельной записью единицы", node)
            if (
                not isinstance(unit.source, str) or "{" in unit.source or "}" in unit.source
                or (unit.span is not None and not isinstance(unit.span, Span))
            ):
                raise _invalid("invalid_ast", "Некорректное представление единицы", node)
        case ConstantReference(identifier):
            if type(identifier) is not Name:
                raise _invalid("invalid_ast", "Ожидается идентификатор физической константы", node)
        case UnitDefinitionStatement(target, expression):
            if type(target) is not Name or type(expression) not in _EXPRESSIONS:
                raise _invalid("invalid_ast", "Определение единицы требует имя и выражение", node)
        case Unary(operator, _) if operator not in _UNARY:
            raise _invalid("unsupported_operation", "Неизвестная унарная операция", node)
        case Binary(operator, _, _) if operator not in _BINARY:
            raise _invalid("unsupported_operation", "Неизвестная двоичная операция", node)
        case Comparison(operator, _, _) if operator not in _COMPARISONS:
            raise _invalid("unsupported_operation", "Неизвестная операция сравнения", node)
        case Vectorize(expression, mode) if type(expression) not in _EXPRESSIONS or type(mode) is not bool:
            raise _invalid("invalid_ast", "Векторизация требует математическое выражение", node)
        case Derivative(notation, expression, variable, point, order):
            if (
                not isinstance(notation, str) or notation not in DERIVATIVE_ARITY
                or (notation == "diffat") != (point is not None)
                or type(expression) not in _EXPRESSIONS or type(variable) not in _EXPRESSIONS
                or (point is not None and type(point) not in _EXPRESSIONS)
                or (order is not None and type(order) not in _EXPRESSIONS)
            ):
                raise _invalid("invalid_ast", "Недопустимый узел производной", node)
        case Integral(expression, variable, bounds):
            if (type(expression) not in _EXPRESSIONS or type(variable) not in _EXPRESSIONS
                    or bounds is not None and (type(bounds) is not tuple or len(bounds) != 2
                                               or any(type(bound) not in _EXPRESSIONS for bound in bounds))):
                raise _invalid("invalid_ast", "Недопустимый узел интеграла", node)
        case Limit(expression, variable, point, direction):
            if direction not in (None, *LIMIT_DIRECTIONS) or any(
                type(item) not in _EXPRESSIONS for item in (expression, variable, point)
            ):
                raise _invalid("invalid_ast", "Недопустимый узел предела", node)
        case DiscreteRange(notation, expression, variable, lower, upper):
            if notation not in DISCRETE_OPERATORS or any(
                type(item) not in _EXPRESSIONS for item in (expression, variable, lower, upper)
            ):
                raise _invalid("invalid_ast", "Недопустимый узел суммы или произведения", node)
        case Call(function, arguments):
            if type(function) is not Name or not isinstance(arguments, tuple):
                raise _invalid("invalid_ast", "Вызов требует имя и кортеж аргументов", node)
            if function.identifier == "vectorize":
                raise _invalid("invalid_ast", "vectorize требует отдельный узел AST", node)
            if function.identifier in ("integrate", "lim", *DISCRETE_OPERATORS):
                raise _invalid("invalid_ast", "Оператор математического анализа требует отдельный узел AST", node)
            if function.identifier in DERIVATIVE_ARITY:
                raise _invalid("invalid_ast", "Производная требует отдельный узел AST", node)
        case MatrixLiteral(rows, cols, elements):
            if type(rows) is not int or type(cols) is not int or type(elements) is not tuple:
                raise _invalid("invalid_ast", "Матрица требует целые размеры и кортеж элементов", node)
            if rows < 1 or cols < 1 or len(elements) != rows * cols:
                raise _invalid("invalid_matrix_shape", "Число элементов не соответствует размерам матрицы", node)
            if any(type(element) is MatrixLiteral for element in elements):
                raise _invalid("invalid_matrix_shape", "Вложенные матрицы как элементы не поддерживаются", node)
        case IndexExpression(_, indices):
            if type(indices) is not tuple:
                raise _invalid("invalid_ast", "Индексы должны храниться в кортеже", node)
            if len(indices) not in (1, 2):
                raise _invalid("matrix_index_count", "Ожидается один или два индекса", node)
        case IndexAssignment(target, _):
            if type(target) is not IndexExpression:
                raise _invalid("invalid_ast", "Цель должна быть индексированным выражением", node)
            if type(target.base) is not Name:
                raise _invalid("invalid_index_target", "Изменять элемент можно только у именованной матрицы", target.base)
            _check_name(target.base)
            if target.base.identifier in RESERVED_NAMES:
                raise _invalid("invalid_index_target", "Зарезервированное имя нельзя изменить по индексу", target.base)
        case Assignment(target, _) | FunctionDefinition(target, _, _):
            if type(target) is not Name:
                raise _invalid("invalid_ast", "Цель определения должна быть именем", node)
            _check_name(target)
            if target.identifier in RESERVED_NAMES and not (kind is Assignment and target.identifier == ORIGIN_NAME):
                raise _invalid("reserved_name", f"Зарезервированное имя: {target.identifier}", target)
            if isinstance(node, FunctionDefinition) and not isinstance(node.parameters, tuple):
                raise _invalid("invalid_ast", "Параметры определения должны быть кортежем", node)


def validate_ast(node: Statement, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> None:
    """Reject malformed hand-built ASTs without rewriting their contents."""
    # Only the immediate assignment inside a root result marker may be a nested statement.
    binding = node.expression if type(node) is NumericResult else None
    def validate(current, depth):
        _validate_node(current, 1 if depth == 2 and current is binding and
                       type(current) in (Assignment, IndexAssignment) else depth)
    check_ast(node, limits, validate_node=validate)
    if isinstance(node, FunctionDefinition):
        validate_parameters(node.parameters)

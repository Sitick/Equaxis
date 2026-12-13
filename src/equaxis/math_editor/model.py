"""Immutable, Qt-free model for complete and partially entered formulas."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import lru_cache
from types import MappingProxyType
from typing import TypeAlias

from equaxis.engine import Diagnostic, EngineError, validate_ast
from equaxis.engine import ast
from equaxis.engine.limits import DEFAULT_LIMITS, NUMBER_PATTERN, EvaluationLimits, check_matrix_size, literal_parts
from equaxis.engine.presentation import UnitPresentation
from equaxis.engine.validation import AstValidationError, NAME_CHAR, _BINARY, _COMPARISONS, _UNARY, normalize_name
from equaxis.units.constants import BUILTIN_CONSTANTS, builtin_constant
from equaxis.units.definitions import MAX_UNIT_SOURCE_LENGTH
from equaxis.units.parser import UnitSyntax, UnitSyntaxKind, parse_unit_draft, parse_unit_syntax


Address: TypeAlias = tuple[int, ...]


def name_index_split(token: str) -> int:
    """Leading underscores remain part of the base; only the first later one separates an index."""
    leading=len(token)-len(token.lstrip('_'))
    return token.find('_',leading)


@dataclass(frozen=True)
class TextPosition:
    address: Address
    offset: int  # Unicode code-point offset between characters.


class Kind(StrEnum):
    NUMBER = "number"
    NAME = "name"
    BOOLEAN = "boolean"
    UNARY = "unary"
    BINARY = "binary"
    COMPARISON = "comparison"
    FACTORIAL = "factorial"
    GROUP = "group"
    VECTORIZE = "vectorize"
    CALL = "call"
    DERIVATIVE = "derivative"
    INTEGRAL = "integral"
    LIMIT = "limit"
    DISCRETE_RANGE = "discrete_range"
    SQRT = "sqrt"
    ROOT = "root"
    MATRIX = "matrix"
    INDEX = "index"
    RANGE = "range"
    ASSIGNMENT = "assignment"
    DEFINITION = "definition"
    RESULT = "result"
    SYMBOLIC_RESULT = "symbolic_result"
    ATTACH_UNIT = "attach_unit"
    CONVERT_UNIT = "convert_unit"
    CONSTANT = "constant"
    BUILTIN_CONSTANT = "builtin_constant"
    UNIT_DEFINITION = "unit_definition"
    UNIT = "unit"
    UNIT_SYMBOL = "unit_symbol"
    UNIT_PRODUCT = "unit_product"
    UNIT_QUOTIENT = "unit_quotient"
    UNIT_POWER = "unit_power"
    UNIT_GROUP = "unit_group"
    UNIT_INTEGER = "unit_integer"
    UNIT_INVALID = "unit_invalid"


_ARITIES = {
    Kind.NUMBER: 0, Kind.NAME: 0, Kind.BOOLEAN: 0, Kind.BUILTIN_CONSTANT: 0,
    Kind.UNARY: 1, Kind.FACTORIAL: 1, Kind.GROUP: 1, Kind.VECTORIZE: 1, Kind.SQRT: 1,
    Kind.RESULT: 1,
    Kind.LIMIT: 3, Kind.DISCRETE_RANGE: 4,
    Kind.BINARY: 2, Kind.COMPARISON: 2, Kind.ROOT: 2, Kind.ASSIGNMENT: 2,
    Kind.ATTACH_UNIT: 2, Kind.CONVERT_UNIT: 2, Kind.CONSTANT: 1, Kind.UNIT_DEFINITION: 2,
    Kind.UNIT: 1, Kind.UNIT_GROUP: 1, Kind.UNIT_SYMBOL: 0, Kind.UNIT_INTEGER: 0, Kind.UNIT_INVALID: 0,
    Kind.UNIT_PRODUCT: 2, Kind.UNIT_QUOTIENT: 2, Kind.UNIT_POWER: 2,
}
_TEXT = (Kind.NAME, Kind.NUMBER)
_UNIT_TEXT = (Kind.UNIT_SYMBOL, Kind.UNIT_INTEGER, Kind.UNIT_INVALID)
_OPERATORS = (Kind.UNARY, Kind.BINARY, Kind.COMPARISON)
_RESULT_KINDS = (Kind.RESULT, Kind.SYMBOLIC_RESULT)
CALCULUS_KINDS = (Kind.DERIVATIVE, Kind.INTEGRAL, Kind.LIMIT, Kind.DISCRETE_RANGE)
_STATEMENTS = (Kind.ASSIGNMENT, Kind.DEFINITION, Kind.UNIT_DEFINITION, *_RESULT_KINDS)
_UNIT_KINDS = {kind: Kind("unit_" + kind.value) for kind in UnitSyntaxKind if kind != UnitSyntaxKind.SLOT}
_UNIT_PARTS = (*_UNIT_KINDS.values(), Kind.UNIT_INVALID)
_UNIT_TOKENS = (Kind.UNIT, Kind.UNIT_SYMBOL, Kind.UNIT_INTEGER, Kind.UNIT_INVALID)


@dataclass(frozen=True)
class Placeholder:
    """A missing child or the entire empty formula."""


EMPTY = Placeholder()


@dataclass(frozen=True)
class EditNode:
    kind: Kind
    children: tuple[Editable, ...] = ()
    token: str | bool | None = None
    draft: bool = False
    matrix_shape: tuple[int, int] | None = None
    structured_solver: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.kind, Kind) or not isinstance(self.children, tuple):
            raise ValueError("Требуются вид узла и кортеж дочерних элементов")
        expected = _ARITIES.get(self.kind)
        if expected is not None and len(self.children) != expected:
            raise ValueError(f"Недопустимое число дочерних элементов: {self.kind}")
        if self.kind in (Kind.INDEX, Kind.RANGE) and len(self.children) not in (2, 3):
            raise ValueError("Индексирование требует основания и одного или двух индексов")
        if self.kind == Kind.DERIVATIVE:
            arity = ast.DERIVATIVE_ARITY.get(self.token) if isinstance(self.token, str) else None
            if arity is None or len(self.children) not in (arity, arity + 1):
                raise ValueError("Недопустимый вид или число позиций производной")
        if self.kind == Kind.INTEGRAL and len(self.children) not in (2, 4):
            raise ValueError("Интеграл требует двух или четырёх позиций")
        if self.kind == Kind.LIMIT and self.token not in (None, *ast.LIMIT_DIRECTIONS):
            raise ValueError("Недопустимое направление предела")
        if self.kind == Kind.DISCRETE_RANGE and self.token not in ast.DISCRETE_OPERATORS:
            raise ValueError("Недопустимый дискретный оператор")
        if self.kind == Kind.SYMBOLIC_RESULT:
            if len(self.children) not in (1, 2):
                raise ValueError("Символьная стрелка допускает одно преобразование")
            if len(self.children) == 2:
                suffix = self.children[1]
                if not isinstance(suffix, EditNode) or suffix.kind not in (Kind.NAME, Kind.CALL):
                    raise ValueError("Преобразование над стрелкой требует имени или вызова")
        if self.kind == Kind.MATRIX:
            _validate_matrix_shape(self.matrix_shape, len(self.children))
        elif self.matrix_shape is not None:
            raise ValueError("Размеры допустимы только для матрицы")
        if self.kind == Kind.CALL and not self.children or (
            self.kind == Kind.DEFINITION and len(self.children) < 2
        ):
            raise ValueError("Отсутствует обязательная позиция заголовка или тела")
        if any(
            not isinstance(child, (EditNode, Placeholder))
            or isinstance(child, EditNode) and child.kind in _STATEMENTS and
               not (self.kind == Kind.RESULT and child.kind == Kind.ASSIGNMENT)
            for child in self.children
        ):
            raise ValueError("Дочерний элемент должен быть выражением или пустой позицией")
        if self.kind in (Kind.CALL, Kind.ASSIGNMENT, Kind.DEFINITION, Kind.CONSTANT, Kind.UNIT_DEFINITION):
            names = self.children[:-1] if self.kind == Kind.DEFINITION else self.children[:1]
            kinds = (Kind.NAME, Kind.INDEX) if self.kind == Kind.ASSIGNMENT else (Kind.NAME,)
            if any(isinstance(child, EditNode) and child.kind not in kinds for child in names):
                raise ValueError("Цель и параметры требуют имени или пустой позиции")
        if self.kind == Kind.ASSIGNMENT:
            target = self.children[0]
            if isinstance(target, EditNode) and target.kind == Kind.INDEX:
                base = target.children[0]
                if isinstance(base, EditNode) and base.kind != Kind.NAME:
                    raise ValueError("Цель присваивания по индексу требует имени матрицы")
        for index, child in enumerate(self.children):
            if isinstance(child, Placeholder):
                continue
            if self.kind in (Kind.ATTACH_UNIT, Kind.CONVERT_UNIT) and index == 1:
                valid = child.kind == Kind.UNIT
            elif self.kind in (Kind.UNIT, *_UNIT_PARTS):
                valid = child.kind in _UNIT_PARTS
            else:
                valid = child.kind not in (Kind.UNIT, *_UNIT_PARTS)
            if not valid:
                raise ValueError("Узел единицы находится вне своей конструкции")
        if (
            self.kind in (*_TEXT, *_OPERATORS, *_UNIT_TOKENS) and not isinstance(self.token, str)
            or self.kind == Kind.BOOLEAN and type(self.token) is not bool
            or self.kind == Kind.BUILTIN_CONSTANT and (
                not isinstance(self.token, str) or self.token not in BUILTIN_CONSTANTS
            )
            or self.kind == Kind.VECTORIZE and self.token not in (None, "undefined")
            or self.kind not in (*_TEXT, *_OPERATORS, *_UNIT_TOKENS, Kind.BOOLEAN, Kind.VECTORIZE,
                                 Kind.BUILTIN_CONSTANT, Kind.DERIVATIVE, Kind.LIMIT, Kind.DISCRETE_RANGE) and self.token is not None
        ):
            raise ValueError("Недопустимые данные узла")
        if self.kind == Kind.UNIT and (
            len(self.token) > MAX_UNIT_SOURCE_LENGTH or "{" in self.token or "}" in self.token
        ):
            raise ValueError("Недопустимый исходный текст единицы")
        if type(self.draft) is not bool or (self.draft and self.kind not in (*_TEXT, Kind.UNIT)):
            raise ValueError("Черновой текст допустим только у чисел и имён")
        if type(self.structured_solver) is not bool or self.structured_solver and not is_solver_call(self):
            raise ValueError("Структурное представление допустимо только у вызова solve или nsolve")


Editable: TypeAlias = EditNode | Placeholder


def _solver_name(node: Editable) -> bool:
    return isinstance(node, EditNode) and node.kind == Kind.NAME and node.token in ("solve", "nsolve")


def is_solver_call(node: Editable) -> bool:
    return isinstance(node, EditNode) and node.kind == Kind.CALL and _solver_name(node.children[0])


def solver_address(tree: Editable, address: Address) -> Address | None:
    node, ancestry = _ancestry(tree, address)
    if is_solver_call(node):
        return address
    for depth in range(len(ancestry) - 1, -1, -1):
        if is_solver_call(ancestry[depth][0]):
            return address[:depth]
    return None


def solver_vector(node: Editable) -> tuple[EditNode, int] | None:
    """Return a literal vector and its depth inside an argument's groups."""
    depth = 0
    while isinstance(node, EditNode) and node.kind == Kind.GROUP:
        node = node.children[0]
        depth += 1
    if isinstance(node, EditNode) and node.kind == Kind.MATRIX and min(node.matrix_shape) == 1:
        return node, depth
    return None


def _validate_matrix_shape(
    shape: tuple[int, int] | None, count: int, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> None:
    if type(shape) is not tuple or len(shape) != 2 or any(type(size) is not int for size in shape):
        raise ValueError("Требуются целые размеры матрицы")
    rows, cols = shape
    try:
        check_matrix_size(rows, cols, limits)
    except EngineError as error:
        raise ValueError(error.diagnostic.message) from error
    if count != rows * cols:
        raise ValueError("Число ячеек не соответствует размерам матрицы")


def matrix(rows: int, cols: int, cells: tuple[Editable, ...]) -> EditNode:
    return EditNode(Kind.MATRIX, cells, matrix_shape=(rows, cols))


def indexed(base: Editable, *indices: Editable) -> EditNode:
    return EditNode(Kind.INDEX, (base, *indices))


def cell_index(node: EditNode, row: int, col: int) -> int:
    if node.matrix_shape is None:
        raise ValueError("Для адреса ячейки нужна матрица")
    rows, cols = node.matrix_shape
    if type(row) is not int or type(col) is not int or not (0 <= row < rows and 0 <= col < cols):
        raise IndexError("Координаты ячейки за границами матрицы")
    return row * cols + col


def cell_coordinates(node: EditNode, index: int) -> tuple[int, int]:
    if node.matrix_shape is None:
        raise ValueError("Для координат ячейки нужна матрица")
    if type(index) is not int or not 0 <= index < len(node.children):
        raise IndexError("Адрес ячейки за границами матрицы")
    return divmod(index, node.matrix_shape[1])


def matrix_cell(tree: Editable, address: Address) -> tuple[Address, int, int] | None:
    for depth in range(len(address) - 1, -1, -1):
        path = address[:depth]
        parent = get_at(tree, path)
        if isinstance(parent, EditNode) and parent.kind == Kind.MATRIX:
            return (path, *cell_coordinates(parent, address[depth]))
    return None


def number(text: str, *, draft: bool | None = None) -> EditNode:
    if draft is None:
        exponent_prefix = re.fullmatch(r"(.+)[eE][+-]?", text)
        draft = (
            text in ("", ".") or re.fullmatch(r"[0-9]+\.", text) is not None
            or (exponent_prefix is not None and re.fullmatch(NUMBER_PATTERN, exponent_prefix[1]) is not None)
        )
    return EditNode(Kind.NUMBER, token=text, draft=draft)


def name(text: str, *, draft: bool = False) -> EditNode:
    return EditNode(Kind.NAME, token=text, draft=draft or not text)


def fraction(numerator: Editable = EMPTY, denominator: Editable = EMPTY) -> EditNode:
    return EditNode(Kind.BINARY, (numerator, denominator), "/")


def power(base: Editable = EMPTY, exponent: Editable = EMPTY) -> EditNode:
    return EditNode(Kind.BINARY, (base, exponent), "^")


def square_root(radicand: Editable = EMPTY) -> EditNode:
    return EditNode(Kind.SQRT, (radicand,))


def root(radicand: Editable = EMPTY, degree: Editable = EMPTY) -> EditNode:
    return EditNode(Kind.ROOT, (radicand, degree))


def group(expression: Editable = EMPTY) -> EditNode:
    return EditNode(Kind.GROUP, (expression,))


def call(function: str | Editable = EMPTY, arguments: tuple[Editable, ...] = ()) -> EditNode:
    target = name(function) if isinstance(function, str) else function
    return EditNode(Kind.CALL, (target, *arguments))


def _ancestry(tree: Editable, address: Address) -> tuple[Editable, list[tuple[EditNode, int]]]:
    branch = []
    node = tree
    for index in address:
        if (
            type(index) is not int or not isinstance(node, EditNode)
            or not 0 <= index < len(node.children)
        ):
            raise IndexError(f"Недопустимый адрес формулы: {address!r}")
        branch.append((node, index))
        node = node.children[index]
    return node, branch


def get_at(tree: Editable, address: Address) -> Editable:
    return _ancestry(tree, address)[0]


def replace_at(tree: Editable, address: Address, element: Editable) -> Editable:
    if not isinstance(element, (EditNode, Placeholder)):
        raise ValueError("Требуется элемент модели редактора")
    _, branch = _ancestry(tree, address)
    for parent, index in reversed(branch):
        structured = parent.structured_solver and (index != 0 or _solver_name(element))
        element = replace(parent, children=parent.children[:index] + (element,) + parent.children[index + 1:],
                          structured_solver=structured)
    return element


def delete_at(tree: Editable, address: Address) -> Editable:
    return replace_at(tree, address, EMPTY)


def fill_at(tree: Editable, address: Address, element: Editable) -> Editable:
    if not isinstance(get_at(tree, address), Placeholder) or isinstance(element, Placeholder):
        raise ValueError("Заполнение требует пустого места и элемента для вставки")
    return replace_at(tree, address, element)


def wrap_fraction(tree: Editable, address: Address) -> Editable:
    return replace_at(tree, address, fraction(get_at(tree, address)))


def wrap_power(tree: Editable, address: Address) -> Editable:
    return replace_at(tree, address, power(get_at(tree, address)))


def text_at(tree: Editable, position: TextPosition) -> str:
    node = get_at(tree, position.address)
    if not isinstance(node, EditNode) or node.kind not in (*_TEXT, *_UNIT_TEXT) or not isinstance(node.token, str):
        raise ValueError("Для текстового смещения требуется число или имя")
    if type(position.offset) is not int or not 0 <= position.offset <= len(node.token):
        raise IndexError("Смещение за границей текста")
    return node.token


@dataclass(frozen=True)
class EditIssue:
    code: str
    message: str
    address: Address


@dataclass(frozen=True)
class ConversionResult:
    statement: ast.Statement | None = None
    issue: EditIssue | None = None
    addresses: Mapping[int, Address] = field(default_factory=dict, compare=False, repr=False)


def _walk(tree: Editable) -> Iterator[tuple[Editable, Address]]:
    pending = [(tree, ())]
    while pending:
        node, address = pending.pop()
        yield node, address
        if isinstance(node, EditNode) and node.kind != Kind.UNIT:
            pending.extend((node.children[i], (*address, i)) for i in reversed(range(len(node.children))))


def structured_solvers(tree: Editable) -> tuple[int, ...]:
    # Serialization can add grouping nodes. Solver order survives that round-trip.
    calls = (node for node, _ in _walk(tree) if is_solver_call(node))
    return tuple(index for index, node in enumerate(calls) if node.structured_solver)


def with_solver_layouts(tree: Editable, structured: tuple[int, ...]) -> Editable:
    """Apply preorder indices in a single traversal while keeping other nodes shared."""
    remaining = set(structured)
    index = 0

    def visit(node: Editable) -> Editable:
        nonlocal index
        if isinstance(node, Placeholder) or node.kind == Kind.UNIT:
            return node
        enabled = False
        if is_solver_call(node):
            enabled = index in remaining
            remaining.discard(index)
            index += 1
        children = tuple(visit(child) for child in node.children)
        if node.structured_solver == enabled and all(a is b for a, b in zip(node.children, children, strict=True)):
            return node
        return replace(node, children=children, structured_solver=enabled)

    tree = visit(tree)
    if remaining:
        raise ValueError("Номер структурного вызова отсутствует в формуле")
    return tree


def toggle_solver_layout(tree: Editable, address: Address) -> Editable:
    node = get_at(tree, address)
    if not is_solver_call(node):
        return tree
    return replace_at(tree, address, replace(node, structured_solver=not node.structured_solver))


def _limit_issue(tree: Editable, limits: EvaluationLimits) -> EditIssue | None:
    max_depth = min(limits.max_ast_depth, DEFAULT_LIMITS.max_ast_depth)
    max_nodes = min(limits.max_ast_nodes, DEFAULT_LIMITS.max_ast_nodes)
    max_text = min(limits.max_expression_length, DEFAULT_LIMITS.max_expression_length)
    count = text_size = 0
    for node, path in _walk(tree):
        if len(path) >= max_depth:
            return EditIssue("expression_too_deep", "Превышена глубина редактируемой формулы", path)
        count += 1
        if isinstance(node, EditNode):
            try:
                if node.matrix_shape is not None:
                    check_matrix_size(*node.matrix_shape, limits)
                if node.kind == Kind.NUMBER and not node.draft:
                    literal_parts(node.token, limits, None)
                if node.kind == Kind.UNIT and not valid_unit_structure(node):
                    return EditIssue("invalid_unit_tree", "Структура единицы расходится с исходной записью", path)
            except EngineError as error:
                return EditIssue(error.diagnostic.code, error.diagnostic.message, path)
            if node.kind in (Kind.SQRT, Kind.ROOT):
                count += 1  # The engine AST also counts the implicit function name.
                text_size += len(node.kind.value)
            elif node.kind in (Kind.NAME, Kind.NUMBER, Kind.UNIT):
                text_size += len(node.token)
        if count > max_nodes:
            return EditIssue("ast_limit_exceeded", "Превышено число узлов редактируемой формулы", path)
        if text_size > max_text:
            return EditIssue("expression_too_long", "Слишком длинная редактируемая формула", path)
    return None


def _incomplete(node: Editable, address: Address) -> EditIssue | None:
    if isinstance(node, Placeholder):
        return EditIssue("missing_element", "Пустая позиция", address)
    if node.kind == Kind.UNIT and node.draft:
        return EditIssue("missing_element", "Завершите выражение физической единицы", address)
    if node.kind in _TEXT and (node.draft or not node.token):
        return EditIssue("incomplete_text", "Незавершённое число или имя", address)
    return None


def is_complete(tree: Editable) -> bool:
    return all(_incomplete(node, address) is None for node, address in _walk(tree))


def from_ast(statement: ast.Statement) -> EditNode:
    return _from_ast_with_origins(statement)[0]


def _unit_part(syntax: UnitSyntax | UnitPresentation) -> Editable:
    if syntax.kind == UnitSyntaxKind.SLOT:
        return EMPTY
    return EditNode(_UNIT_KINDS[syntax.kind], tuple(map(_unit_part, syntax.children)), syntax.token)


@lru_cache(maxsize=256)
def unit_expression(source: str) -> EditNode:
    """Keep the exact suffix and a tree parsed by the same grammar as the evaluator."""
    try:
        part = _unit_part(parse_unit_syntax(source))
    except EngineError:
        part = EditNode(Kind.UNIT_INVALID, token=source)
    return EditNode(Kind.UNIT, (part,), token=source)


@lru_cache(maxsize=256)
def unit_draft(source: str = "") -> EditNode:
    syntax, incomplete = parse_unit_draft(source)
    return EditNode(Kind.UNIT, (_unit_part(syntax),), token=source, draft=incomplete)


def valid_unit_structure(node: EditNode) -> bool:
    try:
        return node == (unit_draft(node.token) if node.draft else unit_expression(node.token))
    except EngineError:
        return False


def validate_edit_token(node: EditNode) -> None:
    if node.kind == Kind.UNIT and not valid_unit_structure(node):
        raise ValueError("Структура единицы расходится с исходной записью")
    operators = {Kind.UNARY: _UNARY, Kind.BINARY: _BINARY, Kind.COMPARISON: _COMPARISONS}
    if node.kind in operators and node.token not in operators[node.kind]:
        raise ValueError("Неизвестный оператор")
    if node.kind == Kind.NAME:
        valid = (re.fullmatch(NAME_CHAR + "*", node.token) is not None if node.draft
                 else normalize_name(node.token) == node.token)
        if not valid:
            raise ValueError("Недопустимое имя")
    if node.kind == Kind.NUMBER:
        pattern = r"[0-9.eE+-]*" if node.draft else NUMBER_PATTERN
        if re.fullmatch(pattern, node.token) is None:
            raise ValueError("Недопустимое число")


def _from_ast_with_origins(statement: ast.Statement) -> tuple[EditNode, dict[Address, ast.Statement]]:
    validate_ast(statement)
    origins: dict[Address, ast.Statement] = {}

    def convert(node: ast.Statement, address: Address) -> EditNode:
        origins[address] = node

        def make(
            kind: Kind, children: tuple[ast.Statement, ...] = (), token: str | bool | None = None,
            *, matrix_shape: tuple[int, int] | None = None,
        ) -> EditNode:
            return EditNode(
                kind, tuple(convert(child, (*address, i)) for i, child in enumerate(children)), token,
                matrix_shape=matrix_shape,
            )

        match node:
            case ast.RangeExpression(start, stop, step):
                return make(Kind.RANGE, (start, stop) if step is None else (start, stop, step))
            case ast.AttachUnit(operand, unit) | ast.ConvertUnit(operand, unit):
                kind = Kind.ATTACH_UNIT if isinstance(node, ast.AttachUnit) else Kind.CONVERT_UNIT
                return EditNode(kind, (convert(operand, (*address, 0)), unit_expression(unit.source)))
            case ast.ConstantReference(identifier):
                if (constant := builtin_constant(identifier.identifier)) is not None:
                    return make(Kind.BUILTIN_CONSTANT, token=constant.identifier)
                return make(Kind.CONSTANT, (identifier,))
            case ast.UnitDefinitionStatement(target, expression):
                return make(Kind.UNIT_DEFINITION, (target, expression))
            case ast.Number(literal):
                return number(literal, draft=False)
            case ast.Name(identifier):
                return name(identifier)
            case ast.Boolean(value):
                return make(Kind.BOOLEAN, token=value)
            case ast.MatrixLiteral(rows, cols, elements):
                return make(Kind.MATRIX, elements, matrix_shape=(rows, cols))
            case ast.IndexExpression(base, indices):
                return make(Kind.INDEX, (base, *indices))
            case ast.Unary(operator, operand):
                return make(Kind.UNARY, (operand,), operator)
            case ast.Binary(operator, left, right):
                return make(Kind.BINARY, (left, right), operator)
            case ast.Comparison(operator, left, right):
                return make(Kind.COMPARISON, (left, right), operator)
            case ast.Factorial(operand):
                return make(Kind.FACTORIAL, (operand,))
            case ast.Group(expression):
                return make(Kind.GROUP, (expression,))
            case ast.Vectorize(expression, allow_undefined):
                return make(Kind.VECTORIZE, (expression,), "undefined" if allow_undefined else None)
            case ast.Integral(expression, variable, bounds):
                return make(Kind.INTEGRAL, (expression, variable, *(bounds or ())))
            case ast.Limit(expression, variable, point, direction):
                return make(Kind.LIMIT, (expression, variable, point), direction)
            case ast.DiscreteRange(notation, expression, variable, lower, upper):
                return make(Kind.DISCRETE_RANGE, (expression, variable, lower, upper), notation)
            case ast.Derivative(notation, expression, variable, point, order):
                children = tuple(child for child in (expression, variable, point, order) if child is not None)
                return make(Kind.DERIVATIVE, children, notation)
            case ast.Call(ast.Name("sqrt"), (argument,)):
                return make(Kind.SQRT, (argument,))
            case ast.Call(ast.Name("root"), (argument, degree)):
                return make(Kind.ROOT, (argument, degree))
            case ast.Call(function, arguments):
                return make(Kind.CALL, (function, *arguments))
            case ast.Assignment(target, expression) | ast.IndexAssignment(target, expression):
                return make(Kind.ASSIGNMENT, (target, expression))
            case ast.FunctionDefinition(target, parameters, body):
                return make(Kind.DEFINITION, (target, *parameters, body))
            case ast.NumericResult(expression):
                return make(Kind.RESULT, (expression,))
            case ast.SymbolicResult(expression, transformation):
                children = (expression,) if transformation is None else (expression, transformation)
                return make(Kind.SYMBOLIC_RESULT, children)
        raise AssertionError("AST validation did not recognize the node")

    return convert(statement, ()), origins


def to_ast(tree: Editable, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> ConversionResult:
    """Convert only a filled and valid tree, reporting the first issue by address."""
    if isinstance(tree, EditNode) and tree.kind in (Kind.UNIT, *_UNIT_PARTS):
        return ConversionResult(issue=EditIssue("unit_requires_expression", "Единица требует величину", ()))
    for count, (node, address) in enumerate(_walk(tree), 1):
        if len(address) >= limits.max_ast_depth:
            return ConversionResult(issue=EditIssue("expression_too_deep", "Превышена глубина дерева", address))
        if count > limits.max_ast_nodes:
            return ConversionResult(issue=EditIssue("ast_limit_exceeded", "Превышено число элементов", address))
        if (issue := _incomplete(node, address)) is not None:
            return ConversionResult(issue=issue)
        if isinstance(node, EditNode):
            try:
                if node.matrix_shape is not None:
                    check_matrix_size(*node.matrix_shape, limits)
                if node.kind == Kind.NUMBER:
                    literal_parts(node.token, limits, None)
                if node.kind == Kind.UNIT and not valid_unit_structure(node):
                    return ConversionResult(issue=EditIssue(
                        "invalid_unit_tree", "Структура единицы расходится с исходной записью", address,
                    ))
            except EngineError as error:
                return ConversionResult(issue=EditIssue(error.diagnostic.code, error.diagnostic.message, address))

    addresses: dict[int, Address] = {}

    def convert(node: Editable, address: Address) -> ast.Statement | ast.UnitReference:
        assert isinstance(node, EditNode)  # Completion was checked above.
        if node.kind == Kind.UNIT:
            statement = ast.UnitReference(node.token)
        else:
            children = tuple(convert(child, (*address, i)) for i, child in enumerate(node.children))
            statement = _make_ast(node, children)
        addresses[id(statement)] = address
        return statement

    try:
        statement = convert(tree, ())
        validate_ast(statement, limits=limits)
    except RecursionError:
        return ConversionResult(issue=EditIssue("expression_too_deep", "Превышена глубина дерева", ()))
    except EngineError as error:
        diagnostic = error.diagnostic
        address = addresses.get(id(error.node), ()) if isinstance(error, AstValidationError) else ()
        return ConversionResult(issue=EditIssue(diagnostic.code, diagnostic.message, address))
    return ConversionResult(statement=statement, addresses=MappingProxyType(addresses))


def _make_ast(node: EditNode, children: tuple[ast.Statement | ast.UnitReference, ...]) -> ast.Statement:
    match node.kind:
        case Kind.RANGE:
            return ast.RangeExpression(*children)
        case Kind.NUMBER:
            return ast.Number(node.token)
        case Kind.NAME:
            return ast.Name(node.token)
        case Kind.BOOLEAN:
            return ast.Boolean(node.token)
        case Kind.ATTACH_UNIT:
            return ast.AttachUnit(*children)
        case Kind.CONVERT_UNIT:
            return ast.ConvertUnit(*children)
        case Kind.CONSTANT:
            return ast.ConstantReference(children[0])
        case Kind.BUILTIN_CONSTANT:
            return ast.ConstantReference(ast.Name(node.token))
        case Kind.UNIT_DEFINITION:
            return ast.UnitDefinitionStatement(*children)
        case Kind.UNARY:
            return ast.Unary(node.token, children[0])
        case Kind.BINARY:
            return ast.Binary(node.token, *children)
        case Kind.COMPARISON:
            return ast.Comparison(node.token, *children)
        case Kind.FACTORIAL:
            return ast.Factorial(children[0])
        case Kind.GROUP:
            return ast.Group(children[0])
        case Kind.VECTORIZE:
            return ast.Vectorize(children[0], node.token == "undefined")
        case Kind.INTEGRAL:
            return ast.Integral(children[0], children[1], (children[2], children[3]) if len(children) == 4 else None)
        case Kind.LIMIT:
            return ast.Limit(*children, direction=node.token)
        case Kind.DISCRETE_RANGE:
            return ast.DiscreteRange(node.token, *children)
        case Kind.DERIVATIVE:
            return ast.Derivative.from_arguments(node.token, children)
        case Kind.CALL:
            return ast.Call(children[0], children[1:])
        case Kind.SQRT | Kind.ROOT:
            return ast.Call(ast.Name(node.kind.value), children)
        case Kind.MATRIX:
            assert node.matrix_shape is not None
            return ast.MatrixLiteral(*node.matrix_shape, children)
        case Kind.INDEX:
            return ast.IndexExpression(children[0], children[1:])
        case Kind.ASSIGNMENT:
            if isinstance(children[0], ast.IndexExpression):
                return ast.IndexAssignment(*children)
            return ast.Assignment(*children)
        case Kind.DEFINITION:
            return ast.FunctionDefinition(children[0], children[1:-1], children[-1])
        case Kind.RESULT:
            return ast.NumericResult(children[0])
        case Kind.SYMBOLIC_RESULT:
            return ast.SymbolicResult(*children)
    raise AssertionError("Unknown editor kind")

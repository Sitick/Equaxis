import re
from collections.abc import Iterator
from itertools import chain, count

from lark import Lark, Token, Tree, UnexpectedInput, UnexpectedToken

from .ast import (
    DERIVATIVE_ARITY, DISCRETE_OPERATORS, LIMIT_DIRECTIONS,
    Assignment, AttachUnit, Binary, Boolean, Call, Comparison, ConstantReference, ConvertUnit, Derivative, DiscreteRange, Integral, Limit,
    Factorial, FunctionDefinition, Group,
    IndexAssignment, IndexExpression, MatrixLiteral, Name, Number, NumericResult, Span, Statement, SymbolicResult, Unary,
    UnitDefinitionStatement, UnitReference, RangeExpression, Vectorize,
)
from equaxis.units.constants import builtin_constant

from .identifiers import LOGICAL_KEYWORDS, RESERVED_NAMES
from .diagnostics import Diagnostic, EngineError
from .limits import DEFAULT_LIMITS, NUMBER_PATTERN, EvaluationLimits, check_ast, check_matrix_size, check_source, fail_limit
from .validation import NAME_CHAR, NAME_PATTERN, normalize_name, validate_parameters, validate_symbolic_result



_GRAMMAR = r"""
?start: statement | statement _ARROW [transformation] -> symbolic_result
?transformation: name | name "(" [expr ("," expr)*] ")" -> transformation_call
?statement: _UNIT name ":=" expr -> unit_definition
      | binding "=" -> numeric_result
      | binding
      | call ":=" value -> function_definition
      | value "="       -> numeric_result
      | value
?binding: name ":=" value -> assignment
        | index ":=" value -> index_assignment
?value: range_expr | expr
range_expr: expr ".." expr ["," expr]
?expr: expr _OR disjunction -> logical_or
     | disjunction
?disjunction: disjunction _XOR conjunction -> logical_xor
            | conjunction
?conjunction: conjunction _AND negation -> logical_and
            | negation
?negation: _NOT negation -> logical_not
         | comparison
?comparison: sum (COMPARISON sum)*
?sum: sum "+" term     -> add
    | sum "-" term     -> subtract
    | term
?term: term "*" unary  -> multiply
     | term "/" unary  -> divide
     | unary
?unary: "+" unary     -> positive
      | "-" unary     -> negative
      | power
?power: postfix "^" unary -> power
      | postfix
?postfix: indexed "!"  -> factorial
        | indexed
?indexed: atom | index | indexed unit -> attach_unit
index: indexed "[" [expr ("," expr)*] "]"
?atom: NUMBER          -> number
     | _TRUE           -> true
     | _FALSE          -> false
     | call
     | name
     | matrix
     | "(" value ")"   -> group
name: NAME
call: name "(" [expr ("," expr)*] ")"
    | name "(" range_argument ")"
    | name "(" expr "," unit ")" -> convert_unit
range_argument: expr ".." expr -> range_expr
unit: UNIT_TEXT
matrix: "[" [expr ("," expr)*] "]"
UNIT_TEXT: /\{[^{}]*\}/
_UNIT.2: /unit(?=\s+__NAME__\s*:=)/
COMPARISON: "==" | "!=" | "<=" | ">=" | "<" | ">"
_ARROW: "->"
NAME: /__NAME__/
NUMBER: /__NUMBER__/
%import common.WS
%ignore WS
""".replace("__NAME__", NAME_PATTERN).replace("__NUMBER__", NUMBER_PATTERN.replace(r"\.[0-9]*", r"\.(?!\.)[0-9]*"))
_GRAMMAR += "".join(
    rf"_{word.upper()}: /(?<!{NAME_CHAR}){word}(?!{NAME_CHAR})/" + "\n"
    for word in LOGICAL_KEYWORDS
)

_PARSER = Lark(_GRAMMAR, parser="lalr", propagate_positions=True, maybe_placeholders=False)
_BINARY = {
    "add": "+", "subtract": "-", "multiply": "*", "divide": "/", "power": "^",
    "logical_and": "and", "logical_xor": "xor", "logical_or": "or",
}
_UNARY = {"positive": "+", "negative": "-", "logical_not": "not"}
_HEADER_MARKS = re.compile(r"\{[^{}]*\}|[()\[\]]")


def _is_matrix(tree: Tree) -> bool:
    return tree.data == "matrix"


def _build_matrix(
    tree: Tree, limits: EvaluationLimits, source_span: Span, nodes: Iterator[int], depth: int, span: Span,
) -> MatrixLiteral:
    items = tree.children
    rows, cols = len(items), 1
    elements = items
    if any(map(_is_matrix, items)):
        if not all(map(_is_matrix, items)):
            raise EngineError(Diagnostic("invalid_matrix_shape", "Нельзя смешивать строки матрицы и скаляры", span))
        cols = len(items[0].children)
        if any(len(row.children) != cols for row in items):
            raise EngineError(Diagnostic("invalid_matrix_shape", "Строки матрицы должны быть одной длины", span))
        elements = chain.from_iterable(row.children for row in items)
    check_matrix_size(rows, cols, limits, span)
    children = []
    for element in elements:
        if _is_matrix(element):
            raise EngineError(Diagnostic("invalid_matrix_shape", "Вложенные матрицы как элементы не поддерживаются", span))
        children.append(_build(element, limits, source_span, nodes, depth + 1))
    return MatrixLiteral(rows, cols, tuple(children), span=span)


def _build(
    tree: Tree, limits: EvaluationLimits, source_span: Span, nodes: Iterator[int], depth: int = 1,
) -> Statement:
    # A function signature adds one temporary Call node before becoming an AST definition.
    if depth > limits.max_ast_depth + 1:
        fail_limit("expression_too_deep", "Превышена глубина AST", source_span)
    meta = tree.meta
    span = Span(meta.start_pos, meta.end_pos, meta.line, meta.column)
    if next(nodes) > limits.max_ast_nodes + 1:
        fail_limit("ast_limit_exceeded", "Превышено число узлов AST", span)
    kind = str(tree.data)
    if kind == "number":
        return Number(str(tree.children[0]), span=span)
    if kind == "name":
        name = normalize_name(str(tree.children[0]))
        if name is None:
            raise EngineError(Diagnostic("invalid_name", "Имя не поддерживается после нормализации NFC", span))
        return Name(name, span=span)
    if kind in ("true", "false"):
        return Boolean(kind == "true", span=span)
    if kind == "matrix":
        return _build_matrix(tree, limits, source_span, nodes, depth, span)
    if kind in ("attach_unit", "convert_unit"):
        *operands, unit_tree = tree.children
        token, = unit_tree.children
        content = UnitReference(str(token)[1:-1], span=Span(
            token.start_pos + 1, token.end_pos - 1, token.line, token.column + 1,
        ))
        if kind == "convert_unit":
            function, operand = operands
            if str(function.children[0]) != "to":
                fail_limit("invalid_unit_conversion", "Аргумент в фигурных скобках допустим только в to()", content.span)
            return ConvertUnit(_build(operand, limits, source_span, nodes, depth + 1), content, span=span)
        operand, = operands
        return AttachUnit(_build(operand, limits, source_span, nodes, depth + 1), content, span=span)
    if kind == "index" and len(tree.children) not in (2, 3):
        raise EngineError(Diagnostic("matrix_index_count", "Ожидается один или два индекса", span))
    if kind == "comparison":
        if len(tree.children) > 3:
            token = tree.children[3]
            assert isinstance(token, Token)
            position = Span(token.start_pos, token.end_pos, token.line, token.column)
            raise EngineError(Diagnostic(
                "chained_comparison", "Цепочка сравнений не поддерживается. Объедините отдельные сравнения через and", position,
            ))
        left, operation, right = tree.children
        return Comparison(
            str(operation), _build(left, limits, source_span, nodes, depth + 1),
            _build(right, limits, source_span, nodes, depth + 1), span=span,
        )
    children = [
        _build(child, limits, source_span, nodes, depth + 1) for child in tree.children if isinstance(child, Tree)
    ]
    if kind in _BINARY:
        return Binary(_BINARY[kind], *children, span=span)
    if kind in _UNARY:
        return Unary(_UNARY[kind], children[0], span=span)
    if kind == "factorial":
        return Factorial(children[0], span=span)
    if kind == "group":
        return Group(children[0], span=span)
    if kind == "call":
        if children[0].identifier == "const":
            if len(children) != 2 or not isinstance(children[1], Name):
                fail_limit("invalid_constant_reference", "const() требует один идентификатор константы", span)
            identifier = children[1]
            constant = builtin_constant(identifier.identifier)
            if constant is not None and constant.identifier != identifier.identifier:
                identifier = Name(constant.identifier, span=identifier.span)
            return ConstantReference(identifier, span=span)
        if children[0].identifier == "vectorize":
            if len(children) not in (2, 3):
                fail_limit("argument_count", "vectorize() требует выражение и необязательный модификатор undefined", span)
            if len(children) == 3 and not (isinstance(children[2], Name) and children[2].identifier == "undefined"):
                fail_limit("argument_count", "Второй аргумент vectorize() должен быть словом undefined", span)
            return Vectorize(children[1], len(children) == 3, span=span)
        name, *arguments = children
        notation = name.identifier
        if (arity := DERIVATIVE_ARITY.get(notation)) is not None:
            if len(arguments) not in (arity, arity + 1):
                fail_limit("argument_count", f"{notation}: ожидается {arity} или {arity + 1} аргументов", span)
            return Derivative.from_arguments(notation, tuple(arguments), span=span)
        if notation == "integrate":
            if len(arguments) not in (2, 4):
                fail_limit("argument_count", "integrate: ожидается 2 или 4 аргумента", span)
            operand, variable, *bounds = arguments
            return Integral(operand, variable, (bounds[0], bounds[1]) if bounds else None, span=span)
        if notation == "lim":
            if len(arguments) not in (3, 4):
                fail_limit("argument_count", "lim: ожидается 3 или 4 аргумента", span)
            direction = None
            if len(arguments) == 4:
                marker = arguments.pop()
                if not isinstance(marker, Name) or marker.identifier not in LIMIT_DIRECTIONS:
                    fail_limit("invalid_limit_direction", "Направление предела должно быть left или right", marker.span)
                direction = marker.identifier
            return Limit(*arguments, direction=direction, span=span)
        if notation in DISCRETE_OPERATORS:
            if len(arguments) != 4:
                fail_limit("argument_count", f"{notation}: ожидается 4 аргумента", span)
            return DiscreteRange(notation, *arguments, span=span)
        return Call(name, tuple(arguments), span=span)
    if kind == "assignment":
        return Assignment(*children, span=span)
    if kind == "range_expr":
        return RangeExpression(*children, span=span)
    if kind == "unit_definition":
        return UnitDefinitionStatement(*children, span=span)
    if kind == "index":
        return IndexExpression(children[0], tuple(children[1:]), span=span)
    if kind == "index_assignment":
        return IndexAssignment(*children, span=span)
    if kind == "function_definition":
        signature, body = children
        if isinstance(signature, ConstantReference):
            fail_limit("invalid_assignment_target", "Встроенная константа недопустима как цель присваивания", signature.span)
        if isinstance(signature, Vectorize):
            fail_limit("reserved_name", "Зарезервированное имя: vectorize", signature.span)
        if not isinstance(signature, Call):
            fail_limit("invalid_function_definition", "Определение функции требует имён параметров", signature.span)
        return FunctionDefinition(signature.function, validate_parameters(signature.arguments), body, span=span)
    if kind == "numeric_result":
        return NumericResult(children[0], span=span)
    if kind == "transformation_call":
        return Call(children[0], tuple(children[1:]), span=span)
    if kind == "symbolic_result":
        operand = children[0]
        if isinstance(operand, (Assignment, IndexAssignment, FunctionDefinition, UnitDefinitionStatement, NumericResult)):
            fail_limit("invalid_symbolic_result", "Оператор -> завершает отдельное выражение без присваивания или знака =", span)
        result = SymbolicResult(*children, span=span)
        validate_symbolic_result(result)
        return result
    raise ValueError(f"Unknown grammar rule: {kind}")


def parse(source: str, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> Statement:
    """Parse one statement, raising EngineError with source coordinates on failure."""
    check_source(source, limits)
    source_span = Span(0, len(source), 1, 1)
    try:
        node = _build(_PARSER.parse(source), limits, source_span, count(1))
        check_ast(node, limits, source_span=source_span)
        return node
    except UnexpectedInput as error:
        at_end = isinstance(error, UnexpectedToken) and error.token.type == "$END"
        offset = len(source) if at_end else error.pos_in_stream
        line = source.count("\n", 0, offset) + 1
        column = offset - source.rfind("\n", 0, offset)
        span = Span(offset, min(offset + 1, len(source)), line, column)
        arrow = offset - 1 if offset > 0 and source[offset - 1:offset + 1] == "->" else offset
        if source[arrow:arrow + 2] == "->":
            span = Span(arrow, arrow + 2, line, column + arrow - offset)
            fail_limit("invalid_symbolic_result", "Оператор -> допустим только в конце отдельного выражения", span)
        if source[offset:offset + 1] in ("{", "}"):
            raise EngineError(Diagnostic("unit_syntax_error", "Некорректный блок единицы в фигурных скобках", span)) from error
        raise EngineError(Diagnostic("syntax_error", "Некорректное выражение", span)) from error
    except RecursionError as error:
        raise EngineError(Diagnostic(
            "expression_too_deep", "Выражение слишком глубоко вложено", source_span,
        )) from error


def assignment_target(source: str, limits: EvaluationLimits = DEFAULT_LIMITS) -> str | None:
    """Recover a leading definition target even with invalid parameters or RHS."""
    match = re.match(r"\s*(" + NAME_PATTERN + r")\s*", source)
    if match is None or match.end(1) - match.start(1) > limits.max_expression_length:
        return None
    name = normalize_name(match[1])
    start = match.end()
    if source.startswith(":=", start):
        return name
    opener = source[start:start + 1]
    if opener not in ("(", "["):
        return None
    if name in RESERVED_NAMES:
        return None
    closer = ")" if opener == "(" else "]"
    depth = 0
    for marker in _HEADER_MARKS.finditer(source, start):
        token = marker.group()
        if token == opener:
            depth += 1
        elif token == closer:
            depth -= 1
            if depth == 0:
                return name if re.compile(r"\s*:=").match(source, marker.end()) else None
    return None

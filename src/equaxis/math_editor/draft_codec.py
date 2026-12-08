"""Versioned, Qt-free source notation for structural worksheet drafts."""

import json
import re

from equaxis.engine import EngineError
from equaxis.engine.ast import DERIVATIVE_ARITY
from equaxis.engine.limits import DEFAULT_LIMITS, NUMBER_PATTERN, EvaluationLimits
from equaxis.engine.validation import NAME_CHAR, _BINARY, _COMPARISONS, _UNARY

from .model import (
    EMPTY, Editable, EditNode, Kind, Placeholder, _limit_issue, _UNIT_PARTS, matrix,
    unit_draft, unit_expression, validate_edit_token,
)

VERSION = 1
HEADER = f"@{VERSION} "
MAX_DRAFT_BYTES = DEFAULT_LIMITS.max_expression_length * 16
_FUNCTIONS = {
    "sqrt": Kind.SQRT, "root": Kind.ROOT, "to": Kind.CONVERT_UNIT, "const": Kind.CONSTANT,
    "@integrate": Kind.INTEGRAL, "@call": Kind.CALL, "@def": Kind.DEFINITION, "@unitdef": Kind.UNIT_DEFINITION, "@vectorize": Kind.VECTORIZE,
}
_FUNCTION_NAMES = {kind: name for name, kind in _FUNCTIONS.items()}
_CALCULUS_TAGS = {
    "@lim": (Kind.LIMIT, None),
    "@limleft": (Kind.LIMIT, "left"),
    "@limright": (Kind.LIMIT, "right"),
    "@sumrange": (Kind.DISCRETE_RANGE, "sum_range"),
    "@prodrange": (Kind.DISCRETE_RANGE, "prod_range"),
}
_CALCULUS_NAMES = {value: key for key, value in _CALCULUS_TAGS.items()}
_INFIX = {**dict.fromkeys(_BINARY, Kind.BINARY), **dict.fromkeys(_COMPARISONS, Kind.COMPARISON)}
_NUMBER = NUMBER_PATTERN.replace(r"\.[0-9]*", r"\.(?!\.)[0-9]*")
_TOKEN = re.compile(
    rf'\s+|"(?:[^"\\\x00-\x1f]|\\.)*"|{_NUMBER}|@[a-z]+|{NAME_CHAR}+|:=|\.\.|==|!=|<=|>=|->|[?!()\[\]{{}},=<>+*/^-]'
)


def _validate_size(source: str) -> None:
    if not isinstance(source, str) or len(source) > MAX_DRAFT_BYTES:
        raise ValueError("Недопустимый размер строки черновика")
    try:
        size = len(source.encode("utf-8"))
    except UnicodeError as error:
        raise ValueError("Строка черновика должна быть в UTF-8") from error
    if size > MAX_DRAFT_BYTES:
        raise ValueError("Недопустимый размер строки черновика")


def _validate_tree(tree: Editable, limits: EvaluationLimits) -> None:
    if not isinstance(tree, (EditNode, Placeholder)) or isinstance(tree, EditNode) and tree.kind in _UNIT_PARTS:
        raise ValueError("Требуется дерево выражения или целой единицы")
    if (issue := _limit_issue(tree, limits)) is not None:
        raise ValueError(issue.message)


def encode_draft(tree: Editable, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> str:
    """Serialize an editor tree without evaluating it or discarding empty slots."""
    _validate_tree(tree, limits)

    def encode(node):
        if isinstance(node, Placeholder):
            return "?"
        validate_edit_token(node)
        if node.kind == Kind.UNIT:
            token = json.dumps(node.token, ensure_ascii=False)
            return "{" + token + ("?" if node.draft else "") + "}"
        children = tuple(map(encode, node.children))
        match node.kind:
            case Kind.NUMBER | Kind.NAME:
                if node.draft:
                    tag = "@n" if node.kind == Kind.NUMBER else "@id"
                    return f"{tag}({json.dumps(node.token, ensure_ascii=False)})"
                return node.token
            case Kind.BOOLEAN:
                return "true" if node.token else "false"
            case Kind.BUILTIN_CONSTANT:
                return f"@constant({node.token})"
            case Kind.BINARY | Kind.COMPARISON:
                return f"({children[0]} {node.token} {children[1]})"
            case Kind.UNARY:
                return f"({node.token} {children[0]})"
            case Kind.GROUP:
                return f"({children[0]})"
            case Kind.RESULT | Kind.FACTORIAL:
                mark = "=" if node.kind == Kind.RESULT else "!"
                return f"({children[0]} {mark})"
            case Kind.SYMBOLIC_RESULT:
                suffix = f" {children[1]}" if len(children) == 2 else ""
                return f"({children[0]} ->{suffix})"
            case Kind.ASSIGNMENT:
                return f"({children[0]} := {children[1]})"
            case Kind.ATTACH_UNIT:
                return f"({children[0]} {children[1]})" if children[1] != "?" else f"({children[0]} {{?}})"
            case Kind.RANGE:
                return f"({children[0]} .. {','.join(children[1:])})"
            case Kind.INDEX:
                return f"({children[0]} [{','.join(children[1:])}])"
            case Kind.MATRIX:
                rows, cols = node.matrix_shape
                return "[" + ",".join("[" + ",".join(children[row*cols:(row+1)*cols]) + "]"
                                      for row in range(rows)) + "]"
            case Kind.VECTORIZE if node.token == "undefined":
                return f"@vectorizeundef({children[0]})"
            case Kind.DERIVATIVE:
                return f"@{node.token}({','.join(children)})"
            case Kind.LIMIT | Kind.DISCRETE_RANGE:
                return f"{_CALCULUS_NAMES[node.kind, node.token]}({','.join(children)})"
            case _:
                return f"{_FUNCTION_NAMES[node.kind]}({','.join(children)})"

    result = HEADER + encode(tree)
    _validate_size(result)
    return result


class _DraftReader:
    def __init__(self, source: str, limits: EvaluationLimits):
        self.source = source
        self.offset = len(HEADER)
        self.depth_limit = min(limits.max_ast_depth, DEFAULT_LIMITS.max_ast_depth)
        self.nodes_left = min(limits.max_ast_nodes, DEFAULT_LIMITS.max_ast_nodes)
        self.token = self._next()

    def _next(self) -> str:
        while self.offset < len(self.source):
            match = _TOKEN.match(self.source, self.offset)
            if match is None:
                raise ValueError(f"Недопустимый символ черновика в позиции {self.offset + 1}")
            self.offset = match.end()
            if not match[0].isspace():
                return match[0]
        return ""

    def take(self, expected: str | None = None) -> str:
        token = self.token
        if not token or expected is not None and token != expected:
            raise ValueError(f"Ожидалось {expected or 'выражение'} в строке черновика")
        self.token = self._next()
        return token

    def quoted(self) -> str:
        token = self.take()
        if not token.startswith('"'):
            raise ValueError("Ожидалась строка в кавычках")
        value = json.loads(token)
        value.encode("utf-8")
        return value

    def arguments(self, end: str, depth: int) -> tuple[Editable, ...]:
        items = [self.expression(depth)]
        while self.token == ",":
            self.take(",")
            items.append(self.expression(depth))
        self.take(end)
        return tuple(items)

    def unit(self) -> Editable:
        if self.token == "?":
            self.take("?")
            node = EMPTY
        else:
            token = self.quoted()
            if self.token == "?":
                self.take("?")
                node = unit_draft(token)
                if not node.draft:
                    raise ValueError("Маркер черновика у завершённой единицы")
            else:
                node = unit_expression(token)
        self.take("}")
        return node

    def parenthesized(self, depth: int) -> EditNode:
        if self.token in _UNARY:
            operator = self.take()
            node = EditNode(Kind.UNARY, (self.expression(depth),), operator)
        else:
            left = self.expression(depth)
            node = self.after_left(left, depth)
        self.take(")")
        return node

    def after_left(self, left: Editable, depth: int) -> EditNode:
        if self.token == ")":
            return EditNode(Kind.GROUP, (left,))
        operator = self.take()
        if operator in _INFIX:
            return EditNode(_INFIX[operator], (left, self.expression(depth)), operator)
        if operator == ":=":
            return EditNode(Kind.ASSIGNMENT, (left, self.expression(depth)))
        if operator == "->":
            children = (left,) if self.token == ")" else (left, self.expression(depth))
            return EditNode(Kind.SYMBOLIC_RESULT, children)
        if operator in ("!", "="):
            kind = Kind.RESULT if operator == "=" else Kind.FACTORIAL
            return EditNode(kind, (left,))
        if operator == "{":
            self.count(depth)
            return EditNode(Kind.ATTACH_UNIT, (left, self.unit()))
        if operator == "[":
            return EditNode(Kind.INDEX, (left, *self.arguments("]", depth)))
        if operator == "..":
            right = self.expression(depth)
            if self.token == ",":
                self.take(",")
                return EditNode(Kind.RANGE, (left, right, self.expression(depth)))
            return EditNode(Kind.RANGE, (left, right))
        raise ValueError("Недопустимый оператор в строке черновика")

    def matrix(self, depth: int) -> EditNode:
        rows = []
        while True:
            self.take("[")
            row = self.arguments("]", depth)
            if rows and len(row) != len(rows[0]):
                raise ValueError("Строки матрицы имеют разную длину")
            rows.append(row)
            if self.token != ",":
                break
            self.take(",")
        self.take("]")
        return matrix(len(rows), len(rows[0]), tuple(cell for row in rows for cell in row))

    def count(self, depth: int) -> None:
        self.nodes_left -= 1
        if depth >= self.depth_limit or self.nodes_left < 0:
            raise ValueError("Превышена глубина или число узлов черновика")

    def expression(self, depth: int = 0) -> Editable:
        self.count(depth)
        token = self.take()
        if token == "?":
            return EMPTY
        if token == "(":
            return self.parenthesized(depth + 1)
        if token == "[":
            return self.matrix(depth + 1)
        if token == "{":
            node = self.unit()
            if node is EMPTY:
                raise ValueError("Используйте ? для пустой позиции")
            return node
        if token in _FUNCTIONS and self.token == "(":
            self.take("(")
            return EditNode(_FUNCTIONS[token], self.arguments(")", depth + 1))
        if token in _CALCULUS_TAGS:
            self.take("(")
            kind, notation = _CALCULUS_TAGS[token]
            return EditNode(kind, self.arguments(")", depth + 1), notation)
        if token == "@constant":
            self.take("(")
            identifier = self.take()
            self.take(")")
            return EditNode(Kind.BUILTIN_CONSTANT, token=identifier)
        if token.startswith("@") and token[1:] in DERIVATIVE_ARITY:
            self.take("(")
            return EditNode(Kind.DERIVATIVE, self.arguments(")", depth + 1), token[1:])
        if token == "@vectorizeundef" and self.token == "(":
            self.take("(")
            return EditNode(Kind.VECTORIZE, self.arguments(")", depth + 1), "undefined")
        if token in ("@n", "@id"):
            self.take("(")
            node = EditNode(Kind.NUMBER if token == "@n" else Kind.NAME, token=self.quoted(), draft=True)
            self.take(")")
        elif token in ("true", "false"):
            node = EditNode(Kind.BOOLEAN, token=token == "true")
        elif re.fullmatch(NUMBER_PATTERN, token):
            node = EditNode(Kind.NUMBER, token=token)
        else:
            node = EditNode(Kind.NAME, token=token)
        validate_edit_token(node)
        return node


def decode_draft(source: str, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> Editable:
    """Read one draft string under the same structural limits as the editor."""
    _validate_size(source)
    if not source.startswith(HEADER):
        raise ValueError("Неизвестная версия строки черновика")
    try:
        reader = _DraftReader(source, limits)
        tree = reader.expression()
        if reader.token:
            raise ValueError("Лишние данные в конце строки черновика")
        _validate_tree(tree, limits)
        return tree
    except (EngineError, UnicodeError) as error:
        raise ValueError("Недопустимые данные в строке черновика") from error

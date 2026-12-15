"""Validated interchange for formula fragments, independent of the system clipboard."""

import json
import re
from dataclasses import dataclass

from equaxis.engine import EngineError, parse, serialize
from equaxis.engine.limits import DEFAULT_LIMITS, EvaluationLimits, check_matrix_size
from equaxis.units.parser import MAX_UNIT_DEPTH

from .cursor import Cursor, Position, _at_edge
from .editing import (
    CommandResult, EditorState, _commit, _leaf_cursor, edit_text, replace_indices, replace_selection, selected_content,
)
from .matrix_editing import paste_cells
from .model import (
    EMPTY, Editable, EditIssue, EditNode, Kind, Placeholder, _limit_issue, _validate_matrix_shape, from_ast, get_at, indexed,
    matrix, matrix_cell, to_ast, unit_draft, unit_expression, validate_edit_token, _STATEMENTS, _UNIT_PARTS,
)
from .navigation import editing_context
from .selection import IndexFragment, IndexRange, LinearRange, MatrixFragment, MatrixRange, SubtreeRange, TextRange
from .unit_editing import paste_unit_fragment, unit_range


MIME_TYPE = "application/x-equaxis-expression+json"
LEGACY_MIME_TYPE = "application/x-pymath-expression+json"
EXPRESSION_MIME_TYPES = (MIME_TYPE, LEGACY_MIME_TYPE)
FORMAT_VERSION = 3
MAX_CLIPBOARD_BYTES = DEFAULT_LIMITS.max_expression_length * 32
_FIELDS = {"kind", "children", "token", "draft"}
_MATRIX_FIELDS = _FIELDS | {"rows", "cols"}
# Ordinary text, including Base64, contains none of the characters that affect nesting.
_JSON_STRUCTURE = re.compile(r'["\\{}\[\]]')


class ClipboardError(ValueError):
    pass


@dataclass(frozen=True)
class ClipboardData:
    text: str
    internal: bytes | None = None


def _check_token(node: EditNode) -> None:
    try:
        validate_edit_token(node)
    except ValueError as error:
        raise ClipboardError(str(error)) from error


def encode_tree(tree: Editable, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> bytes:
    return _encode_content(tree, limits)


def _encode_content(content: Editable | IndexFragment | MatrixFragment, limits: EvaluationLimits) -> bytes:
    fragment = None
    if isinstance(content, IndexFragment):
        fragment, tree = "indices", indexed(EMPTY, content.first, content.second)
    elif isinstance(content, MatrixFragment):
        fragment, tree = "cells", content.tree
    else:
        tree = content
    if isinstance(tree, EditNode) and tree.kind in _UNIT_PARTS:
        raise ClipboardError("Требуется целая единица")
    if (issue := _limit_issue(tree, limits)) is not None:
        raise ClipboardError(issue.message)

    def encode(node: Editable) -> dict:
        if isinstance(node, Placeholder):
            return {"kind": "placeholder"}
        _check_token(node)
        data = {
            "kind": node.kind.value, "children": [encode(child) for child in node.children],
            "token": node.token, "draft": node.draft,
        }
        if node.matrix_shape is not None:
            data["rows"], data["cols"] = node.matrix_shape
        if node.structured_solver:
            data["structured_solver"] = True
        return data

    document = {"version": FORMAT_VERSION, "tree": encode(tree)}
    if fragment:
        document["fragment"] = fragment
    payload = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_CLIPBOARD_BYTES:
        raise ClipboardError("Слишком большой объём данных в буфере обмена")
    return payload


def _unique_members(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ClipboardError("Повторяющееся поле в формуле буфера обмена")
    return result


def _check_json_depth(document: str, max_depth: int, *, envelope_depth: int = 0) -> None:
    # The envelope adds one object. An edit node can add an object and a children array.
    max_json_depth = envelope_depth + 1 + 2 * max_depth
    depth = 0
    quoted = False
    escaped_at = -1
    for token in _JSON_STRUCTURE.finditer(document):
        index = token.start()
        char = document[index]
        if quoted:
            if index == escaped_at:
                continue
            if char == '\\':
                escaped_at = index + 1
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "{[":
            depth += 1
            if depth > max_json_depth:
                raise ClipboardError("Превышена глубина формулы в буфере обмена")
        elif char in "}]":
            depth -= 1
            if depth < 0:
                raise ClipboardError("Повреждённые данные формулы в буфере обмена")


def decode_tree(payload: bytes, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> Editable:
    content = _decode_content(payload, limits)
    if isinstance(content, (IndexFragment, MatrixFragment)):
        raise ClipboardError("Ожидается дерево формулы")
    return content


def _decode_content(payload: bytes, limits: EvaluationLimits) -> Editable | IndexFragment | MatrixFragment:
    if len(payload) > MAX_CLIPBOARD_BYTES:
        raise ClipboardError("Слишком большой объём данных в буфере обмена")
    max_depth = min(limits.max_ast_depth, DEFAULT_LIMITS.max_ast_depth)
    try:
        text = payload.decode("utf-8")
        _check_json_depth(text, max_depth + MAX_UNIT_DEPTH + 3)
        document = json.loads(text, object_pairs_hook=_unique_members)
    except ClipboardError:
        raise
    except (ValueError, RecursionError) as error:
        raise ClipboardError("Повреждённые данные формулы в буфере обмена") from error
    if not isinstance(document, dict) or document.keys() not in ({"version", "tree"}, {"version", "tree", "fragment"}):
        raise ClipboardError("Некорректный формат формулы в буфере обмена")
    fragment = document.get("fragment")
    if "fragment" in document and fragment not in ("indices", "cells"):
        raise ClipboardError("Неизвестный фрагмент формулы")
    if type(document["version"]) is not int or not 1 <= document["version"] <= FORMAT_VERSION:
        raise ClipboardError("Версия формулы в буфере обмена не поддерживается")

    max_text = min(limits.max_expression_length, DEFAULT_LIMITS.max_expression_length)
    # Unit structure has its own grammar and node limits. Keep decoding bounded before validating it.
    remaining = min(limits.max_ast_nodes, DEFAULT_LIMITS.max_ast_nodes) + 2 * max_text
    text_size = 0

    def decode(data: object, depth: int) -> Editable:
        nonlocal remaining, text_size
        if depth > max_depth + MAX_UNIT_DEPTH + 3:
            raise ClipboardError("Превышена глубина формулы в буфере обмена")
        remaining -= 1
        if remaining < 0:
            raise ClipboardError("Превышено число узлов формулы в буфере обмена")
        if data == {"kind": "placeholder"}:
            return EMPTY
        if not isinstance(data, dict) or not isinstance(data.get("children"), list):
            raise ClipboardError("Некорректный узел формулы в буфере обмена")
        if len(data["children"]) > remaining:
            raise ClipboardError("Превышено число узлов формулы в буфере обмена")
        try:
            kind = Kind(data.get("kind"))
            if document["version"] == 1 and kind == Kind.BUILTIN_CONSTANT:
                raise ClipboardError("Недопустимый тип константы в версии формулы из буфера обмена")
            fields = _MATRIX_FIELDS if kind == Kind.MATRIX else _FIELDS
            optional = {"structured_solver"} if document["version"] >= 3 and kind == Kind.CALL else set()
            if not fields <= data.keys() <= fields | optional:
                raise ClipboardError("Некорректные поля узла формулы в буфере обмена")
            shape = None
            if kind == Kind.MATRIX:
                shape = (data["rows"], data["cols"])
                _validate_matrix_shape(shape, len(data["children"]))
                _validate_matrix_shape(shape, len(data["children"]), limits)
            if kind in (Kind.INDEX, Kind.RANGE) and len(data["children"]) not in (2, 3):
                raise ClipboardError("Недопустимое число дочерних узлов индексирования")
            token = data["token"]
            if kind in (Kind.NUMBER, Kind.NAME, Kind.UNIT) and isinstance(token, str):
                text_size += len(token)
                if text_size > max_text:
                    raise ClipboardError("Слишком длинный текст формулы в буфере обмена")
            children = tuple(decode(child, depth + 1) for child in data["children"])
            node = EditNode(kind, children, token, data["draft"], matrix_shape=shape,
                            structured_solver=data.get("structured_solver", False))
        except ClipboardError:
            raise
        except (ValueError, TypeError) as error:
            raise ClipboardError("Недопустимый узел формулы в буфере обмена") from error
        _check_token(node)
        return node

    tree = decode(document["tree"], 1)
    if isinstance(tree, EditNode) and tree.kind in _UNIT_PARTS:
        raise ClipboardError("Требуется целая единица")
    if (issue := _limit_issue(tree, limits)) is not None:
        raise ClipboardError(issue.message)
    if fragment == "indices":
        if not isinstance(tree, EditNode) or tree.kind != Kind.INDEX or len(tree.children) != 3 or tree.children[0] != EMPTY:
            raise ClipboardError("Некорректный фрагмент индексов")
        return IndexFragment(*tree.children[1:])
    if fragment == "cells":
        if not isinstance(tree, EditNode) or tree.kind != Kind.MATRIX:
            raise ClipboardError("Ожидается область матрицы")
        return MatrixFragment(tree)
    return tree


def plain_expression(node: Editable) -> str:
    """Readable clipboard preview. Only the structured payload is a draft format."""
    result = to_ast(node)
    if result.statement is not None:
        return serialize(result.statement)
    return _draft_text(node)


def _draft_text(node: Editable) -> str:
    if isinstance(node, Placeholder):
        return "□"
    children = tuple(_draft_text(child) for child in node.children)
    match node.kind:
        case Kind.NAME | Kind.NUMBER:
            return node.token + ("□" if node.draft else "")
        case Kind.BOOLEAN:
            return "true" if node.token else "false"
        case Kind.UNIT:
            return "{" + node.token + ("" if node.draft else "}")
        case Kind.UNARY:
            return node.token + "(" + children[0] + ")"
        case Kind.BINARY | Kind.COMPARISON:
            left, right = children
            if isinstance(node.children[0], EditNode) and node.children[0].kind in (Kind.BINARY, Kind.COMPARISON):
                left = "(" + left + ")"
            if isinstance(node.children[1], EditNode) and node.children[1].kind in (Kind.BINARY, Kind.COMPARISON):
                right = "(" + right + ")"
            if node.token in ("/", "^") and node.children[1] == EMPTY:
                right = ""
            return left + node.token + right
        case Kind.GROUP:
            return "(" + children[0] + ")"
        case Kind.FACTORIAL:
            return "(" + children[0] + ")!"
        case Kind.CALL:
            args = list(children[1:])
            missing_last = bool(args) and node.children[-1] == EMPTY
            if missing_last:
                args[-1] = ""
            return children[0] + "(" + ",".join(args) + ("" if missing_last else ")")
        case Kind.INTEGRAL:
            return f"integrate({','.join(children)})"
        case Kind.LIMIT:
            arguments = (*children, node.token) if node.token is not None else children
            return f"lim({','.join(arguments)})"
        case Kind.DISCRETE_RANGE:
            return f"{node.token}({','.join(children)})"
        case Kind.DERIVATIVE:
            return f"{node.token}({','.join(children)})"
        case Kind.SQRT | Kind.ROOT | Kind.VECTORIZE:
            if node.kind == Kind.VECTORIZE and node.token == "undefined":
                return "vectorize(" + children[0] + ",undefined)"
            return node.kind.value + "(" + ",".join(children) + ")"
        case Kind.ASSIGNMENT | Kind.UNIT_DEFINITION:
            return ("unit " if node.kind == Kind.UNIT_DEFINITION else "") + children[0] + " :=" + (
                " " + children[1] if node.children[1] != EMPTY else "")
        case Kind.DEFINITION:
            return children[0] + "(" + ",".join(children[1:-1]) + ") := " + children[-1]
        case Kind.RESULT:
            return children[0] + " ="
        case Kind.SYMBOLIC_RESULT:
            return children[0] + " ->" + (f" {children[1]}" if len(children) == 2 else "")
        case Kind.RANGE:
            return children[0] + '..' + children[1] + (',' + children[2] if len(children) == 3 else '')
        case Kind.ATTACH_UNIT:
            return children[0] + children[1]
        case Kind.CONVERT_UNIT:
            return "to(" + ",".join(children) + ")"
        case Kind.CONSTANT:
            return "const(" + children[0] + ")"
        case Kind.BUILTIN_CONSTANT:
            return f"const({node.token})"
        case Kind.INDEX:
            return children[0] + "[" + ",".join(children[1:]) + "]"
        case Kind.MATRIX:
            rows, cols = node.matrix_shape
            return "[" + ",".join("[" + ",".join(children[row * cols:(row + 1) * cols]) + "]"
                                   for row in range(rows)) + "]"
    # Individual unit subnodes normally use unit_range; keep an explicit slot otherwise.
    return "□"


def _tsv_text(tree: EditNode) -> str:
    rows, cols = tree.matrix_shape
    return "\n".join(
        "\t".join("" if cell == EMPTY else plain_expression(cell) for cell in tree.children[r * cols:(r + 1) * cols])
        for r in range(rows)
    ) + "\n"


def _decode_tsv(text: str, limits: EvaluationLimits) -> EditNode:
    lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    grid = [line.split("\t") for line in lines]
    rows, cols = len(grid), len(grid[0])
    if any(len(row) != cols for row in grid):
        raise ClipboardError("Строки таблицы должны иметь одинаковое число столбцов")
    check_matrix_size(rows, cols, DEFAULT_LIMITS)
    check_matrix_size(rows, cols, limits)
    if rows * cols + 1 > min(limits.max_ast_nodes, DEFAULT_LIMITS.max_ast_nodes):
        raise ClipboardError("Превышено число узлов редактируемой формулы")
    cells = []
    for row in grid:
        for text in row:
            value = text.strip()
            if not value:
                cells.append(EMPTY)
            else:
                cells.append(from_ast(parse(value, limits=limits)))
    return matrix(rows, cols, tuple(cells))


def copy_content(state: EditorState) -> ClipboardData | None:
    if state.selected is not None and (target := unit_range(state)) is not None:
        original = get_at(state.tree, target.path)
        source = original.token[target.start:target.end]
        if target.whole:
            fragment = original
        else:
            try:
                fragment = unit_draft(source)
            except EngineError:
                fragment = unit_expression(source)
        return ClipboardData(f"{{{source}}}", encode_tree(fragment))
    content = selected_content(state)
    if content is None:
        if isinstance(state.selected, LinearRange):
            raise ClipboardError("Для копирования выделите целые операнды с однозначным знаком или конструкцию целиком")
        return None
    if isinstance(content, str):
        return ClipboardData(content)
    internal = _encode_content(content, DEFAULT_LIMITS)
    if isinstance(content, IndexFragment):
        values = [to_ast(child).statement for child in (content.first, content.second)]
        text = ", ".join(serialize(value) if value is not None else "⟦пустой или незавершённый индекс⟧" for value in values)
        return ClipboardData(text, internal)
    if isinstance(content, MatrixFragment):
        return ClipboardData(_tsv_text(content.tree), internal)
    return ClipboardData(plain_expression(content), internal)


def _paste_issue(state: EditorState, code: str, message: str) -> CommandResult:
    return CommandResult(state, EditIssue(code, message, state.cursor.address))


def _paste_indices(state: EditorState, fragment: IndexFragment, limits: EvaluationLimits) -> CommandResult:
    if isinstance(state.selected, IndexRange):
        return replace_selection(state, fragment, limits=limits)
    cursor = state.cursor
    if state.selected is None and cursor.position == Position.SLOT and cursor.address and cursor.address[-1] > 0:
        address = cursor.address[:-1]
        parent = get_at(state.tree, address)
        if parent.kind == Kind.INDEX and all(child == EMPTY for child in parent.children[1:]):
            return replace_indices(state, address, fragment, limits=limits)
    return _paste_issue(state, "invalid_index_selection", "Выделите оба индекса или установите курсор в пустые индексы")


def paste_content(
    state: EditorState, data: ClipboardData, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    internal_issue = None
    tree = None
    if data.internal is not None:
        try:
            tree = _decode_content(data.internal, limits)
        except ClipboardError as error:
            internal_issue = str(error)
    if tree is None and len(data.text) > min(limits.max_expression_length, DEFAULT_LIMITS.max_expression_length):
        return _paste_issue(state, "expression_too_long", "Текст в буфере обмена слишком длинный")
    text = data.text.strip() if tree is None else ""
    if (target := unit_range(state)) is not None:
        if isinstance(tree, EditNode) and tree.kind == Kind.UNIT:
            return paste_unit_fragment(state, target, tree.token, limits=limits)
        if tree is not None:
            return _paste_issue(state, "invalid_unit_clipboard", "В области единицы требуется фрагмент единицы")
        if text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        if not text:
            return _paste_issue(state, "invalid_unit_clipboard", "В буфере обмена нет единицы")
        return paste_unit_fragment(state, target, text, limits=limits)
    normalized = data.text.replace("\r\n", "\n")
    tabular = tree is None and (
        "\t" in normalized or "\n" in normalized.removesuffix("\n") or (not text and "\n" in normalized)
    )
    if tree is None and not text and not tabular:
        return _paste_issue(state, "invalid_clipboard", internal_issue or "В буфере обмена нет формулы")

    cursor = _leaf_cursor(state)
    selected = state.selected
    if isinstance(tree, IndexFragment):
        return _paste_indices(state, tree, limits)
    if isinstance(selected, IndexRange):
        if tree is not None:
            return _paste_issue(state, "invalid_index_selection", "Для замены нужны два индекса")
        try:
            parsed = from_ast(parse(f"_[{text}]", limits=limits))
        except EngineError:
            return _paste_issue(state, "invalid_index_selection", "Для замены нужны два индекса через запятую")
        if parsed.kind != Kind.INDEX or len(parsed.children) != 3 or parsed.children[0] != EditNode(Kind.NAME, token="_"):
            return _paste_issue(state, "invalid_index_selection", "Для замены нужны два индекса через запятую")
        return _paste_indices(state, IndexFragment(*parsed.children[1:]), limits)
    if tabular:
        try:
            tree = MatrixFragment(_decode_tsv(normalized, limits))
        except EngineError as error:
            if "\t" in normalized or isinstance(selected, MatrixRange):
                return _paste_issue(state, error.diagnostic.code, str(error))
            try:
                tree = from_ast(parse(text, limits=limits))
            except EngineError:
                return _paste_issue(state, error.diagnostic.code, str(error))
        except ValueError as error:
            return _paste_issue(state, "invalid_matrix_clipboard", str(error))
    if isinstance(tree, MatrixFragment):
        tree = tree.tree
        if isinstance(selected, MatrixRange) or selected is None and matrix_cell(state.tree, cursor.address) is not None:
            return paste_cells(state, tree, limits=limits)
    if isinstance(selected, MatrixRange):
        if tree is None:
            try:
                tree = from_ast(parse(text, limits=limits))
            except EngineError as error:
                return _paste_issue(state, error.diagnostic.code, error.diagnostic.message)
        if not isinstance(tree, EditNode) or tree.kind != Kind.MATRIX:
            tree = matrix(1, 1, (tree,)) if isinstance(tree, Placeholder) or tree.kind not in (
                *_STATEMENTS, Kind.UNIT,
            ) else None
        if tree is None:
            return _paste_issue(state, "invalid_matrix_selection", "Для замены области нужна матрица")
        return paste_cells(state, tree, limits=limits)
    if isinstance(selected, TextRange) or selected is None and cursor.position == Position.TEXT:
        target = selected if isinstance(selected, TextRange) else TextRange(cursor.address, cursor.offset, cursor.offset)
        if tree is not None:
            original = get_at(state.tree, target.address)
            if not isinstance(tree, EditNode) or tree.kind != original.kind:
                return _paste_issue(state, "invalid_text_replacement", "Для поддерева выделите весь операнд или пустой слот")
            text = tree.token
        if not text:
            return _paste_issue(state, "invalid_text_replacement", "В буфере обмена нет текста для вставки")
        return edit_text(state, target, text, limits=limits)

    replacement = isinstance(selected, (SubtreeRange, LinearRange))
    if not replacement and cursor.position != Position.SLOT:
        return _paste_issue(state, "invalid_position", "Выделите операнд или установите курсор в пустой слот")
    if tree is None:
        try:
            tree = from_ast(parse(text, limits=limits))
        except EngineError as error:
            diagnostic = error.diagnostic
            return _paste_issue(state, diagnostic.code, diagnostic.message)
    if isinstance(tree, EditNode) and tree.kind == Kind.UNIT:
        path = selected.address if isinstance(selected, SubtreeRange) else cursor.address
        parent = get_at(state.tree, path[:-1])
        if not path or path[-1] != 1 or not isinstance(parent, EditNode) or parent.kind not in (
            Kind.ATTACH_UNIT, Kind.CONVERT_UNIT,
        ):
            return _paste_issue(state, "unit_requires_expression", "Для вставки единицы нужна позиция единицы")
    trailing = _at_edge(tree, (), right=True)
    end_context = editing_context(tree, trailing)
    if end_context.position == Position.AFTER:
        end_node = get_at(tree, end_context.address)
        # Match the position outside the unit reached by closing it with }.
        if isinstance(end_node, EditNode) and end_node.kind == Kind.ATTACH_UNIT:
            trailing = end_context
    if replacement:
        return replace_selection(state, tree, limits=limits, cursor=trailing)
    address = cursor.address
    destination = Cursor((*address, *trailing.address), trailing.position, trailing.offset)
    return _commit(state, address, tree, destination, limits=limits)

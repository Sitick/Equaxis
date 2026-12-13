"""Pure commands on an immutable formula and its cursor."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace

from equaxis.engine.ast import Binary, Comparison, Factorial, Unary, RangeExpression
from equaxis.engine.limits import DEFAULT_LIMITS, NUMBER_PATTERN, EvaluationLimits
from equaxis.engine.serializer import inline_needs_group
from equaxis.engine.validation import NAME_CHAR, normalize_name

from .cursor import Cursor, Position, _at_edge, after_replacement, beginning, end, is_valid
from .model import (
    Address, EMPTY, Editable, EditIssue, EditNode, Kind, Placeholder, _STATEMENTS, _limit_issue, get_at, indexed, name,
    number, replace_at,
)
from .selection import (
    DefinitionParametersRange, IndexFragment, IndexRange, LinearRange, MatrixFragment, MatrixRange,
    SelectedRange, Selection, SubtreeRange, TextRange,
)


_OPERATOR_KINDS = {Kind.BINARY: Binary, Kind.COMPARISON: Comparison, Kind.FACTORIAL: Factorial, Kind.UNARY: Unary,
                   Kind.RANGE: RangeExpression}


@dataclass(frozen=True)
class EditorState:
    tree: Editable
    cursor: Cursor
    selection: Selection | None = None

    def __post_init__(self) -> None:
        if not is_valid(self.tree, self.cursor):
            raise ValueError("Недопустимый курсор для формулы")
        if self.selection is not None and (
            self.selection.active != self.cursor
            or self.selection.anchor == self.cursor and self.selection.matrix_address is None
            or not is_valid(self.tree, self.selection.anchor)
        ):
            raise ValueError("Недопустимое выделение для формулы")
        if self.selection is not None and (path := self.selection.matrix_address) is not None:
            depth = len(path)
            matrix = get_at(self.tree, path)
            if (
                not isinstance(matrix, EditNode) or matrix.kind != Kind.MATRIX
                or any(len(p) <= depth or p[:depth] != path for p in (self.selection.anchor.address, self.cursor.address))
            ):
                raise ValueError("Недопустимое выделение ячеек")

    @classmethod
    def start(cls, tree: Editable = EMPTY) -> EditorState:
        if isinstance(tree, EditNode) and tree.children:
            return cls(tree, _at_edge(tree.children[0], (0,)))
        return cls(tree, _at_edge(tree, (), right=isinstance(tree, EditNode) and tree.kind == Kind.BOOLEAN))

    @property
    def selected(self) -> SelectedRange | None:
        return self.selection.normalized(self.tree) if self.selection is not None else None

    def move(self, cursor: Cursor, *, extend: bool = False, structural: bool = False) -> EditorState:
        anchor = self.selection.anchor if self.selection is not None else self.cursor
        selection = Selection(anchor, cursor, structural=structural) if extend and cursor != anchor else None
        return replace(self, cursor=cursor, selection=selection)

    def select_all(self) -> EditorState:
        return self.move(beginning()).move(end(), extend=True)

    def select_cells(self, path: Address, anchor: Cursor, active: Cursor) -> EditorState:
        return EditorState(self.tree, active, Selection(anchor, active, path))

    def select_definition_parameters(self, path: Address, *, forward: bool = True) -> EditorState:
        region = DefinitionParametersRange(path)
        anchor = region.edge(self.tree, right=not forward)
        active = region.edge(self.tree, right=forward)
        return self.move(anchor).move(active, extend=True)

    def expand_selection(self) -> EditorState:
        selected = self.selected
        if selected is None and self.cursor.position == Position.PARAMETERS_AFTER:
            return self.select_definition_parameters(self.cursor.address[:-1], forward=False)
        address = self.cursor.address if selected is None else selected.address
        region: SubtreeRange | IndexRange
        index_child = None
        if isinstance(selected, SubtreeRange):
            if not address:
                return self
            index_child = address[-1]
            address = address[:-1]
        if isinstance(selected, (DefinitionParametersRange, IndexRange, MatrixRange)):
            region = SubtreeRange(address)
        else:
            if address and isinstance(get_at(self.tree, address), Placeholder):
                index_child = address[-1]
                address = address[:-1]
            node = get_at(self.tree, address)
            if (isinstance(node, EditNode) and node.kind == Kind.DEFINITION and index_child is not None
                    and (0 < index_child < len(node.children) - 1 or index_child == 0 and len(node.children) == 2)):
                return self.select_definition_parameters(address, forward=self.selection is None or self.selection.forward)
            region = (
                IndexRange(address)
                if index_child in (1, 2) and isinstance(node, EditNode) and node.kind == Kind.INDEX
                and len(node.children) == 3 else SubtreeRange(address)
            )
        forward = self.selection is None or self.selection.forward
        return self.move(region.edge(self.tree, right=not forward)).move(
            region.edge(self.tree, right=forward), extend=True,
        )


def selected_content(state: EditorState) -> str | Editable | IndexFragment | MatrixFragment | None:
    selected = state.selected
    return selected.extract(state.tree) if selected is not None else None


def replace_element(state: EditorState, address: Address, element: Editable) -> EditorState:
    try:
        tree = replace_at(state.tree, address, element)
    except ValueError:
        return state
    if _limit_issue(tree, DEFAULT_LIMITS) is not None:
        return state
    return EditorState(tree, after_replacement(tree, address, state.cursor))


@dataclass(frozen=True)
class CommandResult:
    state: EditorState
    issue: EditIssue | None = None


def _commit(
    state: EditorState, address: Address, element: Editable, cursor: Cursor,
    *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    if (address == (1,) and element == EMPTY and isinstance(state.tree, EditNode)
            and state.tree.kind == Kind.SYMBOLIC_RESULT):
        address = ()
        element = EditNode(Kind.SYMBOLIC_RESULT, state.tree.children[:1])
        cursor = Cursor((), Position.AFTER)
    try:
        tree = replace_at(state.tree, address, element)
    except ValueError as error:
        return CommandResult(state, EditIssue("invalid_position", str(error), address))
    if (issue := _limit_issue(tree, limits)) is not None:
        return CommandResult(state, issue)
    return CommandResult(EditorState(tree, cursor))


def _try_replace(
    state: EditorState, address: Address, element: Editable, cursor: Cursor,
) -> EditorState:
    return _commit(state, address, element, cursor).state


def _text_node(text: str, kind: Kind, offset: int) -> tuple[EditNode, int]:
    if kind == Kind.NUMBER:
        node = number(text)
        if not node.draft and not re.fullmatch(NUMBER_PATTERN, text):
            node = number(text, draft=True)
        return node, offset
    canonical = normalize_name(text)
    if canonical is not None:
        offset = min(len(unicodedata.normalize("NFC", text[:offset])), len(canonical))
        from .model import name_index_split
        incomplete_index = name_index_split(canonical) == len(canonical)-1
        return name(canonical, draft=incomplete_index), offset
    return name(text, draft=True), offset


def _leaf_cursor(state: EditorState) -> Cursor:
    cursor = state.cursor
    node = get_at(state.tree, cursor.address)
    if cursor.position in (Position.BEFORE, Position.AFTER):
        if isinstance(node, Placeholder):
            return Cursor(cursor.address, Position.SLOT)
        if node.kind in (Kind.NUMBER, Kind.NAME):
            offset = len(node.token) if cursor.position == Position.AFTER else 0
            return Cursor(cursor.address, Position.TEXT, offset)
    return cursor


def _input_number(text: str) -> bool:
    return re.fullmatch(NUMBER_PATTERN, text) is not None or number(text).draft


def _input_name(text: str) -> bool:
    return bool(text) and normalize_name(text[0]) is not None and re.fullmatch(NAME_CHAR + "+", text) is not None


def edit_text(
    state: EditorState, selection: TextRange, content: str, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    address, start, stop = selection.address, selection.start, selection.end
    node = get_at(state.tree, address)
    text = node.token[:start] + content + node.token[stop:]
    if not text:
        return _commit(state, address, EMPTY, Cursor(address, Position.SLOT), limits=limits)
    accepts = _input_number if node.kind == Kind.NUMBER else _input_name
    if content and not accepts(text):
        return CommandResult(state, EditIssue(
            "invalid_text_replacement", "Вставка должна сохранять число или имя в этой позиции", address,
        ))
    edited, offset = _text_node(text, node.kind, start + len(content))
    return _commit(state, address, edited, Cursor(address, Position.TEXT, offset), limits=limits)


def replace_selection(
    state: EditorState, content: str | Editable | IndexFragment, *, limits: EvaluationLimits = DEFAULT_LIMITS,
    cursor: Cursor | None = None,
) -> CommandResult:
    selected = state.selected
    if isinstance(selected, MatrixRange):
        if isinstance(content, Placeholder):
            node = get_at(state.tree, selected.address)
            cells = list(node.children)
            paths = selected.addresses(state.tree)
            for path in paths:
                cells[path[-1]] = EMPTY
            cursor = Cursor(paths[0], Position.SLOT)
            return _commit(state, selected.address, replace(node, children=tuple(cells)), cursor, limits=limits)
        return CommandResult(state, EditIssue("invalid_matrix_selection", "Для замены области нужна матрица", selected.address))
    if isinstance(content, IndexFragment):
        if isinstance(selected, IndexRange):
            return replace_indices(state, selected.address, content, limits=limits)
        return CommandResult(state, EditIssue("invalid_replacement", "Для пары выделите оба индекса", state.cursor.address))
    if isinstance(selected, IndexRange):
        if isinstance(content, Placeholder):
            return replace_indices(state, selected.address, IndexFragment(EMPTY, EMPTY), limits=limits)
        return CommandResult(state, EditIssue("invalid_replacement", "Для замены нужны два индекса", selected.address))
    if isinstance(selected, TextRange) and isinstance(content, str):
        return edit_text(state, selected, content, limits=limits)
    if isinstance(selected, SubtreeRange) and not isinstance(content, str):
        address = selected.address
        destination = _at_edge(content, address, right=True) if cursor is None else replace(
            cursor, address=(*address, *cursor.address),
        )
        return _commit(state, address, content, destination, limits=limits)
    if isinstance(selected, LinearRange) and not isinstance(content, str):
        if not selected.editable:
            return CommandResult(state, EditIssue(
                "unsafe_linear_range", "Для правки выделите целые операнды с однозначным знаком или конструкцию целиком",
                selected.address,
            ))
        try:
            chain, address = selected.splice(state.tree, content)
        except ValueError as error:
            return CommandResult(state, EditIssue("invalid_position", str(error), selected.address))
        destination = _at_edge(content, address, right=True) if cursor is None else replace(
            cursor, address=(*address, *cursor.address),
        )
        return _commit(state, selected.address, chain, destination, limits=limits)
    return CommandResult(state, EditIssue("invalid_replacement", "Содержимое не подходит для выделения", state.cursor.address))


def replace_indices(
    state: EditorState, address: Address, fragment: IndexFragment, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    node = get_at(state.tree, address)
    tree = indexed(node.children[0], fragment.first, fragment.second)
    cursor = _at_edge(fragment.first, (*address, 1))
    return _commit(state, address, tree, cursor, limits=limits)


def delete_selection(state: EditorState) -> CommandResult:
    from .unit_editing import delete_unit

    selected = state.selected
    if isinstance(selected, DefinitionParametersRange):
        return remove_definition_parameters(state, selected.address)
    if selected is not None and (result := delete_unit(state, backward=True)) is not None:
        return result
    return replace_selection(state, "" if isinstance(selected, TextRange) else EMPTY)


def remove_definition_parameters(state: EditorState, address: Address) -> CommandResult:
    definition = get_at(state.tree, address)
    target, body = definition.children[0], definition.children[-1]
    assignment = EditNode(Kind.ASSIGNMENT, (target, body))
    return _commit(state, address, assignment, _at_edge(target, (*address, 0), right=True))


def insert_character(state: EditorState, character: str) -> EditorState:
    """Apply one character from the input method, preserving unfinished tokens."""
    if len(character) != 1:
        return state
    from .unit_editing import declare_unit, insert_unit, type_unit

    if (result := type_unit(state, character)) is not None:
        return result.state
    if character == "{":
        return insert_unit(state).state
    if character == " " and state.tree == name("unit") and _leaf_cursor(state).offset == 4:
        return declare_unit(state).state
    selected = state.selected
    if isinstance(selected, (IndexRange, MatrixRange)):
        return state
    if isinstance(selected, TextRange):
        return edit_text(state, selected, character).state
    if isinstance(selected, (SubtreeRange, LinearRange)):
        removed = delete_selection(state)
        if removed.issue is not None:
            return state
        inserted = insert_character(removed.state, character)
        return state if inserted is removed.state else inserted
    cursor = _leaf_cursor(state)
    address = cursor.address
    current = get_at(state.tree, address)
    if (cursor == Cursor((), Position.AFTER) and isinstance(current, EditNode)
            and current.kind == Kind.SYMBOLIC_RESULT and len(current.children) == 1
            and normalize_name(character) is not None):
        tree = EditNode(Kind.SYMBOLIC_RESULT, (*current.children, name(character)))
        return _try_replace(state, (), tree, Cursor((1,), Position.TEXT, 1))
    candidate = None
    if cursor.position == Position.TEXT:
        text = current.token
        offset = cursor.offset
        if len(text) >= DEFAULT_LIMITS.max_expression_length:
            return state
        candidate = text[:offset] + character + text[offset:]
        if (current.kind == Kind.NUMBER and _input_number(candidate)) or (
            current.kind == Kind.NAME and _input_name(candidate)
        ):
            node, offset = _text_node(candidate, current.kind, offset + 1)
            return _try_replace(state, address, node, Cursor(address, Position.TEXT, offset))

    if character in ("+", "-", "*"):
        return _insert_operator(state, cursor, character)
    if cursor.position == Position.SLOT:
        if character in "0123456789.":
            node = number(character)
        elif normalize_name(character) is not None:
            node = name(character)
        else:
            return state
        return _try_replace(state, address, node, Cursor(address, Position.TEXT, len(node.token)))
    return state


def _insert_operator(state: EditorState, cursor: Cursor, operator: str) -> EditorState:
    address = cursor.address
    node = get_at(state.tree, address)
    if isinstance(node, EditNode) and node.kind in (*_STATEMENTS, Kind.UNIT):
        return state
    if operator in ("+", "-") and (
        cursor.position in (Position.SLOT, Position.BEFORE)
        or cursor.position == Position.TEXT and cursor.offset == 0 and node.token
    ):
        nested = (*address, 0)
        if isinstance(node, Placeholder):
            position = Cursor(nested, Position.SLOT)
        elif cursor.position == Position.TEXT:
            position = Cursor(nested, Position.TEXT, 0)
        else:
            position = Cursor(nested, Position.BEFORE)
        return _try_replace(state, address, EditNode(Kind.UNARY, (node,), operator), position)

    return _insert_infix(state, Kind.BINARY, operator).state


def _finished_operand(node: Editable, cursor: Cursor) -> EditNode | None:
    if isinstance(node, Placeholder) or node.kind in (*_STATEMENTS, Kind.UNIT):
        return None
    if cursor.position != Position.AFTER and not (
        cursor.position == Position.TEXT and cursor.offset == len(node.token)
    ):
        return None
    if not node.draft:
        return node
    if node.kind == Kind.NUMBER and re.fullmatch(NUMBER_PATTERN, node.token):
        return number(node.token, draft=False)
    from .model import name_index_split
    if node.kind == Kind.NAME and normalize_name(node.token) == node.token and node.token!='_' and name_index_split(node.token) != len(node.token)-1:
        return name(node.token)
    return None


def _linear_parent(parent: EditNode, index: int) -> bool:
    return parent.kind == Kind.UNARY or (
        index == 1
        and (parent.kind == Kind.COMPARISON or parent.kind == Kind.BINARY and parent.token not in ("/", "^"))
    )


def _operator_target(
    state: EditorState, address: Address, kind: Kind, operator: str | None,
) -> Address:
    # Only the right edge of an inline expression participates in precedence climbing.
    while address:
        parent = get_at(state.tree, address[:-1])
        if not _linear_parent(parent, address[-1]) or not inline_needs_group(
            _OPERATOR_KINDS[parent.kind], parent.token, _OPERATOR_KINDS[kind], operator, right=True,
        ):
            break
        address = address[:-1]
    return address


def _insert_infix(
    state: EditorState, kind: Kind, operator: str | None, *, limits: EvaluationLimits = DEFAULT_LIMITS,
    selected: SubtreeRange | None = None,
) -> CommandResult:
    cursor = _leaf_cursor(state) if selected is None else selected.edge(state.tree, right=True)
    path = cursor.address
    current = get_at(state.tree, path)
    if isinstance(current, Placeholder):
        left = current
        if operator not in ("/", "^"):
            return CommandResult(state, EditIssue("missing_operand", "Введите левый операнд", path))
    else:
        left = current if selected is not None and current.kind not in _STATEMENTS else _finished_operand(current, cursor)
        if left is None:
            return CommandResult(state, EditIssue("invalid_operand", "Установите курсор после операнда", path))
    address = _operator_target(state, path, kind, operator) if selected is None and isinstance(left, EditNode) else path
    if address != path:
        parent = get_at(state.tree, address)
        # Keep a valid trailing decimal literal when the cursor was inside the wrapped tree.
        left = parent if left is current else replace_at(parent, path[len(address):], left)
    if selected is None and isinstance(left, EditNode) and left.kind == kind:
        if kind == Kind.COMPARISON:
            return CommandResult(state, EditIssue(
                "chained_comparison", "Разделите сравнения скобками или логической операцией", address,
            ))
        if kind == Kind.FACTORIAL:
            return CommandResult(state, EditIssue("repeated_factorial", "Повторный факториал требует скобок", address))
    children = (left,) if kind == Kind.FACTORIAL else (left, EMPTY)
    next_cursor = Cursor(address, Position.AFTER) if kind == Kind.FACTORIAL else Cursor((*address, 1), Position.SLOT)
    return _commit(state, address, EditNode(kind, children, operator), next_cursor, limits=limits)


def delete_character(state: EditorState, *, backward: bool) -> EditorState:
    cursor = _leaf_cursor(state)
    if cursor.position != Position.TEXT:
        return state
    address = cursor.address
    node = get_at(state.tree, address)
    offset = cursor.offset - backward
    if offset < 0 or offset >= len(node.token):
        return state
    text = node.token[:offset] + node.token[offset + 1:]
    if not text:
        return _try_replace(state, address, EMPTY, Cursor(address, Position.SLOT))
    edited, offset = _text_node(text, node.kind, offset)
    return _try_replace(state, address, edited, Cursor(address, Position.TEXT, offset))

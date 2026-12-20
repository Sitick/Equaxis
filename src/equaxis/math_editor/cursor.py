"""Qt-free positions and traversal rules for a particular editor tree."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .model import (
    CALCULUS_KINDS, Address, Editable, EditNode, Kind, Placeholder, TextPosition, _UNIT_TEXT, get_at, solver_address,
    solver_vector, text_at,
)


class Position(StrEnum):
    BEFORE = "before"
    AFTER = "after"
    TEXT = "text"
    SLOT = "slot"
    DIRECTION = "direction"
    PARAMETERS_AFTER = "parameters_after"


@dataclass(frozen=True)
class Cursor:
    address: Address
    position: Position
    offset: int | None = None


def _is_text(node: Editable) -> bool:
    return isinstance(node, EditNode) and node.kind in (Kind.NAME, Kind.NUMBER, *_UNIT_TEXT)


def leaf_cursor(node: Editable, cursor: Cursor) -> Cursor:
    if cursor.position in (Position.BEFORE, Position.AFTER):
        if isinstance(node, Placeholder):
            return Cursor(cursor.address, Position.SLOT)
        if node.kind in (Kind.NAME, Kind.NUMBER):
            return Cursor(cursor.address, Position.TEXT, len(node.token) if cursor.position == Position.AFTER else 0)
    return cursor


def editing_context(tree: Editable, cursor: Cursor) -> Cursor:
    """Find the editable position behind an ordinary inline boundary."""
    node = get_at(tree, cursor.address)
    if cursor.position in (Position.BEFORE, Position.AFTER):
        editable = leaf_cursor(node, cursor)
        if editable is not cursor:
            return editable
        if node.kind == Kind.UNIT and _is_text(child := node.children[0]):
            return _at_edge(child, (*cursor.address, 0), right=cursor.position == Position.AFTER)
        if (node.kind in (Kind.COMPARISON, Kind.ASSIGNMENT, Kind.DEFINITION, Kind.RANGE)
                or node.kind == Kind.BINARY and node.token not in ("/", "^")):
            right = cursor.position == Position.AFTER
            index = len(node.children) - 1 if right else 0
            child = node.children[index]
            # Keep the trailing deletion stop for an unfinished operator. Leading
            # aliases still have the root edge or the empty operand for deletion.
            incomplete = isinstance(child, Placeholder) or (
                node.kind != Kind.DEFINITION and isinstance(node.children[0], Placeholder)
            )
            if not right or not incomplete:
                return editing_context(tree, _at_edge(child, (*cursor.address, index), right))
        # A leading result marker wraps a statement; neither boundary is an operand.
        if (node.kind == Kind.RESULT and cursor.position == Position.BEFORE
                and isinstance(node.children[0], EditNode)
                and node.children[0].kind in (Kind.ASSIGNMENT, Kind.DEFINITION, Kind.UNIT_DEFINITION)):
            return editing_context(tree, Cursor((*cursor.address, 0), Position.BEFORE))
    return cursor


def parameters_edge(definition: EditNode, address: Address, *, right: bool) -> Cursor:
    # Attach the closing edge to the body path, immediately before the body itself.
    if right:
        return Cursor((*address, len(definition.children) - 1), Position.PARAMETERS_AFTER)
    return _at_edge(definition.children[0], (*address, 0), right=True)


def parameters_owner(tree: Editable, cursor: Cursor) -> Address | None:
    if not cursor.address or (cursor.address[-1] != 0 and cursor.position != Position.PARAMETERS_AFTER):
        return None
    address = cursor.address[:-1]
    parent = get_at(tree, address)
    if isinstance(parent, EditNode) and parent.kind == Kind.DEFINITION:
        if cursor == parameters_edge(parent, address, right=cursor.position == Position.PARAMETERS_AFTER):
            return address
    return None


def is_valid(tree: Editable, cursor: Cursor) -> bool:
    if not isinstance(cursor.address, tuple) or not isinstance(cursor.position, Position):
        return False
    try:
        node = get_at(tree, cursor.address)
        if cursor.position == Position.TEXT:
            text_at(tree, TextPosition(cursor.address, cursor.offset))
            return True
    except (IndexError, ValueError):
        return False
    if cursor.offset is not None:
        return False
    if cursor.position == Position.SLOT:
        return isinstance(node, Placeholder)
    if cursor.position == Position.DIRECTION:
        return isinstance(node, EditNode) and node.kind == Kind.LIMIT and node.token is not None
    if cursor.position == Position.PARAMETERS_AFTER:
        return parameters_owner(tree, cursor) is not None
    return not cursor.address or (not _is_text(node) and not isinstance(node, Placeholder))


def beginning() -> Cursor:
    return Cursor((), Position.BEFORE)


def end() -> Cursor:
    return Cursor((), Position.AFTER)


def _at_edge(node: Editable, address: Address, right: bool = False) -> Cursor:
    if isinstance(node, Placeholder):
        return Cursor(address, Position.SLOT)
    if _is_text(node):
        return Cursor(address, Position.TEXT, len(node.token) if right else 0)
    return Cursor(address, Position.AFTER if right else Position.BEFORE)


def positions(tree: Editable) -> tuple[Cursor, ...]:
    """Depth-first traversal in model order, with both ends of the root exposed."""
    result = []

    def visit(node: Editable, path: Address) -> None:
        structural = not isinstance(node, Placeholder) and not _is_text(node)
        edges = structural or not path
        if edges:
            result.append(Cursor(path, Position.BEFORE))
        if isinstance(node, Placeholder):
            result.append(Cursor(path, Position.SLOT))
        elif _is_text(node):
            result.extend(Cursor(path, Position.TEXT, offset) for offset in range(len(node.token) + 1))
        else:
            for index, child in enumerate(node.children):
                if node.kind == Kind.DEFINITION and index == len(node.children) - 1:
                    result.append(parameters_edge(node, path, right=True))
                visit(child, (*path, index))
            if node.kind == Kind.LIMIT and node.token is not None:
                result.append(Cursor(path, Position.DIRECTION))
        if edges:
            result.append(Cursor(path, Position.AFTER))

    visit(tree, ())
    return tuple(result)


def step(tree: Editable, cursor: Cursor, *, right: bool) -> Cursor:
    stops = positions(tree)
    index = stops.index(cursor) + (1 if right else -1)
    return stops[min(max(index, 0), len(stops) - 1)]


def local_edge(tree: Editable, cursor: Cursor, *, right: bool) -> Cursor:
    return _at_edge(get_at(tree, cursor.address), cursor.address, right)


def next_slot(tree: Editable, cursor: Cursor, *, forward: bool) -> Cursor | None:
    stops = positions(tree)
    start = stops.index(cursor)
    order = stops[start + 1:] + stops[:start] if forward else stops[:start][::-1] + stops[start + 1:][::-1]
    return next((stop for stop in order if stop.position == Position.SLOT), None)


def symbolic_argument_tab(tree: Editable, cursor: Cursor, *, forward: bool) -> Cursor | None:
    if not isinstance(tree, EditNode) or tree.kind != Kind.SYMBOLIC_RESULT or len(tree.children) != 2:
        return None
    expression, label = tree.children
    if label.kind != Kind.CALL or len(label.children) < 2:
        return None
    if len(cursor.address) >= 2 and cursor.address[0] == 1 and cursor.address[1] > 0:
        index = cursor.address[1] + (1 if forward else -1)
    elif cursor.address[:1] == (1,) and cursor.position != Position.AFTER:
        index = 1 if forward else 0
    elif cursor in (end(), Cursor((1,), Position.AFTER)):
        if forward:
            return None if cursor == end() else end()
        index = len(label.children) - 1
    elif forward:
        index = 1
    else:
        return None
    if index == 0:
        return _at_edge(expression, (0,), right=True)
    if index == len(label.children):
        return end()
    return _at_edge(label.children[index], (1, index), right=not forward)


def matrix_argument_tab(tree: Editable, cursor: Cursor, *, forward: bool) -> Cursor | None:
    exit_edge = Position.AFTER if forward else Position.BEFORE
    if not cursor.address or cursor.position != exit_edge:
        return None
    address, index = cursor.address[:-1], cursor.address[-1]
    parent = get_at(tree, address)
    if parent.kind != Kind.CALL or index == 0:
        return None
    matrix = parent.children[index]
    if not isinstance(matrix, EditNode) or matrix.kind != Kind.MATRIX:
        return None
    target = index + (1 if forward else -1)
    if not 1 <= target < len(parent.children):
        return None
    argument = parent.children[target]
    if isinstance(argument, EditNode) and argument.kind == Kind.MATRIX:
        cell = 0 if forward else len(argument.children) - 1
        return _at_edge(argument.children[cell], (*address, target, cell), right=not forward)
    return _at_edge(argument, (*address, target), right=not forward)


def solver_argument_tab(tree: Editable, cursor: Cursor, *, forward: bool) -> Cursor | None:
    address = solver_address(tree, cursor.address)
    if address is None:
        return None
    node = get_at(tree, address)
    if not node.structured_solver or len(node.children) == 1:
        return None
    if address == cursor.address:
        entry = Position.BEFORE if forward else Position.AFTER
        if cursor.position != entry:
            return None
        index = 1 if forward else len(node.children) - 1
    else:
        index = cursor.address[len(address)] + (1 if forward else -1)
    if not 1 <= index < len(node.children):
        return Cursor(address, Position.AFTER if forward else Position.BEFORE)
    argument = node.children[index]
    target = (*address, index)
    if (vector := solver_vector(argument)) is not None:
        matrix, depth = vector
        cell = 0 if forward else len(matrix.children) - 1
        return _at_edge(matrix.children[cell], (*target, *((0,) * depth), cell), right=not forward)
    return _at_edge(argument, target, right=not forward)


def calculus_argument_tab(tree: Editable, cursor: Cursor, *, forward: bool) -> Cursor | None:
    for depth in range(len(cursor.address), -1, -1):
        address = cursor.address[:depth]
        node = get_at(tree, address)
        if not isinstance(node, EditNode) or node.kind not in CALCULUS_KINDS:
            continue
        if depth == len(cursor.address):
            if cursor.position == Position.DIRECTION:
                return Cursor(address, Position.AFTER) if forward else _at_edge(node.children[2], (*address, 2), right=True)
            entry = Position.BEFORE if forward else Position.AFTER
            if cursor.position != entry:
                continue
            index = 0 if forward else len(node.children) - 1
        else:
            index = cursor.address[depth] + (1 if forward else -1)
        if not 0 <= index < len(node.children):
            return Cursor(address, Position.AFTER if forward else Position.BEFORE)
        return _at_edge(node.children[index], (*address, index), right=not forward)
    return None


def vertical_target(tree: Editable, cursor: Cursor, *, up: bool) -> Address | None:
    """Find the nearest ancestor with a related upper or lower branch."""
    node = tree
    target = None
    for depth, branch in enumerate(cursor.address):
        if isinstance(node, EditNode):
            upper = None
            if node.kind == Kind.UNIT_QUOTIENT or (node.kind == Kind.BINARY and node.token == "/"):
                upper = 0
            elif node.kind in (Kind.ROOT, Kind.UNIT_POWER) or (node.kind == Kind.BINARY and node.token == "^"):
                upper = 1
            elif node.kind == Kind.SYMBOLIC_RESULT and len(node.children) == 2:
                upper = 1
            if node.kind in (Kind.INTEGRAL, Kind.DISCRETE_RANGE) and branch in (2, 3):
                destination = 3 if up else 2
                if branch != destination:
                    target = (*cursor.address[:depth], destination)
            if node.kind == Kind.LIMIT and (up and branch != 0 or not up and branch == 0):
                target = (*cursor.address[:depth], 0 if up else 2)
            if upper is not None:
                destination = upper if up else 1 - upper
                if branch != destination:
                    target = (*cursor.address[:depth], destination)
            node = node.children[branch]
    return target


def after_replacement(tree: Editable, address: Address, previous: Cursor) -> Cursor:
    """Keep unaffected paths. Replaced descendants move to the inserted element."""
    if previous.address[:len(address)] != address and is_valid(tree, previous):
        return previous
    node = get_at(tree, address)
    if previous.address == address and previous.position == Position.TEXT and _is_text(node):
        return Cursor(address, Position.TEXT, min(previous.offset, len(node.token)))
    return _at_edge(node, address)

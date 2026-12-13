"""Conservative navigation coalescing. All structural positions remain addressable."""

from collections.abc import Callable, Iterator

from .cursor import Cursor, Position, _at_edge, _is_text, parameters_edge, parameters_owner, positions
from .editing import EditorState
from .model import Address, Editable, EditNode, Kind, Placeholder, get_at
from .selection import SelectedRange, _inline_chain, _order


def editing_context(tree: Editable, cursor: Cursor) -> Cursor:
    """Find the editable position behind an ordinary inline boundary."""
    node = get_at(tree, cursor.address)
    if cursor.position in (Position.BEFORE, Position.AFTER):
        if isinstance(node, Placeholder):
            return Cursor(cursor.address, Position.SLOT)
        if node.kind in (Kind.NAME, Kind.NUMBER):
            return Cursor(cursor.address, Position.TEXT, len(node.token) if cursor.position == Position.AFTER else 0)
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


def horizontal_step(tree: Editable, cursor: Cursor, *, right: bool,
                    visual_key: Callable[[Cursor], tuple[float, ...]]) -> Cursor:
    """Group adjacent aliases only, so progress is monotone even at coincident carets."""
    stops = positions(tree)
    groups = []
    for stop in stops:
        context, geometry = editing_context(tree, stop), visual_key(stop)
        # Text bearings add half a layout pixel at root edges. This is padding,
        # not an extra editable position; unrelated contexts never use this tolerance.
        if groups and groups[-1][0][0] == context and _same_caret(groups[-1][0][1], geometry):
            groups[-1][1].append(stop)
        else:
            groups.append(((context, geometry), [stop]))
    index = next(i for i, (_, members) in enumerate(groups) if cursor in members)
    target = min(max(index + (1 if right else -1), 0), len(groups) - 1)
    members = groups[target][1]
    # Prefer the editable alias, independent of traversal direction.
    return next((p for p in members if p == editing_context(tree, p)), members[-1])


def _neighbor_edges(node: Editable, path: Address, *, right: bool, anchor: Cursor | None) -> Iterator[Cursor]:
    if anchor is not None:
        yield _at_edge(node, path, not right)
        if anchor.address[:len(path)] == path and len(anchor.address) > len(path):
            # Shrinking back into a container can restore the selection of one of
            # its children before the active edge reaches the original caret.
            indices = range(len(node.children)) if right else range(len(node.children) - 1, -1, -1)
            for index in indices:
                yield from _neighbor_edges(node.children[index], (*path, index), right=right, anchor=anchor)
                if index == anchor.address[len(path)]:
                    return
    yield _at_edge(node, path, right)


def _structural_stops(tree: Editable, cursor: Cursor, *, right: bool, anchor: Cursor | None) -> Iterator[Cursor]:
    path = cursor.address
    node = get_at(tree, path)
    if (owner := parameters_owner(tree, cursor)) is not None and (cursor.position == Position.PARAMETERS_AFTER) != right:
        definition = get_at(tree, owner)
        if (anchor is None or not anchor.address or anchor.address[:-1] != owner
                or not 0 < anchor.address[-1] < len(definition.children) - 1):
            cursor = parameters_edge(definition, owner, right=right)
            yield cursor
            path = cursor.address
            node = get_at(tree, path)
    if cursor.position == Position.DIRECTION:
        if not right:
            index = len(node.children) - 1
            yield _at_edge(node.children[index], (*path, index))
        yield _at_edge(node, path, right)
    elif cursor.position != Position.PARAMETERS_AFTER or right:
        edge = _at_edge(node, path, right)
        if cursor != edge:
            if anchor is not None and anchor.address[:len(path)] == path and len(anchor.address) > len(path):
                yield from _neighbor_edges(node, path, right=right, anchor=anchor)
            elif operands := _inline_chain(tree, path):
                path_to_operand = operands[0 if right else -1][0]
                yield _at_edge(get_at(tree, path_to_operand), path_to_operand, right)
            elif isinstance(node, EditNode) and node.kind in (Kind.ASSIGNMENT, Kind.DEFINITION, Kind.UNIT_DEFINITION):
                index = 0 if right else len(node.children) - 1
                yield _at_edge(node.children[index], (*path, index), right)
            yield edge

    while path:
        path, child_index = path[:-1], path[-1]
        parent = get_at(tree, path)
        neighbors = range(child_index + 1, len(parent.children)) if right else range(child_index - 1, -1, -1)
        if (parent.kind == Kind.DEFINITION and not right and child_index == len(parent.children) - 1
                and cursor.position != Position.PARAMETERS_AFTER):
            yield parameters_edge(parent, path, right=True)
        for index in neighbors:
            if parent.kind == Kind.DEFINITION and right and index == len(parent.children) - 1:
                yield parameters_edge(parent, path, right=True)
            if index == 0 and not right and (operands := _inline_chain(tree, path)) and len(operands) > 2:
                # The left-associated prefix shares the parent's row. Its last operand is the neighbor.
                for operand, _ in reversed(operands[:-1]):
                    yield from _neighbor_edges(get_at(tree, operand), operand, right=right, anchor=anchor)
            else:
                yield from _neighbor_edges(parent.children[index], (*path, index), right=right, anchor=anchor)
        if right and parent.kind == Kind.LIMIT and parent.token is not None:
            yield Cursor(path, Position.DIRECTION)
        yield _at_edge(parent, path, right)


def structural_step(
    state: EditorState, *, right: bool, extend: bool,
    visual_key: Callable[[Cursor], tuple[float, ...]],
    visible_regions: Callable[[SelectedRange], tuple],
) -> EditorState:
    selected = state.selected
    if selected is not None and not extend:
        return state.move(selected.edge(state.tree, right=right))

    anchor = state.selection.anchor if state.selection is not None else state.cursor
    anchor_order = _order(anchor)
    shrinking = extend and state.selection is not None and state.selection.forward != right
    current_regions = visible_regions(selected) if selected is not None else ()
    current_caret = visual_key(state.cursor)
    for stop in _structural_stops(state.tree, state.cursor, right=right, anchor=anchor if shrinking else None):
        if shrinking and (_order(stop) >= anchor_order if right else _order(stop) <= anchor_order):
            return state.move(anchor, extend=True, structural=True)
        candidate = state.move(stop, extend=extend, structural=extend)
        selection = candidate.selected
        regions = visible_regions(selection) if selection is not None else ()
        if extend and regions and regions != current_regions:
            return candidate
        if not extend and not _same_caret(current_caret, visual_key(stop)):
            return candidate
    return state


def _same_caret(first: tuple[float, ...], second: tuple[float, ...]) -> bool:
    # Text bearings can place a token edge half a layout pixel inside its box.
    return all(abs(a - b) <= 0.75 for a, b in zip(first, second, strict=True))


def expand_selection(state: EditorState, visible_regions: Callable[[SelectedRange], tuple]) -> EditorState:
    """Skip identical selection aliases, retaining every distinct construct/content."""
    candidate = state.expand_selection()
    while candidate != state and state.selected is not None and candidate.selected is not None:
        if (visible_regions(state.selected) != visible_regions(candidate.selected)
                or state.selected.extract(state.tree) != candidate.selected.extract(state.tree)):
            break
        following = candidate.expand_selection()
        if following == candidate:
            break
        candidate = following
    return candidate

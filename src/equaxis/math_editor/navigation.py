"""Conservative navigation coalescing. All structural positions remain addressable."""

from collections.abc import Callable

from .cursor import Cursor, Position, positions
from .editing import EditorState
from .model import Editable, EditNode, Kind, Placeholder, get_at
from .selection import SelectedRange


def editing_context(tree: Editable, cursor: Cursor) -> Cursor:
    """Only aliases whose input semantics already agree may share a normal stop."""
    node = get_at(tree, cursor.address)
    if cursor.position in (Position.BEFORE, Position.AFTER):
        if isinstance(node, Placeholder):
            return Cursor(cursor.address, Position.SLOT)
        if node.kind in (Kind.NAME, Kind.NUMBER):
            return Cursor(cursor.address, Position.TEXT, len(node.token) if cursor.position == Position.AFTER else 0)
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
        if (groups and groups[-1][0][0] == context
                and all(abs(a-b) <= 0.75 for a,b in zip(groups[-1][0][1], geometry, strict=True))):
            groups[-1][1].append(stop)
        else:
            groups.append(((context, geometry), [stop]))
    index = next(i for i, (_, members) in enumerate(groups) if cursor in members)
    target = min(max(index + (1 if right else -1), 0), len(groups) - 1)
    members = groups[target][1]
    # Prefer the editable alias, independent of traversal direction.
    return next((p for p in members if p == editing_context(tree, p)), members[-1])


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

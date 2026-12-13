"""Map logical cursor positions to the already measured formula layout."""

from PySide6.QtCore import QLineF, QPointF, QRectF

from .cursor import Cursor, Position, _at_edge, positions
from .layout import LayoutBox
from .model import Address, Editable, EditNode, _RESULT_KINDS
from .navigation import editing_context
from .selection import DefinitionParametersRange, IndexRange, LinearRange, MatrixRange, SelectedRange, TextRange


class CursorGeometry:
    def __init__(self, tree: Editable, layout: LayoutBox):
        regions: dict[Address, tuple[LayoutBox, QRectF]] = {}
        self._directions: dict[Address, tuple[LayoutBox, QRectF]] = {}
        self._parameters: dict[Address, QRectF] = {}
        pending = [(layout, 0.0, 0.0)]
        while pending:
            box, x, y = pending.pop()
            if box.address is not None:
                bounds = box.rect.translated(x, y)
                if box.kind == "definition_parameters":
                    self._parameters[box.address] = bounds
                else:
                    owners = self._directions if box.kind == "limit_direction" else regions
                    owners[box.address] = box, bounds
            pending.extend((child.box, x + child.x, y + child.y) for child in reversed(box.children))

        self._regions = regions
        self._tree = tree
        self._lines = {}
        self._by_address: dict[Address, list[Cursor]] = {}
        for cursor in positions(tree):
            if cursor.position == Position.PARAMETERS_AFTER:
                rect = self._parameters[cursor.address[:-1]]
                self._lines[cursor] = _caret(rect.right(), rect)
                continue
            owners = self._directions if cursor.position == Position.DIRECTION else regions
            box, rect = owners[cursor.address]
            self._lines[cursor] = _line(cursor, box, rect)
            self._by_address.setdefault(cursor.address, []).append(cursor)

    def line(self, cursor: Cursor) -> QLineF:
        return QLineF(self._lines[cursor])

    def visual_key(self, cursor: Cursor) -> tuple[float, ...]:
        line = self._lines[cursor]
        return tuple(round(v, 6) for v in (line.x1(), line.y1(), line.x2(), line.y2()))

    def region(self, path: Address) -> QRectF:
        return QRectF(self._regions[path][1])

    def cell_region(self, path: Address) -> QRectF:
        """Return the reserved area of a matrix cell in formula coordinates."""
        if not path or type(path[-1]) is not int or path[:-1] not in self._regions:
            raise KeyError(path)
        parent, bounds = self._regions[path[:-1]]
        if not 0 <= path[-1] < len(parent.cells):
            raise KeyError(path)
        return parent.cells[path[-1]].rect.translated(bounds.topLeft())

    def stacked_vector(self, path: Address) -> bool:
        return self._regions[path][0].kind == "solver_vector"

    def selection_regions(self, selection: SelectedRange) -> tuple[QRectF, ...]:
        if isinstance(selection, DefinitionParametersRange):
            return (QRectF(self._parameters[selection.address]),)
        if isinstance(selection, MatrixRange):
            return tuple(self.cell_region(path) for path in selection.addresses(self._tree))
        if isinstance(selection, IndexRange):
            box, rect = self._regions[selection.address]
            return (box.children[1].rect.translated(rect.topLeft()),)
        if isinstance(selection, LinearRange):
            operands = selection.selected_operands
            if not operands:
                return ()
            if len(operands) == 1:
                return (self.region(operands[0][0]),)
            if selection.start == 0:
                # A prefix of a left-associated chain is already a subtree.
                return (self.region(operands[-1][0][:-1]),)

            bounds = QRectF()
            for index, (path, _) in enumerate(operands):
                parent, rect = self._regions[path[:-1]]
                origin = rect.topLeft()
                # Use the displayed operand, including any layout-generated parentheses.
                bounds = bounds.united(parent.children[2].rect.translated(origin))
                if index or selection.include_leading_minus:
                    bounds = bounds.united(parent.children[1].rect.translated(origin))
            return (bounds,)

        rect = self.region(selection.address)
        if isinstance(selection, TextRange):
            left = self._lines[Cursor(selection.address, Position.TEXT, selection.start)].x1()
            right = self._lines[Cursor(selection.address, Position.TEXT, selection.end)].x1()
            rect.setLeft(min(left, right))
            rect.setRight(max(left, right))
        return (rect,)

    def definition_parameters_at(self, point: QPointF) -> Address | None:
        return next((path for path, bounds in self._parameters.items() if bounds.contains(point)), None)

    def vectorization_at(self, point: QPointF) -> Address | None:
        return max((path for path, (box, bounds) in self._regions.items()
                    if box.kind == "vectorize" and bounds.contains(point)), key=len, default=None)

    def hit_test(self, point: QPointF) -> Cursor:
        if (owner := next((address for address, (_, rect) in self._directions.items() if rect.contains(point)), None)) is not None:
            return Cursor(owner, Position.DIRECTION)
        path = max(
            (address for address, (_, rect) in self._regions.items() if rect.contains(point)),
            key=len, default=None,
        )
        if isinstance(self._tree, EditNode) and self._tree.kind in _RESULT_KINDS and path in ((), (0,)):
            operand, marker = self._regions[()][0].children
            if operand.rect.right() - 0.5 <= point.x() <= marker.rect.center().x():
                edge = _at_edge(self._tree.children[0], (0,), right=True)
                return editing_context(self._tree, edge)
        if (cell := self.cell_at(point)) is not None and (path is None or len(path) < len(cell)):
            path = cell
        while path and not self.positions_in(path):
            path = path[:-1]
        if path is None:
            candidates = self._lines
        else:
            local = self._by_address.get(path, ())
            text_or_slot = [cursor for cursor in local if cursor.position in (Position.TEXT, Position.SLOT)]
            candidates = text_or_slot or self.positions_in(path)
        return min(candidates, key=lambda cursor: self._distance(cursor, point))

    def cell_at(self, point: QPointF, matrix: Address | None = None) -> Address | None:
        candidates = (
            (path, box, bounds) for path, (box, bounds) in self._regions.items()
            if box.cells and (matrix is None or matrix == path) and bounds.contains(point)
        )
        for path, box, bounds in sorted(candidates, key=lambda item: len(item[0]), reverse=True):
            local = point - bounds.topLeft()
            for cell in box.cells:
                if cell.rect.contains(local):
                    return cell.address
        return None

    def closest_in_branch(self, path: Address, origin: QPointF) -> Cursor:
        candidates = self.positions_in(path)
        editable = [cursor for cursor in candidates if cursor.position in (Position.TEXT, Position.SLOT)]
        return min(editable or candidates, key=lambda cursor: (
            abs(self._lines[cursor].x1() - origin.x()),
            abs(self._lines[cursor].center().y() - origin.y()),
        ))

    def positions_in(self, path: Address) -> tuple[Cursor, ...]:
        return tuple(cursor for cursor in self._lines if cursor.address[:len(path)] == path)

    def _distance(self, cursor: Cursor, point: QPointF) -> tuple[float, bool]:
        line = self._lines[cursor]
        dy = max(line.y1() - point.y(), point.y() - line.y2(), 0.0)
        dx = line.x1() - point.x()
        return dx * dx + dy * dy, cursor.position in (Position.BEFORE, Position.AFTER)


def _line(cursor: Cursor, box: LayoutBox, rect: QRectF) -> QLineF:
    if cursor.position == Position.TEXT and box.carets:
        x,y,height = box.carets[cursor.offset]
        inset = min(2.,height*0.12)
        return QLineF(rect.left()+x,rect.top()+y+inset,rect.left()+x,rect.top()+y+height-inset)
    if cursor.position == Position.TEXT and box.text is not None:
        x = rect.left() + box.text.caret_offsets[cursor.offset]
    elif cursor.position in (Position.SLOT, Position.TEXT):
        x = rect.center().x()
    else:
        x = rect.left() if cursor.position == Position.BEFORE else rect.right()
    return _caret(x, rect)


def _caret(x: float, rect: QRectF) -> QLineF:
    inset = min(2.0, rect.height() * 0.12)
    return QLineF(x, rect.top() + inset, x, rect.bottom() - inset)

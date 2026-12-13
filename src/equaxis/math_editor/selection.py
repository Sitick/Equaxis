"""Directed selections and their editable, Qt-free contents."""

from dataclasses import dataclass

from .cursor import Cursor, Position, _at_edge, _is_text, parameters_edge
from .model import Address, Editable, EditNode, Kind, Placeholder, cell_coordinates, cell_index, get_at, matrix


def _order(cursor: Cursor) -> tuple[tuple[int, int], ...]:
    # A parent starts before all its children and ends after all of them.
    edge = {
        Position.PARAMETERS_AFTER: (0, -2), Position.BEFORE: (0, -1),
        Position.DIRECTION: (2, -1), Position.AFTER: (2, 0),
    }.get(
        cursor.position, (0, cursor.offset or 0),
    )
    return (*((1, index) for index in cursor.address), edge)


@dataclass(frozen=True)
class TextRange:
    address: Address
    start: int
    end: int

    def edge(self, tree: Editable, *, right: bool) -> Cursor:
        return Cursor(self.address, Position.TEXT, self.end if right else self.start)

    def extract(self, tree: Editable) -> str:
        return get_at(tree, self.address).token[self.start:self.end]


@dataclass(frozen=True)
class SubtreeRange:
    address: Address

    def edge(self, tree: Editable, *, right: bool) -> Cursor:
        if not self.address:
            return Cursor((), Position.AFTER if right else Position.BEFORE)
        return _at_edge(get_at(tree, self.address), self.address, right)

    def extract(self, tree: Editable) -> Editable:
        return get_at(tree, self.address)


@dataclass(frozen=True)
class DefinitionParametersRange:
    address: Address

    def edge(self, tree: Editable, *, right: bool) -> Cursor:
        return parameters_edge(get_at(tree, self.address), self.address, right=right)

    def extract(self, tree: Editable) -> str:
        parameters = get_at(tree, self.address).children[1:-1]
        return "(" + ", ".join("□" if isinstance(parameter, Placeholder) else parameter.token
                               for parameter in parameters) + ")"


@dataclass(frozen=True)
class IndexFragment:
    first: Editable
    second: Editable


@dataclass(frozen=True)
class IndexRange:
    address: Address

    def edge(self, tree: Editable, *, right: bool) -> Cursor:
        return SubtreeRange((*self.address, 2 if right else 1)).edge(tree, right=right)

    def extract(self, tree: Editable) -> IndexFragment:
        first, second = get_at(tree, self.address).children[1:]
        return IndexFragment(first, second)


@dataclass(frozen=True)
class MatrixFragment:
    tree: EditNode


@dataclass(frozen=True)
class MatrixRange:
    address: Address
    top: int
    left: int
    bottom: int
    right: int

    @property
    def shape(self) -> tuple[int, int]:
        return self.bottom - self.top + 1, self.right - self.left + 1

    def addresses(self, tree: Editable) -> tuple[Address, ...]:
        node = get_at(tree, self.address)
        return tuple(
            (*self.address, cell_index(node, row, col))
            for row in range(self.top, self.bottom + 1) for col in range(self.left, self.right + 1)
        )

    def edge(self, tree: Editable, *, right: bool) -> Cursor:
        address = self.addresses(tree)[-1 if right else 0]
        return _at_edge(get_at(tree, address), address, right)

    def extract(self, tree: Editable) -> MatrixFragment:
        return MatrixFragment(matrix(*self.shape, tuple(get_at(tree, path) for path in self.addresses(tree))))


InlineOperand = tuple[Address, str | None]


def _inline_chain(tree: Editable, address: Address) -> tuple[InlineOperand, ...]:
    node = get_at(tree, address)
    if not isinstance(node, EditNode) or node.kind != Kind.BINARY or node.token not in ("+", "-", "*"):
        return ()
    operators = ("*",) if node.token == "*" else ("+", "-")
    operands = []
    while isinstance(node, EditNode) and node.kind == Kind.BINARY and node.token in operators:
        operands.append(((*address, 1), node.token))
        address = (*address, 0)
        node = node.children[0]
    return ((address, None), *reversed(operands))


@dataclass(frozen=True)
class LinearRange:
    address: Address
    operands: tuple[InlineOperand, ...]
    start: int
    stop: int
    left: Cursor
    right: Cursor
    include_leading_minus: bool = False

    @property
    def editable(self) -> bool:
        # A leading subtraction assigns its sign outside the selected fragment.
        return self.start < self.stop and (self.operands[self.start][1] != "-" or self.include_leading_minus)

    @property
    def selected_operands(self) -> tuple[InlineOperand, ...]:
        return self.operands[self.start:self.stop] if self.editable else ()

    def edge(self, tree: Editable, *, right: bool) -> Cursor:
        return self.right if right else self.left

    def extract(self, tree: Editable) -> Editable | None:
        operands = self.selected_operands
        if not operands:
            return None
        result = get_at(tree, operands[0][0])
        if self.include_leading_minus:
            result = EditNode(Kind.UNARY, (result,), "-")
        for path, operator in operands[1:]:
            result = EditNode(Kind.BINARY, (result, get_at(tree, path)), operator)
        return result

    def splice(self, tree: Editable, element: Editable) -> tuple[Editable, Address]:
        tail = self.operands[self.stop:]
        result = element
        path = (0,) * len(tail)
        if self.start:
            first, operator = self.operands[self.start]
            prefix = get_at(tree, (*first[:-1], 0))
            result = EditNode(Kind.BINARY, (prefix, result), "+" if self.include_leading_minus else operator)
            path = (*path, 1)
        for operand, operator in tail:
            result = EditNode(Kind.BINARY, (result, get_at(tree, operand)), operator)
        return result, (*self.address, *path)


def _linear_range(
    tree: Editable, address: Address, operands: tuple[InlineOperand, ...], first: Cursor, last: Cursor,
    *, structural: bool,
) -> TextRange | SubtreeRange | LinearRange:
    low, high = _order(first), _order(last)
    hits = []
    for index, (path, _) in enumerate(operands):
        node = get_at(tree, path)
        left, right = _at_edge(node, path), _at_edge(node, path, right=True)
        if low < _order(right) and _order(left) < high:
            hits.append((index, left, right))
    if not hits:
        # The cursor can cross a virtual AST boundary at the same visual position.
        return LinearRange(address, operands, 0, 0, first, last)
    start, left, _ = hits[0]
    stop, _, right = hits[-1]
    stop += 1
    if stop - start == 1:
        return SubtreeRange(left.address)
    # Once several operands participate, text endpoints snap to whole objects.
    if start == 0 and stop == len(operands):
        return SubtreeRange(address)
    return LinearRange(address, operands, start, stop, left, right,
                       include_leading_minus=structural and operands[start][1] == "-")


SelectedRange = TextRange | SubtreeRange | LinearRange | IndexRange | MatrixRange | DefinitionParametersRange


@dataclass(frozen=True)
class Selection:
    anchor: Cursor
    active: Cursor
    matrix_address: Address | None = None
    structural: bool = False

    @property
    def forward(self) -> bool:
        return _order(self.anchor) < _order(self.active)

    def normalized(self, tree: Editable) -> SelectedRange | None:
        if self.matrix_address is not None:
            address = self.matrix_address
            depth = len(address)
            node = get_at(tree, address)
            row1, col1 = cell_coordinates(node, self.anchor.address[depth])
            row2, col2 = cell_coordinates(node, self.active.address[depth])
            return MatrixRange(address, min(row1, row2), min(col1, col2), max(row1, row2), max(col1, col2))
        first, last = (self.anchor, self.active) if self.forward else (self.active, self.anchor)
        if first == last:
            return None
        if first.address and last.address and first.address != last.address and first.address[:-1] == last.address[:-1]:
            address = first.address[:-1]
            node = get_at(tree, address)
            if (
                node.kind == Kind.DEFINITION
                and (first.address[-1] > 0 or first == parameters_edge(node, address, right=False))
                and (last.address[-1] < len(node.children) - 1 or last == parameters_edge(node, address, right=True))
            ):
                return DefinitionParametersRange(address)
        if first.address == last.address and first.position == Position.PARAMETERS_AFTER:
            first = _at_edge(get_at(tree, first.address), first.address)
        if first == last:
            return None
        if self.structural:
            first = _round_token_edge(tree, first, right=False)
            last = _round_token_edge(tree, last, right=True)
        if first.address == last.address:
            node = get_at(tree, first.address)
            if _is_text(node):
                start = 0 if first.position == Position.BEFORE else first.offset
                end = len(node.token) if last.position == Position.AFTER else last.offset
                if start == end and (first.position, last.position) != (Position.BEFORE, Position.AFTER):
                    return None
                if (start, end) != (0, len(node.token)):
                    return TextRange(first.address, start, end)
            return SubtreeRange(first.address)

        common = []
        for left, right in zip(first.address, last.address):
            if left != right:
                break
            common.append(left)
        address = tuple(common)
        depth = len(address)
        if (
            len(first.address) > depth and len(last.address) > depth
            and (first.address[depth], last.address[depth]) == (1, 2)
            and get_at(tree, address).kind == Kind.INDEX
        ):
            return IndexRange(address)
        operands = _inline_chain(tree, address)
        return (_linear_range(tree, address, operands, first, last, structural=self.structural)
                if operands else SubtreeRange(address))


def _round_token_edge(tree: Editable, cursor: Cursor, *, right: bool) -> Cursor:
    if cursor.position == Position.TEXT:
        node = get_at(tree, cursor.address)
        if 0 < cursor.offset < len(node.token):
            return _at_edge(node, cursor.address, right)
    return cursor

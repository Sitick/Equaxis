"""Measure a formula in logical Qt coordinates, without painting it."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import zip_longest
from typing import Literal

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QFont, QFontMetricsF, QPaintDevice, QPainterPath, QTextLayout

from equaxis.engine import Diagnostic, EngineError, IsolatedResult
from equaxis.engine.ast import DERIVATIVE_ARITY, AttachUnit, Binary, Comparison, DerivativeNotation, Factorial, IndexExpression, MatrixLiteral, Statement, Unary, RangeExpression
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.matrix_display import VectorOrientation, vertical_vector
from equaxis.engine.presentation import (
    NumberPart, NumericPresentation, PresentationKind, UnitPresentation, VectorPreview, formatted_number_parts,
)
from equaxis.units.parser import parse_unit_syntax
from equaxis.engine.serializer import inline_needs_group
from equaxis.units.constants import BUILTIN_CONSTANTS
from equaxis.units.registry import SI_REGISTRY

from .model import CALCULUS_KINDS, EMPTY, Address, Editable, EditNode, Kind, Placeholder, _from_ast_with_origins, _limit_issue, _unit_part, _walk, from_ast, name, solver_vector


@dataclass(frozen=True)
class TextRun:
    text: str
    font: QFont
    x: float
    caret_offsets: tuple[float, ...] = ()


@dataclass(frozen=True)
class Stroke:
    path: QPainterPath
    width: float


@dataclass(frozen=True, slots=True)
class Placement:
    box: LayoutBox
    x: float
    y: float

    @property
    def rect(self) -> QRectF:
        return QRectF(self.x, self.y, self.box.width, self.box.height)


@dataclass(frozen=True)
class CellLayout:
    row: int
    col: int
    placement: Placement
    x: float
    y: float
    width: float
    height: float

    @property
    def rect(self) -> QRectF:
        """The reserved cell rectangle in matrix coordinates."""
        return QRectF(self.x, self.y, self.width, self.height)

    @property
    def address(self) -> Address | None:
        return self.placement.box.address

    @property
    def baseline(self) -> float:
        return self.placement.y + self.placement.box.baseline


@dataclass(frozen=True, slots=True)
class LayoutBox:
    kind: str
    width: float
    height: float
    baseline: float
    math_axis: float
    node: Statement | None = None
    children: tuple[Placement, ...] = ()
    strokes: tuple[Stroke, ...] = ()
    text: TextRun | None = None
    address: Address | None = None
    cells: tuple[CellLayout, ...] = ()
    carets: tuple[tuple[float, float, float], ...] = ()
    unit_aliases: Literal["canonical", "source"] | None = None

    @property
    def rect(self) -> QRectF:
        return QRectF(0, 0, self.width, self.height)


@dataclass(frozen=True)
class _Style:
    unit_gap = 0.16
    unit_product_gap = 0.10
    fraction_scale = 0.88
    exponent_scale = 0.72
    binary_gap = 0.16
    sign_gap = 0.035

    font: QFont
    metrics: QFontMetricsF
    em: float = field(init=False)
    axis_offset: float = field(init=False)
    stroke: float = field(init=False)
    glyphs: dict[str, LayoutBox] = field(default_factory=dict, init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        em = self.metrics.height()
        object.__setattr__(self, "em", em)
        object.__setattr__(self, "axis_offset", self.metrics.xHeight() / 2)
        object.__setattr__(self, "stroke", max(0.75, em * 0.047))

    @cached_property
    def minus(self) -> LayoutBox:
        return _text(_OPERATOR_TEXT["-"], self)


_OPERATOR_TEXT = {"-": "−", "*": "·", "!=": "≠", "<=": "≤", ">=": "≥"}
_OPERATOR_KINDS = {
    Kind.BINARY: Binary, Kind.COMPARISON: Comparison, Kind.UNARY: Unary, Kind.FACTORIAL: Factorial,
    Kind.INDEX: IndexExpression,
    Kind.ATTACH_UNIT: AttachUnit,
    Kind.RANGE: RangeExpression,
}


def layout_expression(node: Statement, font: QFont, device: QPaintDevice | None = None) -> LayoutBox:
    """Lay out a validated AST, keeping the original nodes in its visual tree."""
    editable, origins = _from_ast_with_origins(node)
    layout = _Layout(device, origins)
    return layout.build(editable, layout.style(font), ())


def layout_editable(node: Editable, font: QFont, device: QPaintDevice | None = None, *,
                    edit_units: Address | None = None) -> LayoutBox:
    """Use the same layout for a formula with missing operands or draft text."""
    layout = _Layout(device, {}, edit_units=edit_units)
    return layout.editable(node, layout.style(font))


def source_layout_builder(font: QFont):
    """Reuse font metrics and shaped tokens while laying out one worksheet."""
    layout = _Layout(None, {})
    style = layout.style(font)

    def build(node: Editable) -> LayoutBox:
        # Unique identifiers and numbers should not grow the shaping cache
        # for the entire sheet. Retained LayoutBox values are immutable.
        if len(layout._text_boxes) >= 512:
            layout._text_boxes.clear()
        return layout.editable(node, style)

    return build


def layout_text_fragment(text: str, font: QFont) -> LayoutBox:
    return _text(text, _Layout(None, {}).style(font))


def layout_calculus_operator(
    notation: DerivativeNotation | Literal["integrate"], extended: bool,
    font: QFont, device: QPaintDevice,
) -> LayoutBox:
    """Use the formula renderer's operator layout for a display label without an operand."""
    layout = _Layout(device, {})
    style = layout.style(font)
    if notation == "integrate":
        bounds = ()
        if extended:
            script = layout.smaller(style, style.exponent_scale)
            bounds = (_text("a", script), _text("b", script))
        return _integral(None, bounds, style)
    arguments = (EMPTY, name("x"))
    if notation == "diffat":
        arguments += (name("a"),)
    if extended:
        arguments += (name("n"),)
    return layout._derivative(EditNode(Kind.DERIVATIVE, arguments, notation), style, None, operator_only=True)


def layout_result(
    result: IsolatedResult, font: QFont, device: QPaintDevice | None = None, *,
    orientation: VectorOrientation = VectorOrientation.BY_SHAPE,
) -> LayoutBox:
    """Build a display-only box, with no addresses used by the editor."""
    layout = _Layout(device, {})
    style = layout.style(font)
    box = _layout_result_value(result, layout, style, orientation)
    if result.approximate:
        box = _row((_text("≈", style), box), style, gap=style.unit_product_gap)
    return box


def _layout_result_value(result: IsolatedResult, layout, style, orientation: VectorOrientation) -> LayoutBox:
    preview = result.vector_preview
    if result.symbolic is not None:
        expression = result.symbolic.expression
        if result.symbolic.infinity:
            box = _text("+∞" if result.symbolic.infinity > 0 else "−∞", layout.upright(style))
            if isinstance(expression, AttachUnit):
                unit = UnitPresentation.from_syntax(parse_unit_syntax(expression.unit.source))
                box = _with_unit(box, layout.result_unit(unit, style), style)
            return box
        if result.vector_shape is not None:
            sample = expression
            unit = None
            if isinstance(sample, AttachUnit):
                unit = UnitPresentation.from_syntax(parse_unit_syntax(sample.unit.source))
                sample = sample.operand
            assert isinstance(sample, MatrixLiteral)
            cells = tuple(layout.build(from_ast(cell), style, None) for cell in sample.elements)
            return _result_matrix(sample.rows, sample.cols, cells, unit, layout, style, orientation, preview)
        series_unit = expression.unit if isinstance(expression, AttachUnit) and result.symbolic.remainder is not None else None
        if series_unit is not None:
            expression = expression.operand
        polynomial = layout.build(from_ast(expression), style, None)
        if (remainder := result.symbolic.remainder) is None:
            return polynomial
        argument = layout.build(from_ast(remainder.expression), style, None)
        order = _call(_text("O", layout.upright(style)), (argument,), style)
        body = order if result.text == "0" else _row((polynomial, _text("+", style), order), style, gap=0.16)
        if series_unit is not None:
            unit = UnitPresentation.from_syntax(parse_unit_syntax(series_unit.source))
            body = _with_unit(_delimit(body, style), layout.result_unit(unit, style), style)
        return body
    if result.quantity is not None:
        return layout.quantity(result.quantity.number, result.quantity.unit, style)
    quantity_matrix = preview.quantity_sample if preview is not None else result.quantity_matrix
    if (matrix := quantity_matrix) is not None:
        cells = tuple(layout.quantity(item.number, item.unit, style) for item in matrix.cells)
        return _result_matrix(matrix.rows, matrix.cols, cells, matrix.common_unit, layout, style, orientation, preview)
    matrix = preview.matrix_sample if preview is not None else result.matrix
    if matrix is not None:
        cells = tuple(layout.formatted_number(item.text, item.kind, style) for item in matrix.cells)
        return _result_matrix(matrix.rows, matrix.cols, cells, None, layout, style, orientation, preview)
    assert result.text is not None
    return layout.formatted_number(result.text, result.kind, style)


def _result_matrix(
    rows: int, cols: int, cells: tuple[LayoutBox, ...], unit: UnitPresentation | None,
    layout: _Layout, style: _Style, orientation: VectorOrientation, preview: VectorPreview | None,
) -> LayoutBox:
    if preview is not None:
        edge = len(cells) // 2
        vertical = vertical_vector(preview.cols, orientation)
        ellipsis = _text("⋮" if vertical else "…", layout.upright(style))
        cells = (*cells[:edge], ellipsis, *cells[edge:])
        rows, cols = (len(cells), 1) if vertical else (1, len(cells))
    elif min(rows, cols) == 1 < max(rows, cols):
        rows, cols = (len(cells), 1) if vertical_vector(cols, orientation) else (1, len(cells))
    box = _matrix(rows, cols, cells, style)
    if preview is not None:
        # The ellipsis is painted but has no element index in the result.
        box = replace(box, cells=box.cells[:edge] + box.cells[edge + 1:])
    if unit is not None:
        box = _with_unit(box, layout.result_unit(unit, style), style)
    if preview is not None:
        size = _text(f"({preview.rows}×{preview.cols})", layout.upright(style))
        box = _row((box, size), style, gap=0.16)
    return box


def result_matrix_cell_at(box: LayoutBox, point: QPointF) -> int | None:
    """Hit-test the visible cells of a result, ignoring matrices nested in cells."""
    def matrices(item, origin):
        if item.cells:
            yield item.cells, origin
        else:
            for child in item.children:
                yield from matrices(child.box, origin + QPointF(child.x, child.y))

    offset = 0
    for cells, origin in matrices(box, QPointF()):
        local = point - origin
        for index, cell in enumerate(cells, start=offset):
            if cell.rect.contains(local):
                return index
        offset += len(cells)
    return None


class _Layout:
    def __init__(self, device: QPaintDevice | None, origins: dict[Address, Statement], *,
                 edit_units: Address | None = None):
        self.device = device
        self.origins = origins
        self.edit_units = edit_units
        self.unit_aliases: Literal["canonical", "source"] | None = None
        self.unit_depth: Address | None = None
        self.in_unit_exponent = False
        self._upright: dict[int, tuple[_Style, _Style]] = {}
        self._scripts: dict[tuple[int, float], tuple[_Style, _Style]] = {}
        self._text_boxes: dict[tuple[int, str], LayoutBox] = {}

    def editable(self, node: Editable, style: _Style) -> LayoutBox:
        if (issue := _limit_issue(node, DEFAULT_LIMITS)) is not None:
            raise EngineError(Diagnostic(issue.code, issue.message))
        self.unit_aliases = None
        box = self.build(node, style, ())
        return replace(box, unit_aliases=self.unit_aliases) if self.unit_aliases else box

    def style(self, font: QFont) -> _Style:
        font = QFont(font)
        metrics = QFontMetricsF(font, self.device) if self.device is not None else QFontMetricsF(font)
        return _Style(font, metrics)

    def smaller(self, style: _Style, factor: float) -> _Style:
        key = id(style), factor
        if key in self._scripts:
            return self._scripts[key][1]
        font = QFont(style.font)
        if (size := font.pixelSize()) > 0:
            font.setPixelSize(max(min(size, 8), round(size * factor)))
        elif (size := font.pointSizeF()) > 0:
            font.setPointSizeF(max(min(size, 6.0), size * factor))
        script = self.style(font)
        self._scripts[key] = style, script
        return script

    def upright(self, style: _Style) -> _Style:
        if not style.font.italic() and style.font.style() == QFont.Style.StyleNormal:
            return style
        key = id(style)
        if key not in self._upright:
            font = QFont(style.font)
            font.setStyle(QFont.Style.StyleNormal)
            self._upright[key] = style, self.style(font)
        return self._upright[key][1]

    def result_unit(self, unit: UnitPresentation, style: _Style) -> LayoutBox:
        return self.build(_unit_part(unit), self.upright(style), None)

    def quantity(self, number: NumericPresentation, unit: UnitPresentation | None, style: _Style) -> LayoutBox:
        value = self.number(number, style)
        if unit is None:
            return value
        if number.imaginary is not None:
            value = _delimit(value, style)
        return _with_unit(value, self.result_unit(unit, style), style)

    def formatted_number(self, text: str, kind: PresentationKind | None, style: _Style) -> LayoutBox:
        if (number := formatted_number_parts(text, kind)) is not None:
            return self.number(number, style)
        return _numeral(text, style)

    def number(self, number: NumericPresentation, style: _Style) -> LayoutBox:
        if number.undefined:
            return _text("undefined", self.upright(style))

        def part(value: NumberPart) -> LayoutBox:
            if value.denominator is not None:
                script = self.smaller(style, style.fraction_scale)
                numerator = value.coefficient.removeprefix("-")
                box = _fraction(_text(numerator, script), _text(value.denominator, script), style)
                return _prefix("-", box, style) if numerator != value.coefficient else box
            box = _numeral(value.coefficient, style)
            if value.exponent is not None:
                script = self.smaller(style, style.exponent_scale)
                exponent = _numeral(value.exponent.removeprefix("+"), script)
                power = _power(_text("10", style), exponent, style)
                box = _row((box, _text("×", style), power), style, gap=style.unit_product_gap)
            return box

        real = part(number.real) if number.real is not None else None
        if number.imaginary is None:
            assert real is not None
            return real
        imaginary = number.imaginary
        negative = imaginary.coefficient.startswith("-")
        if negative:
            imaginary = replace(imaginary, coefficient=imaginary.coefficient[1:])
        items = []
        if not number.implicit_coefficient:
            items.append(part(imaginary))
            if not number.compact:
                items.append(_operator("*", style))
        items.append(_text("i", style))
        imaginary_box = _row(tuple(items), style, gap=style.unit_product_gap)
        if real is not None:
            return _row((real, _operator("-" if negative else "+", style), imaginary_box),
                        style, gap=style.binary_gap)
        return _prefix("-", imaginary_box, style) if negative else imaginary_box

    def build(self, node: Editable, style: _Style, address: Address | None) -> LayoutBox:
        if isinstance(node, Placeholder):
            label = None
            if address is not None and self.unit_depth is not None:
                label = "ст." if self.in_unit_exponent else "ед."
            box = _placeholder(style, label=label)
        else:
            box = self._build_node(node, style, address)
        return replace(box, node=self.origins.get(address), address=address)

    def _build_node(self, node: EditNode, style: _Style, address: Address | None) -> LayoutBox:
        token = node.token

        def child(index: int, child_style: _Style = style) -> LayoutBox:
            return self.build(node.children[index], child_style, (*address, index) if address is not None else None)

        match node.kind:
            case Kind.NUMBER | Kind.NAME:
                if not token:
                    return _placeholder(style)
                if node.kind == Kind.NUMBER and address is None:
                    return self.formatted_number(token, PresentationKind.REAL, style)
                if node.kind == Kind.NAME and '_' in token:
                    return self._indexed_name(token, style, node.draft)
                return self._editable_text(token, style)
            case Kind.BOOLEAN:
                return _text("true" if token else "false", style)
            case Kind.ATTACH_UNIT:
                return _with_unit(_inline(node, 0, child(0), style), child(1, self.upright(style)), style)
            case Kind.CONVERT_UNIT:
                return _call(_text("to", style), (child(0), child(1, self.upright(style))), style)
            case Kind.CONSTANT:
                return _call(_text("const", style), (child(0),), style)
            case Kind.BUILTIN_CONSTANT:
                return self._constant(token, style)
            case Kind.UNIT_DEFINITION:
                return _row((_text("unit", self.upright(style)), child(0), _text(":=", style), child(1)),
                            style, gap=0.16, kind="unit_definition")
            case Kind.UNIT:
                self.unit_depth = address
                try:
                    body = child(0, self.upright(style))
                finally:
                    self.unit_depth = None
                return LayoutBox("unit", body.width, body.height, body.baseline, body.math_axis,
                                 children=(Placement(body, 0, 0),))
            case Kind.UNIT_SYMBOL:
                display = SI_REGISTRY.symbol_for(token)
                if address is None:
                    return _text(display, style)
                if len(display) == len(token):
                    return self._editable_text(display, style)
                # A source offset for every character needs the original spelling (e.g. kohm).
                if self.unit_depth == self.edit_units:
                    self.unit_aliases = "source"
                    return self._editable_text(token, style)
                # The read-only box still supports hit testing when the formula enters editing.
                if self.unit_aliases is None:
                    self.unit_aliases = "canonical"
                box = self._editable_text(display, style)
                start, stop = box.text.caret_offsets[0], box.text.caret_offsets[-1]
                offsets = tuple(start + (stop - start) * index / len(token) for index in range(len(token) + 1))
                return replace(box, text=replace(box.text, caret_offsets=offsets))
            case Kind.UNIT_INTEGER:
                display = token.replace("-", "−")
                return self._editable_text(display, style) if address is not None else _text(display, style)
            case Kind.UNIT_INVALID:
                display = "".join(" " if char.isspace() else char for char in token)
                return self._editable_text(display, style) if token else _placeholder(style, label="ед.")
            case Kind.UNIT_PRODUCT:
                return _row((child(0), _operator("*", style), child(1)), style, gap=style.unit_product_gap)
            case Kind.UNIT_QUOTIENT:
                script = self.smaller(style, style.fraction_scale)
                return _fraction(child(0, script), child(1, script), style)
            case Kind.UNIT_POWER:
                base = child(0)
                self.in_unit_exponent = True
                try:
                    exponent = child(1, self.smaller(style, style.exponent_scale))
                finally:
                    self.in_unit_exponent = False
                return _power(base, exponent, style)
            case Kind.UNIT_GROUP:
                return _delimit(child(0), style)
            case Kind.GROUP:
                return _delimit(child(0), style)
            case Kind.VECTORIZE:
                label = _text("undef", self.smaller(self.upright(style), 0.63)) if node.token == "undefined" else None
                return _vector_arrow(child(0), style, label)
            case Kind.BINARY if token == "/":
                script = self.smaller(style, 0.88)
                return _fraction(child(0, script), child(1, script), style)
            case Kind.BINARY if token == "^":
                base = _inline(node, 0, child(0), style)
                exponent = child(1, self.smaller(style, 0.72))
                return _power(base, exponent, style)
            case Kind.BINARY | Kind.COMPARISON:
                return _row((_inline(node, 0, child(0), style), _operator(token, style),
                             _inline(node, 1, child(1), style)), style, gap=style.binary_gap)
            case Kind.UNARY:
                operand = node.children[0]
                if address is None and token == "-" and isinstance(operand, EditNode) and operand.kind == Kind.NUMBER:
                    return self.formatted_number("-" + operand.token, PresentationKind.REAL, style)
                return _prefix(token, _inline(node, 0, child(0), style), style)
            case Kind.FACTORIAL:
                return _row((_inline(node, 0, child(0), style), _text("!", style)), style)
            case Kind.SQRT:
                return _radical(child(0), None, style)
            case Kind.ROOT:
                return _radical(child(0), child(1, self.smaller(style, 0.62)), style)
            case Kind.MATRIX:
                assert node.matrix_shape is not None
                return _matrix(*node.matrix_shape, tuple(child(i) for i in range(len(node.children))), style)
            case Kind.INDEX:
                base = _inline(node, 0, child(0), style)
                script = self.smaller(style, 0.72)
                indices = tuple(child(i, script) for i in range(1, len(node.children)))
                suffix = indices[0] if len(indices) == 1 else _row(
                    (indices[0], _text(",", script), indices[1]), script, gap=0.05, kind="indices",
                )
                suffix = _row((_text('[',script),suffix,_text(']',script)),script,gap=0,kind='computed_indices')
                return _index(base, suffix, style)
            case Kind.RANGE:
                parts = (child(0), _text('..', style), child(1))
                if len(node.children) == 3:
                    parts += (_text(',', style), child(2))
                return _row(parts, style, gap=0.08, kind='range')
            case Kind.CALL:
                function = node.children[0]
                if node.structured_solver:
                    return self._solver_call(node, style, address)
                formal_index = None
                if isinstance(function, EditNode) and function.kind == Kind.NAME and function.token in (
                    "series", "taylor", "collect", "apart", "subs",
                ):
                    formal_index = 1 if len(node.children) == (4 if function.token in ("series", "taylor") else
                                                              3 if function.token == "subs" else 2) else 2
                arguments = tuple(
                    self._formal_variable(node.children[i], style, (*address, i) if address is not None else None)
                    if i == formal_index else child(i) for i in range(1, len(node.children))
                )
                return _call(child(0), arguments, style)
            case Kind.DERIVATIVE:
                return self._derivative(node, style, address)
            case Kind.INTEGRAL:
                variable = self._formal_variable(node.children[1], style, (*address, 1) if address is not None else None)
                body = _row((child(0), _row((_text("d", self.upright(style)), variable), style, gap=0.025)),
                            style, gap=0.17)
                bounds = ()
                if len(node.children) == 4:
                    script = self.smaller(style, style.exponent_scale)
                    bounds = tuple(self._calculus_bound(node.children[i], script, (*address, i) if address is not None else None)
                                   for i in (2, 3))
                return _integral(body, bounds, style)
            case Kind.LIMIT | Kind.DISCRETE_RANGE:
                return self._limit_or_range(node, style, address)
            case Kind.ASSIGNMENT:
                return _row((child(0), _text(":=", style), child(1)), style, gap=0.16, kind="assignment")
            case Kind.DEFINITION:
                last = len(node.children) - 1
                arguments = _arguments(tuple(child(i) for i in range(1, last)), style)
                arguments = replace(arguments, kind="definition_parameters", address=address)
                heading = _row((child(0), arguments), style, gap=0.035, kind="call")
                return _row((heading, _text(":=", style), child(last)), style, gap=0.16, kind="definition")
            case Kind.RESULT:
                return _row((child(0), _text("=", style)), style, gap=0.16, kind="result")
            case Kind.SYMBOLIC_RESULT:
                arrow = (_text("→", style) if len(node.children) == 1
                         else _transformation_arrow(child(1, self.smaller(style, 0.78)), style))
                return _row((child(0), arrow), style, gap=0.16, kind="result")
        raise AssertionError(f"Unsupported layout kind: {node.kind}")

    def _solver_call(self, node: EditNode, style: _Style, address: Address | None) -> LayoutBox:
        solver = node.children[0]
        arguments = node.children[1:]
        upright = self.upright(style)
        heading = self.build(solver, upright, (*address, 0) if address is not None else None)
        if not arguments:
            return _solver_block(heading, _text("()", style), (), (), style)
        vectors = tuple(solver_vector(argument) for argument in arguments)
        paths = tuple((*address, index) if address is not None else None for index in range(1, len(node.children)))
        argument_boxes = []
        for argument, path, vector in zip(arguments, paths, vectors, strict=True):
            if vector is None:
                argument_boxes.append((self.build(argument, style, path),))
                continue
            matrix, depth = vector
            prefix = (*path, *((0,) * depth)) if path is not None else None
            argument_boxes.append(tuple(self.build(cell, style, (*prefix, index) if prefix is not None else None)
                                        for index, cell in enumerate(matrix.children)))

        interval = solver.token == "nsolve" and len(arguments) >= 4 and vectors[0] is None
        if solver.token == "solve":
            symbolic = len(arguments) >= 3 and isinstance(arguments[2], EditNode) and arguments[2].token == "symbolic"
            labels = ("x", "режим", "обл.") if symbolic else ("x", "обл.")
        else:
            labels = ("x", "a", "b") if interval else ("x", "x₀")
        aligned = ()
        if solver.token == "nsolve" and not interval and len(vectors) >= 3 and vectors[1] and vectors[2]:
            pairs = zip_longest(argument_boxes[1], argument_boxes[2])
            aligned = tuple((max(box.baseline for box in pair if box is not None),
                             max(box.height - box.baseline for box in pair if box is not None)) for pair in pairs)

        blocks = []
        for index, (vector, boxes, path) in enumerate(zip(vectors, argument_boxes, paths, strict=True)):
            if vector is None:
                blocks.append(boxes[0])
            else:
                matrix, depth = vector
                block = _matrix(*matrix.matrix_shape, boxes, style, stacked=True, brackets=index != 0,
                                row_sizes=aligned if index in (1, 2) else ())
                matrix_path = (*path, *((0,) * depth)) if path is not None else None
                block = replace(block, address=matrix_path, node=self.origins.get(matrix_path))
                # Group nodes still have caret geometry around the same visible argument.
                for level in reversed(range(depth)):
                    group_path = (*path, *((0,) * level)) if path is not None else None
                    block = LayoutBox("solver_group", block.width, block.height, block.baseline, block.math_axis,
                                      address=group_path, node=self.origins.get(group_path),
                                      children=(Placement(block, 0, 0),))
                blocks.append(block)
        script = self.smaller(upright, 0.72)
        captions = tuple(_text(label, script) for label in labels[:len(blocks) - 1])
        return _solver_block(heading, blocks[0], tuple(blocks[1:]), captions, style)

    def _formal_variable(self, node, style, address, order=None):
        annotation = None
        owner = address
        if isinstance(node, EditNode) and node.kind == Kind.ATTACH_UNIT:
            annotation = node.children[1]
            annotation_address = (*address, 1) if address is not None else None
            node = node.children[0]
            address = (*address, 0) if address is not None else None
        variable = self.build(node, style, address)
        if order is not None:
            variable = _power(variable, order, style)
        if annotation is None:
            return variable
        script = self.smaller(self.upright(style), style.exponent_scale)
        unit = self.build(annotation, script, annotation_address)
        return replace(_row((variable, _text("[", script), unit, _text("]", script)), style, gap=0.025,
                            kind="formal_variable"), address=owner)

    def _derivative(
        self, node: EditNode, style: _Style, address: Address | None, *, operator_only: bool = False,
    ) -> LayoutBox:
        def part(index: int, part_style: _Style) -> LayoutBox:
            return self.build(node.children[index], part_style, None if address is None else (*address, index))

        def reference(index: int, part_style: _Style) -> LayoutBox:
            argument = node.children[index]
            # Keep the full nested tree in its editable position only. Repeating it recursively
            # doubles the height and the amount of layout work at each nested derivative.
            if any(isinstance(branch, EditNode) and branch.kind in CALCULUS_KINDS
                   for branch, _ in _walk(argument)):
                return _text("…", part_style)
            return self.build(argument, part_style, None)

        script = self.smaller(style, style.fraction_scale)
        superscript = self.smaller(script, style.exponent_scale)
        differential = _text("∂" if node.token == "partial" else "d", self.upright(script))
        numerator = differential
        order = None
        order_index = DERIVATIVE_ARITY[node.token]
        if len(node.children) > order_index:
            # The repeated exponent is a visual copy. The denominator owns the editable address.
            numerator_order = reference(order_index, superscript)
            numerator = _power(differential, numerator_order, script)
            order = part(order_index, superscript)
        variable = self._formal_variable(node.children[1], script, (*address, 1) if address is not None else None, order)
        denominator = _row((differential, variable), script, gap=0.025)
        body = _fraction(numerator, denominator, style)
        if not operator_only:
            operand = part(0, style)
            if isinstance(node.children[0], EditNode) and node.children[0].kind != Kind.GROUP:
                operand = _delimit(operand, style)
            body = _row((body, operand), style, gap=0.055, kind="derivative")
        if node.token == "diffat":
            point_style = self.smaller(style, style.exponent_scale)
            label = _row((self._formal_variable(node.children[1], point_style, None), _text("=", point_style),
                          part(2, point_style)), point_style, gap=0.04)
            return _evaluation_bar(body, label, style)
        return body

    def _limit_or_range(self, node: EditNode, style: _Style, address: Address | None) -> LayoutBox:
        script = self.smaller(style, style.exponent_scale)
        upright = self.upright(style)

        def part(index: int, part_style: _Style, *, bound: bool = False) -> LayoutBox:
            layout = self._calculus_bound if bound else self.build
            return layout(node.children[index], part_style, None if address is None else (*address, index))

        body = part(0, style)
        if isinstance(node.children[0], EditNode) and node.children[0].kind in (Kind.BINARY, Kind.COMPARISON):
            body = _delimit(body, style)
        variable = self._formal_variable(node.children[1], script, (*address, 1) if address is not None else None)
        if node.kind == Kind.LIMIT:
            glyph = _text("lim", upright)
            point = part(2, script, bound=True)
            if node.token is not None:
                argument = node.children[2]
                if isinstance(argument, EditNode) and argument.kind in (Kind.BINARY, Kind.UNARY, Kind.COMPARISON, Kind.RANGE):
                    point = _delimit(point, script)
                sign_style = self.smaller(self.upright(script), style.exponent_scale)
                sign = replace(_text("−" if node.token == "left" else "+", sign_style),
                               kind="limit_direction", address=address)
                point = _power(point, sign, script)
            lower = _row((variable, _text("→", script), point), script, gap=0.045)
            return _stacked_operator(glyph, body, lower, None, style, "limit")
        glyph = _text("∑" if node.token == "sum_range" else "∏", upright)
        lower = _row((variable, _text("=", script), part(2, script)), script, gap=0.045)
        return _stacked_operator(glyph, body, lower, part(3, script, bound=True), style, node.token)

    def _calculus_bound(self, node: Editable, style: _Style, address: Address | None) -> LayoutBox:
        negative = isinstance(node, EditNode) and node.kind == Kind.UNARY and node.token == "-"
        operand = node.children[0] if negative else node
        if not isinstance(operand, EditNode) or operand.kind != Kind.NAME or operand.token != "infinity" or operand.draft:
            return self.build(node, style, address)
        glyph = self._editable_text("∞", self.upright(style))
        assert glyph.text is not None
        start, stop = glyph.text.caret_offsets
        offsets = tuple(start + (stop - start) * index / len(operand.token) for index in range(len(operand.token) + 1))
        name_address = (*address, 0) if negative and address is not None else address
        glyph = replace(glyph, address=name_address, node=self.origins.get(name_address),
                        text=replace(glyph.text, caret_offsets=offsets))
        if not negative:
            return glyph
        row = _row((_operator("-", style), glyph), style, kind="unary")
        return replace(row, address=address, node=self.origins.get(address))

    def _constant(self, identifier: str, style: _Style) -> LayoutBox:
        item = BUILTIN_CONSTANTS[identifier]
        font = QFont(style.font)
        font.setItalic(True)
        italic = self.style(font)
        body = _text(item.symbol, italic)
        if item.subscript:
            body = _index(body, _text(item.subscript, self.smaller(italic, style.exponent_scale)), italic)
        padding = style.em * 0.12
        width, height = body.width + 2 * padding, body.height + 2 * padding
        line = style.em * 0.038
        border = QPainterPath()
        border.addRect(QRectF(line, line, width - 2 * line, height - 2 * line))
        return LayoutBox("constant", width, height, body.baseline + padding, body.math_axis + padding,
                         children=(Placement(body, padding, padding),), strokes=(Stroke(border, line),))

    def _indexed_name(self, token: str, style: _Style, draft: bool) -> LayoutBox:
        from .model import name_index_split
        split = name_index_split(token)
        if split<0 and not (token=='_' and draft):
            return self._editable_text(token,style)
        if split<0:
            split=0
        script_style = self.smaller(style, style.exponent_scale)
        base = self._editable_text(token[:split], style) if split else _placeholder(style)
        suffix = token[split+1:]
        script = self._editable_text(suffix or '_', script_style) if suffix or not draft else _placeholder(script_style)
        x, y = base.width + style.em*0.04, base.baseline + style.em*0.20 - script.baseline
        base_offsets = base.text.caret_offsets if base.text else (base.width/2,)
        script_offsets = script.text.caret_offsets if script.text else (script.width/2,)
        carets = tuple((v,0.,base.height) for v in base_offsets)
        # The hidden separator has a distinct caret on each side; suffix stays a flat NAME token.
        carets += tuple((x+v,y,script.height) for v in (script_offsets if suffix else (script_offsets[-1],)))
        return LayoutBox('name_subscript', x+script.width, max(base.height,y+script.height),
            base.baseline,base.math_axis,children=(Placement(base,0,0),Placement(script,x,y)),carets=carets)

    def _editable_text(self, display: str, style: _Style) -> LayoutBox:
        key = id(style), display
        if key in self._text_boxes:
            return self._text_boxes[key]
        box = _measure_text(display, style)
        assert box.text is not None
        offsets = _caret_offsets(display, style.font, box.text.x, self.device)
        box = replace(box, text=replace(box.text, caret_offsets=offsets))
        self._text_boxes[key] = box
        return box


def _inline(parent: EditNode, index: int, box: LayoutBox, style: _Style) -> LayoutBox:
    child = parent.children[index]
    if isinstance(child, EditNode) and inline_needs_group(
        _OPERATOR_KINDS[parent.kind], parent.token, _OPERATOR_KINDS.get(child.kind, object),
        child.token, right=index == 1,
    ):
        return _delimit(box, style)
    return box


def walk_layout(layout: LayoutBox, *, right_first: bool = False) -> Iterator[tuple[LayoutBox, float, float]]:
    """Visit boxes with their accumulated offsets, starting at the root."""
    pending = [(layout, 0.0, 0.0)]
    while pending:
        box, x, y = pending.pop()
        yield box, x, y
        children = box.children if right_first else reversed(box.children)
        pending.extend((child.box, x + child.x, y + child.y) for child in children)


def region_at(layout: LayoutBox, address: Address) -> QRectF | None:
    for box, x, y in walk_layout(layout, right_first=True):
        if box.address == address:
            return box.rect.translated(x, y)
    return None


def _call(name: LayoutBox, arguments: tuple[LayoutBox, ...], style: _Style) -> LayoutBox:
    return _row((name, _arguments(arguments, style)), style, gap=0.035, kind="call")


def _arguments(arguments: tuple[LayoutBox, ...], style: _Style) -> LayoutBox:
    items = []
    for argument in arguments:
        if items:
            items.append(_text(",", style))
        items.append(argument)
    return _delimit(_row(tuple(items), style, gap=0.05), style) if items else _text("()", style)


def _solver_block(name: LayoutBox, equations: LayoutBox, arguments: tuple[LayoutBox, ...],
                  captions: tuple[LayoutBox, ...], style: _Style) -> LayoutBox:
    gap = style.em * 0.16
    brace_width = style.em * 0.40
    brace_x = equations.width + gap
    right = brace_x + brace_width - style.stroke
    spine = brace_x + brace_width / 2
    left = brace_x + style.stroke
    top, bottom = style.stroke, equations.height - style.stroke
    middle = (top + bottom) / 2
    bend = min(style.em * 0.30, (bottom - top) / 4)
    brace = QPainterPath()
    brace.moveTo(left, top)
    brace.cubicTo(spine, top, spine, top + bend / 2, spine, top + bend)
    brace.lineTo(spine, middle - bend)
    brace.cubicTo(spine, middle - bend / 2, spine, middle, right, middle)
    brace.cubicTo(spine, middle, spine, middle + bend / 2, spine, middle + bend)
    brace.lineTo(spine, bottom - bend)
    brace.cubicTo(spine, bottom - bend / 2, spine, bottom, left, bottom)

    column_x = brace_x + brace_width + gap
    children = [Placement(equations, 0, 0), Placement(name, column_x, 0)]
    width = column_x + name.width
    height = max(equations.height, name.height)
    caption_y = name.height + gap / 2
    argument_y = caption_y + max((caption.height for caption in captions), default=0) + gap / 2
    for argument, caption in zip_longest(arguments, captions):
        column_width = max(argument.width, caption.width if caption is not None else 0)
        if caption is not None:
            children.append(Placement(caption, column_x + (column_width - caption.width) / 2, caption_y))
        children.append(Placement(argument, column_x + (column_width - argument.width) / 2, argument_y))
        width = max(width, column_x + column_width)
        height = max(height, argument_y + argument.height)
        column_x += column_width + 2 * gap
    return LayoutBox("solver", width, height, equations.baseline, equations.math_axis, children=tuple(children),
                     strokes=(Stroke(brace, style.stroke),))


def _caret_offsets(text: str, font: QFont, x: float, device: QPaintDevice | None) -> tuple[float, ...]:
    layout = QTextLayout(text, font, device) if device is not None else QTextLayout(text, font)
    layout.beginLayout()
    line = layout.createLine()
    layout.endLayout()
    utf16_offset = 0
    offsets = [x + line.cursorToX(0)[0]]
    for character in text:
        utf16_offset += 2 if ord(character) > 0xFFFF else 1
        offsets.append(x + line.cursorToX(utf16_offset)[0])
    return tuple(offsets)


def _placeholder(style: _Style, *, label: str | None = None) -> LayoutBox:
    if label is not None:
        text = _text(label, style)
        margin = style.em * 0.10
        width = text.width + 2 * margin
        path = QPainterPath()
        path.addRoundedRect(QRectF(style.stroke, style.stroke, width - 2 * style.stroke,
                                   text.height - 2 * style.stroke), margin, margin)
        return LayoutBox("unit_placeholder", width, text.height, text.baseline, text.math_axis,
                         children=(Placement(text, margin, 0),), strokes=(Stroke(path, style.stroke * 0.7),))
    width, height = style.em * 0.60, style.em * 0.68
    stroke = style.stroke * 0.8
    baseline = height - style.em * 0.09
    path = QPainterPath()
    path.addRect(QRectF(stroke, stroke, width - 2 * stroke, height - 2 * stroke))
    return LayoutBox("placeholder", width, height, baseline, baseline - style.axis_offset,
                     strokes=(Stroke(path, stroke),))


def _text(text: str, style: _Style) -> LayoutBox:
    if text in style.glyphs:
        return style.glyphs[text]
    box = _measure_text(text, style)
    # Most entries are recurring operators and labels. Do not retain all
    # distinct strings from a long vector or a worksheet.
    if len(style.glyphs) < 128:
        style.glyphs[text] = box
    return box


def _measure_text(text: str, style: _Style) -> LayoutBox:
    metrics = style.metrics
    ink = metrics.tightBoundingRect(text)
    left = min(0.0, ink.left())
    right = max(metrics.horizontalAdvance(text), ink.right())
    pad = 0.5
    baseline = max(metrics.ascent(), -ink.top()) + pad
    height = baseline + max(metrics.descent(), ink.bottom()) + pad
    return LayoutBox("text", right - left + 2 * pad, height, baseline, baseline - style.axis_offset,
                     text=TextRun(text, style.font, pad - left))


def _operator(operator: str, style: _Style) -> LayoutBox:
    if operator == "-":
        return style.minus
    return _text(_OPERATOR_TEXT.get(operator, operator), style)


def _numeral(text: str, style: _Style) -> LayoutBox:
    if text.startswith("-"):
        text = _OPERATOR_TEXT["-"] + text[1:]
    return _text(text, style)


def _prefix(operator: str, operand: LayoutBox, style: _Style) -> LayoutBox:
    gap = style.binary_gap if operator == "not" else style.sign_gap
    return _row((_operator(operator, style), operand), style, gap=gap)


def _row(
    boxes: tuple[LayoutBox, ...], style: _Style,
    *, gap: float = 0.0, kind: str = "row",
) -> LayoutBox:
    baseline = max(style.axis_offset, *(box.baseline for box in boxes))
    height = baseline + max(box.height - box.baseline for box in boxes)
    x = 0.0
    separation = gap * style.em
    children = []
    for box in boxes:
        children.append(Placement(box, x, baseline - box.baseline))
        x += box.width + separation
    return LayoutBox(kind, x - separation, height, baseline, baseline - style.axis_offset,
                     children=tuple(children))


def _stacked_operator(glyph: LayoutBox, body: LayoutBox, lower: LayoutBox, upper: LayoutBox | None,
                      style: _Style, kind: str) -> LayoutBox:
    gap = style.em * 0.06
    labels = [(glyph, 0.0), (lower, glyph.height + gap)]
    if upper is not None:
        labels.append((upper, -upper.height - gap))
    width = max(box.width for box, _ in labels)
    body_y = glyph.math_axis - body.math_axis
    top = min(body_y, *(y for _, y in labels))
    bottom = max(body_y + body.height, *(y + box.height for box, y in labels))
    children = tuple(Placement(box, (width - box.width) / 2, y - top) for box, y in labels)
    body_x = width + style.em * 0.15
    return LayoutBox(kind, body_x + body.width, bottom - top, body_y + body.baseline - top, glyph.math_axis - top,
                     children=(*children, Placement(body, body_x, body_y - top)))


def _integral(body: LayoutBox | None, bounds: tuple[LayoutBox, ...], style: _Style) -> LayoutBox:
    em = style.em
    half_height = em * 0.62
    if body is not None:
        half_height = max(body.math_axis, body.height - body.math_axis, half_height)
    width = em * 0.53 + min(em * 0.23, half_height * 0.10)
    margin = style.stroke
    gap = em * 0.11
    if bounds:
        lower, upper = bounds
        rise = upper.height + gap
        glyph_x = max(0.0, (max(lower.width, upper.width) - width) / 2)
        column_width = width + 2 * glyph_x
        children = (
            Placement(lower, (column_width - lower.width) / 2, rise + 2 * half_height + gap),
            Placement(upper, (column_width - upper.width) / 2, 0),
        )
        height = children[0].y + lower.height
    else:
        rise = glyph_x = margin
        column_width = width + 2 * margin
        children = ()
        height = 2 * (half_height + margin)
    axis = rise + half_height

    def x(fraction: float) -> float:
        return glyph_x + fraction * width

    top, bottom = rise, rise + 2 * half_height
    hook = em * 0.23
    path = QPainterPath()
    path.moveTo(x(0.91), top + hook * 0.56)
    path.cubicTo(x(0.83), top, x(0.62), top, x(0.55), top + hook)
    path.cubicTo(x(0.44), top + 2 * hook, x(0.56), bottom - 2 * hook, x(0.45), bottom - hook)
    path.cubicTo(x(0.38), bottom, x(0.17), bottom, x(0.09), bottom - hook * 0.56)
    strokes = (Stroke(path, style.stroke * 1.15),)
    if body is None:
        return LayoutBox("integral", column_width, height, axis + style.axis_offset, axis,
                         children=children, strokes=strokes)
    body_x = column_width + gap
    children += (Placement(body, body_x, axis - body.math_axis),)
    return LayoutBox("integral", body_x + body.width, height, axis + body.baseline - body.math_axis, axis,
                     children=children, strokes=strokes)


def _transformation_arrow(label: LayoutBox, style: _Style) -> LayoutBox:
    padding = style.em * 0.16
    head = style.em * 0.20
    width = max(style.em * 0.95, label.width + 2 * padding)
    axis = label.height + padding + head
    end = width - style.stroke
    path = QPainterPath()
    path.moveTo(style.stroke, axis)
    path.lineTo(end, axis)
    path.moveTo(end - head, axis - head / 2)
    path.lineTo(end, axis)
    path.lineTo(end - head, axis + head / 2)
    baseline = axis + style.axis_offset
    return LayoutBox("transformation_arrow", width, max(baseline, axis + head), baseline, axis,
                     children=(Placement(label, (width - label.width) / 2, 0.0),),
                     strokes=(Stroke(path, style.stroke),))


def _evaluation_bar(body: LayoutBox, label: LayoutBox, style: _Style) -> LayoutBox:
    bar_x = body.width + style.em * 0.13
    label_x = bar_x + style.em * 0.09
    label_y = body.height - min(label.baseline * 0.4, style.em * 0.22)
    path = QPainterPath()
    path.moveTo(bar_x, style.stroke / 2)
    path.lineTo(bar_x, body.height - style.stroke / 2)
    return LayoutBox("derivative_at", label_x + label.width, max(body.height, label_y + label.height),
                     body.baseline, body.math_axis,
                     children=(Placement(body, 0, 0), Placement(label, label_x, label_y)),
                     strokes=(Stroke(path, style.stroke),))


def _delimit(body: LayoutBox, style: _Style) -> LayoutBox:
    gap = style.em * 0.09
    height = body.height + 2 * gap
    flank = max(style.em * 0.23, min(style.em * 0.48, height * 0.17))
    width = body.width + 2 * (flank + gap)
    inset = style.stroke
    path = QPainterPath()
    for origin, direction in ((0.0, 1), (width, -1)):
        outer = origin + direction * inset
        inner = origin + direction * (flank - inset / 2)
        path.moveTo(inner, inset)
        path.cubicTo(outer, height * 0.24, outer, height * 0.76, inner, height - inset)
    return LayoutBox("group", width, height, body.baseline + gap, body.math_axis + gap,
                     children=(Placement(body, flank + gap, gap),), strokes=(Stroke(path, style.stroke),))


def _vector_arrow(body: LayoutBox, style: _Style, label: LayoutBox | None = None) -> LayoutBox:
    stroke = style.stroke
    head = style.em * 0.13
    arrow_width = max(body.width, head * 3)
    width = max(arrow_width, label.width if label is not None else 0)
    arrow_y = stroke + head * 0.6
    right = width - stroke
    body_y = arrow_y + head * 0.6 + stroke + style.em * 0.06
    label_height = label.height if label is not None else 0
    arrow_y += label_height
    body_y += label_height
    path = QPainterPath()
    path.moveTo(stroke, arrow_y)
    path.lineTo(right, arrow_y)
    path.moveTo(right - head, stroke + label_height)
    path.lineTo(right, arrow_y)
    path.lineTo(right - head, arrow_y + head * 0.6)
    children = (Placement(body, (width - body.width) / 2, body_y),)
    if label is not None:
        children += (Placement(label, width - label.width, 0),)
    return LayoutBox(
        "vectorize", width, body_y + body.height, body_y + body.baseline, body_y + body.math_axis,
        children=children, strokes=(Stroke(path, stroke),),
    )


def _fraction(top: LayoutBox, bottom: LayoutBox, style: _Style) -> LayoutBox:
    margin = style.em * 0.16
    gap = style.em * 0.085
    width = max(top.width, bottom.width) + 2 * margin
    bar = top.height + gap + style.stroke / 2
    bottom_y = bar + style.stroke / 2 + gap
    baseline = bar + style.axis_offset
    children = (Placement(top, (width - top.width) / 2, 0),
                Placement(bottom, (width - bottom.width) / 2, bottom_y))
    path = QPainterPath()
    path.moveTo(style.stroke, bar)
    path.lineTo(width - style.stroke, bar)
    return LayoutBox("fraction", width, max(bottom_y + bottom.height, baseline), baseline, bar,
                     children=children, strokes=(Stroke(path, style.stroke),))


def _with_unit(value: LayoutBox, unit: LayoutBox, style: _Style) -> LayoutBox:
    axis = max(value.math_axis, unit.math_axis)
    value_y, unit_y = axis - value.math_axis, axis - unit.math_axis
    unit_x = value.width + style.em * style.unit_gap
    return LayoutBox(
        "quantity", unit_x + unit.width, max(value_y + value.height, unit_y + unit.height),
        value_y + value.baseline, axis,
        children=(Placement(value, 0, value_y), Placement(unit, unit_x, unit_y)),
    )


def _matrix(rows: int, cols: int, boxes: tuple[LayoutBox, ...], style: _Style, *,
            stacked: bool = False, brackets: bool = True, row_sizes: tuple[tuple[float, float], ...] = ()) -> LayoutBox:
    logical_cols = cols
    if stacked:
        rows, cols = len(boxes), 1
    widths = [0.0] * cols
    ascents = [0.0] * rows
    descents = [0.0] * rows
    for index, box in enumerate(boxes):
        r, c = divmod(index, cols)
        widths[c] = max(widths[c], box.width)
        ascents[r] = max(ascents[r], box.baseline)
        descents[r] = max(descents[r], box.height - box.baseline)
    for index, (ascent, descent) in enumerate(row_sizes[:rows]):
        ascents[index], descents[index] = ascent, descent

    column_gap, row_gap = style.em * 0.34, style.em * 0.16
    inset = style.stroke
    arm = style.em * 0.18
    side = inset + arm + style.em * 0.14 if brackets else 0.0
    padding = inset + style.em * 0.11
    width = 2 * side + sum(widths) + (cols - 1) * column_gap
    height = 2 * padding + sum(ascents) + sum(descents) + (rows - 1) * row_gap
    axis = height / 2
    cells = []
    y = padding
    for r, (ascent, descent) in enumerate(zip(ascents, descents, strict=True)):
        x = side
        for c, column_width in enumerate(widths):
            box = boxes[r * cols + c]
            placement = Placement(box, x + (column_width - box.width) / 2, y + ascent - box.baseline)
            row, col = divmod(r * cols + c, logical_cols)
            cells.append(CellLayout(row, col, placement, x, y, column_width, ascent + descent))
            x += column_width + column_gap
        y += ascent + descent + row_gap

    strokes = ()
    if brackets:
        path = QPainterPath()
        for x, direction in ((inset, 1), (width - inset, -1)):
            tip = x + direction * arm
            path.moveTo(tip, inset)
            path.lineTo(x, inset)
            path.lineTo(x, height - inset)
            path.lineTo(tip, height - inset)
        strokes = (Stroke(path, style.stroke),)
    return LayoutBox(
        "solver_vector" if stacked else "matrix", width, height, axis + style.axis_offset, axis,
        children=tuple(cell.placement for cell in cells), strokes=strokes, cells=tuple(cells),
    )


def _index(base: LayoutBox, suffix: LayoutBox, style: _Style) -> LayoutBox:
    x = base.width + style.em * 0.045
    y = max(base.math_axis + style.em * 0.08, base.baseline + style.em * 0.16 - suffix.baseline)
    return LayoutBox(
        "index", x + suffix.width, max(base.height, y + suffix.height), base.baseline, base.math_axis,
        children=(Placement(base, 0, 0), Placement(suffix, x, y)),
    )


def _power(base: LayoutBox, exponent: LayoutBox, style: _Style) -> LayoutBox:
    exponent_bottom = min(base.baseline - style.metrics.ascent() * 0.47, base.height * 0.6)
    exponent_y = exponent_bottom - exponent.height
    rise = max(0.0, -exponent_y)
    exponent_x = base.width + style.em * 0.045
    children = (Placement(base, 0, rise), Placement(exponent, exponent_x, exponent_y + rise))
    return LayoutBox("power", exponent_x + exponent.width, base.height + rise, base.baseline + rise,
                     base.math_axis + rise, children=children)


def _radical(body: LayoutBox, index: LayoutBox | None, style: _Style) -> LayoutBox:
    ink_margin = style.stroke
    radical_width = style.em * 0.57
    bar_y = ink_margin
    top = bar_y + style.stroke / 2 + style.em * 0.12
    prefix = 0.0
    degree = None
    if index is not None:
        tuck = radical_width * 0.61
        prefix = max(0.0, index.width - tuck)
        clearance = max(style.stroke, style.em * 0.065)
        knee_y = top + body.height - style.stroke / 2
        slope_fraction = (tuck + clearance - radical_width / 2) / (radical_width / 2)
        slope_y = knee_y + min(1.0, slope_fraction) * (bar_y - knee_y)
        # Keep the degree box above the hook and the part of the slope it overlaps.
        bottom = min(top + body.height * 0.58, slope_y) - clearance
        rise = max(0.0, index.height - bottom)
        degree = Placement(index, prefix + tuck - index.width, bottom + rise - index.height)
        top += rise
        bar_y += rise
    body_x = prefix + radical_width + style.em * 0.06
    width = body_x + body.width + style.em * 0.08 + ink_margin
    height = max(top + body.height + style.stroke / 2, index.height if index is not None else 0)
    children = (Placement(body, body_x, top),)
    if degree is not None:
        children += (degree,)
    path = QPainterPath()
    path.moveTo(prefix + ink_margin, top + body.height * 0.68)
    path.lineTo(prefix + radical_width * 0.28, top + body.height * 0.58)
    path.lineTo(prefix + radical_width * 0.50, top + body.height - style.stroke / 2)
    path.lineTo(prefix + radical_width, bar_y)
    path.lineTo(width - ink_margin, bar_y)
    return LayoutBox("radical", width, height, top + body.baseline, top + body.math_axis,
                     children=children, strokes=(Stroke(path, style.stroke),))

"""A read-only widget displaying one expression, with a scrollable size hint."""

import math

from PySide6.QtCore import QEvent, QLineF, QPointF, QSize, Signal
from PySide6.QtGui import QPainter, QPalette, QTransform
from PySide6.QtWidgets import QWidget

from equaxis.engine import Diagnostic, EngineError, parse
from equaxis.engine.ast import Statement
from equaxis.engine.limits import DEFAULT_LIMITS

from .diagnostic_location import diagnostic_address, unit_syntax_diagnostic
from .layout import LayoutBox, layout_editable, layout_expression, region_at
from .model import Address, Editable, from_ast, to_ast
from .renderer import paint_diagnostic, paint_layout


class FormulaWidget(QWidget):
    diagnostic_changed = Signal(object)
    _margin = 16
    _edit_units: Address | None = None

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._node: Statement | None = None
        self._editable: Editable | None = None
        self._box: LayoutBox | None = None
        self._diagnostic: Diagnostic | None = None
        self._preview_issue: Address | None = None
        self._zoom = 1.0
        self._update_size()

    @property
    def box(self) -> LayoutBox | None:
        return self._box

    @property
    def diagnostic(self) -> Diagnostic | None:
        return self._diagnostic

    @property
    def zoom(self) -> float:
        return self._zoom

    def set_source(self, source: str) -> None:
        self._editable = None
        self._preview_issue = None
        try:
            node = parse(source)
            box = layout_expression(node, self.font(), self)
        except EngineError as error:
            self._node = None
            self._box = None
            self._diagnostic = error.diagnostic
        else:
            self._node = node
            self._box = box
            self._diagnostic = unit_syntax_diagnostic(node)
            if self._diagnostic is not None and self._diagnostic.span is not None:
                self._preview_issue = diagnostic_address(
                    to_ast(from_ast(node)), source, self._diagnostic.span, DEFAULT_LIMITS,
                )
        self._update_size()
        self.diagnostic_changed.emit(self._diagnostic)

    def set_editable(self, expression: Editable) -> None:
        self._node = None
        self._preview_issue = None
        try:
            self._box = layout_editable(expression, self.font(), self, edit_units=self._edit_units)
        except EngineError as error:
            self._box = None
            self._editable = None
            self._diagnostic = error.diagnostic
        else:
            self._editable = expression
            self._diagnostic = None
        self._update_size()
        self.diagnostic_changed.emit(self._diagnostic)

    def set_zoom(self, zoom: float) -> None:
        if not 0.25 <= zoom <= 4:
            raise ValueError("Zoom must be between 0.25 and 4")
        self._zoom = zoom
        self._update_size()

    def sizeHint(self) -> QSize:
        padding = 2 * self._margin
        if self._box is None:
            return QSize(padding, padding)
        return QSize(
            math.ceil(self._box.width * self._zoom) + padding,
            math.ceil(self._box.height * self._zoom) + padding,
        )

    def _update_size(self) -> None:
        self.setMinimumSize(self.sizeHint())
        self.updateGeometry()
        self.update()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.DevicePixelRatioChange):
            if (node := getattr(self, "_node", None)) is not None:
                self._box = layout_expression(node, self.font(), self)
                self._update_size()
            elif (expression := getattr(self, "_editable", None)) is not None:
                self._box = layout_editable(expression, self.font(), self, edit_units=self._edit_units)
                self._update_size()

    def _formula_transform(self) -> QTransform:
        return QTransform.fromTranslate(self._margin, self._margin).scale(self._zoom, self._zoom)

    def _paint_overlay(self, painter: QPainter, palette: QPalette) -> None:
        if self._preview_issue is not None and self._box is not None:
            rect = region_at(self._box, self._preview_issue)
            if rect is not None:
                y = rect.bottom() - 0.8
                paint_diagnostic(painter, QLineF(rect.left(), y, rect.right(), y), palette)

    def paintEvent(self, event: QEvent) -> None:
        painter = QPainter(self)
        try:
            palette = self.palette()
            painter.fillRect(self.rect(), palette.brush(QPalette.ColorRole.Base))
            if self._box is not None:
                painter.setWorldTransform(self._formula_transform(), True)
                paint_layout(painter, self._box, QPointF(), palette.color(QPalette.ColorRole.Text))
                self._paint_overlay(painter, palette)
        finally:
            painter.end()

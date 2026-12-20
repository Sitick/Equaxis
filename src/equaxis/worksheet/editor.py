"""One transparent native editor over the viewport, using existing math geometry."""

from math import ceil, floor

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QMouseEvent, QPainter, QPalette, QTransform, QWheelEvent
from PySide6.QtWidgets import QApplication

from equaxis.math_editor.editor_widget import EditorWidget
from equaxis.math_editor.layout import layout_editable
from equaxis.math_editor.renderer import paint_layout

from .geometry import validate_zoom


class WorksheetEditor(EditorWidget):
    finished = Signal()
    _margin = 2

    def __init__(self, parent=None):
        self._anchor_fraction = QPointF()
        self.calculation_enabled = True
        # The worksheet supplies the region layout when the editor first opens.
        super().__init__(parent, layout_initial=False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)

    def load_region(self, state, box, *, enabled: bool = True) -> None:
        self._clear_sequence()
        self.clear_history()
        self._state = state
        self.calculation_enabled = enabled
        self._box = (layout_editable(state.tree, self.font(), self, edit_units=self._edit_units)
                     if box is not None and box.unit_aliases == "canonical" and self._edit_units is not None else box)
        self._editable = state.tree
        self._node = None
        self._preview_issue = self._diagnostic = self._diagnostic_address = None
        self._geometry = self._geometry_source = None
        self._preferred_x = None
        self._update_size()
        self._reset_blink()

    def place_at(self, point: QPointF, zoom: float) -> None:
        validate_zoom(zoom)
        origin = QPointF(floor(point.x()), floor(point.y()))
        fraction = point - origin
        size_changed = fraction != self._anchor_fraction or zoom != self._zoom
        self._anchor_fraction, self._zoom = fraction, zoom
        self.move(int(origin.x()) - self._margin, int(origin.y()) - self._margin)
        if size_changed:
            self._update_size()

    def sizeHint(self) -> QSize:
        box = self.box
        return QSize(ceil((box.width if box else 0) * self.zoom + self._anchor_fraction.x()) + 2 * self._margin,
                     ceil((box.height if box else 0) * self.zoom + self._anchor_fraction.y()) + 2 * self._margin)

    def _update_size(self) -> None:
        super()._update_size()
        self.resize(self.sizeHint())

    def _formula_transform(self) -> QTransform:
        return QTransform.fromTranslate(self._margin + self._anchor_fraction.x(),
                                       self._margin + self._anchor_fraction.y()).scale(self.zoom, self.zoom)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        try:
            if self.box is not None:
                painter.setWorldTransform(self._formula_transform())
                group = QPalette.ColorGroup.Active if self.calculation_enabled else QPalette.ColorGroup.Disabled
                paint_layout(painter, self.box, QPointF(), self.palette().color(group, QPalette.ColorRole.Text))
                self._paint_overlay(painter, self.palette())
        finally:
            painter.end()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and not self._completion.isVisible():
            self.finished.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:
        point = QPointF(self.pos()) + event.position()
        forwarded = QWheelEvent(point, event.globalPosition(), event.pixelDelta(), event.angleDelta(),
                                event.buttons(), event.modifiers(), event.phase(), event.inverted())
        QApplication.sendEvent(self.parentWidget(), forwarded)
        event.accept()

    def _forward_pan(self, event) -> None:
        forwarded = QMouseEvent(event.type(), QPointF(self.pos()) + event.position(), event.globalPosition(),
                                event.button(), event.buttons(), event.modifiers())
        QApplication.sendEvent(self.parentWidget(), forwarded)
        event.accept()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._forward_pan(event)
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.MouseButton.MiddleButton:
            self._forward_pan(event)
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._forward_pan(event)
        else:
            super().mouseReleaseEvent(event)

    def inputMethodEvent(self, event) -> None:
        # The existing editor consumes Unicode characters, including committed IME text.
        from PySide6.QtGui import QKeyEvent
        for character in event.commitString():
            self.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, 0, Qt.KeyboardModifier.NoModifier, character))
        event.accept()

    def inputMethodQuery(self, query):
        if query == Qt.InputMethodQuery.ImCursorRectangle and self.box is not None:
            line = self.cursor_line()
            return QRectF(line.p1(), line.p2()).normalized().adjusted(-0.5, 0, 0.5, 0)
        return super().inputMethodQuery(query)

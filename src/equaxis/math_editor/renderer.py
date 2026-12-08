"""Paint measured formula boxes with QPainter."""

from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette, QPen

from .layout import LayoutBox


def paint_layout(painter: QPainter, box: LayoutBox, origin: QPointF, color: QColor, *,
                 placeholders: bool = True) -> None:
    painter.save()
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        _paint(painter, box, origin.x(), origin.y(), color, placeholders)
    finally:
        painter.restore()


def paint_selection(painter: QPainter, box: LayoutBox, regions: tuple[QRectF, ...], palette: QPalette) -> None:
    if not regions:
        return
    area = QPainterPath()
    area.setFillRule(Qt.FillRule.WindingFill)
    for rect in regions:
        area.addRect(rect)
    painter.save()
    try:
        painter.setClipPath(area, Qt.ClipOperation.IntersectClip)
        painter.fillPath(area, palette.brush(QPalette.ColorRole.Highlight))
        paint_layout(painter, box, QPointF(), palette.color(QPalette.ColorRole.HighlightedText))
    finally:
        painter.restore()


def paint_diagnostic(painter: QPainter, line: QLineF, palette: QPalette, *, selected: bool = False) -> None:
    role = QPalette.ColorRole.Highlight if selected else QPalette.ColorRole.Base
    color = QColor("#a52229" if palette.color(role).lightnessF() > 0.55 else "#ff9999")
    painter.setPen(QPen(color, 1.4, Qt.PenStyle.DashLine))
    painter.drawLine(line)


def _paint(painter: QPainter, box: LayoutBox, x: float, y: float, color: QColor, placeholders: bool) -> None:
    if not placeholders and box.kind in ("placeholder", "unit_placeholder"):
        return
    for stroke in box.strokes:
        pen = QPen(color)
        pen.setWidthF(stroke.width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPath(stroke.path.translated(x, y))
    if box.text is not None:
        painter.setFont(box.text.font)
        painter.setPen(color)
        painter.drawText(QPointF(x + box.text.x, y + box.baseline), box.text.text)
    for child in box.children:
        _paint(painter, child.box, x + child.x, y + child.y, color, placeholders)

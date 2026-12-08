"""Small vector toolbar icons, painted by Qt in the current window palette."""

from PySide6.QtCore import Qt, QRectF, QPointF
from PySide6.QtGui import QColor, QFont, QIcon, QIconEngine, QPainter, QPen, QPixmap


class _TextIcon(QIconEngine):
    def __init__(self, name, foreground, swatch=None):
        super().__init__()
        self.name = name
        self.foreground = QColor(foreground)
        self.swatch = swatch

    def clone(self):
        return _TextIcon(self.name, self.foreground, self.swatch)

    def pixmap(self, size, mode, state):
        result = QPixmap(size)
        result.fill(Qt.GlobalColor.transparent)
        painter = QPainter(result)
        self.paint(painter, result.rect(), mode, state)
        painter.end()
        return result

    def paint(self, painter, rect, mode, state):
        painter.save()
        side = min(rect.width(), rect.height())
        painter.translate(rect.x()+(rect.width()-side)/2, rect.y()+(rect.height()-side)/2)
        painter.scale(side/24, side/24)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if mode == QIcon.Mode.Disabled:
            painter.setOpacity(0.4)
        painter.setPen(QPen(self.foreground, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        name = self.name
        if name in ('bold', 'italic', 'underline', 'strike', 'color', 'new_text'):
            font = QFont('Sans Serif')
            font.setPixelSize(18)
            font.setBold(name == 'bold')
            font.setItalic(name == 'italic')
            painter.setFont(font)
            glyph = {'bold':'B', 'italic':'I', 'underline':'U', 'strike':'S', 'color':'A', 'new_text':'T'}[name]
            painter.drawText(QRectF(2, 0, 20, 21), Qt.AlignmentFlag.AlignCenter, glyph)
            if name in ('underline', 'strike'):
                y = 20 if name == 'underline' else 12
                painter.drawLine(QPointF(5, y), QPointF(19, y))
            elif name == 'color':
                painter.fillRect(QRectF(3, 20, 18, 3), QColor(self.swatch) if self.swatch else self.foreground)
        elif name == 'background':
            painter.setBrush(QColor(self.swatch) if self.swatch else Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2, 2)
            if not self.swatch:
                painter.drawLine(QPointF(5, 18), QPointF(19, 6))
        elif name == 'clear':
            painter.save()
            painter.translate(12, 11)
            painter.rotate(35)
            painter.drawRoundedRect(QRectF(-5, -7, 10, 14), 1, 1)
            painter.drawLine(QPointF(-5, 1), QPointF(5, 1))
            painter.restore()
            painter.drawLine(QPointF(10, 21), QPointF(21, 21))
        elif name in ('left', 'center', 'right', 'justify'):
            for index, y in enumerate((5, 10, 15, 20)):
                length = 18 if index % 2 == 0 or name == 'justify' else 12
                x = 3 if name in ('left', 'justify') else (24-length)/2 if name == 'center' else 21-length
                painter.drawLine(QPointF(x, y), QPointF(x+length, y))
        else:
            for index, y in enumerate((6, 12, 18)):
                painter.drawLine(QPointF(10, y), QPointF(21, y))
                if name == 'number':
                    font = QFont('Sans Serif')
                    font.setPixelSize(7)
                    painter.setFont(font)
                    painter.drawText(QRectF(1, y-5, 7, 8), Qt.AlignmentFlag.AlignCenter, str(index+1))
                elif name == 'bullet':
                    painter.setBrush(self.foreground)
                    painter.drawEllipse(QPointF(5, y), 1, 1)
            if name in ('indent', 'outdent'):
                a, b = (2, 7) if name == 'indent' else (7, 2)
                painter.drawLine(QPointF(a, 9), QPointF(b, 12))
                painter.drawLine(QPointF(b, 12), QPointF(a, 15))
            elif name == 'no_list':
                painter.drawLine(QPointF(2, 4), QPointF(7, 20))
        painter.restore()


def text_icon(name, foreground, swatch=None):
    return QIcon(_TextIcon(name, foreground, swatch))

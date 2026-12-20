"""Viewport-only painting of page guides and layout warnings on the shared scene."""

from collections.abc import Iterable
from itertools import product

from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPalette, QPen, QPolygonF

from .pages import PageFit, PageIndex, PageRect, PageSettings, PageViewSettings, page_fit, page_ranges, page_rect, work_rect


def _bounds(rect: QRectF) -> PageRect:
    return PageRect(rect.left(), rect.top(), rect.right(), rect.bottom())


def _qt_rect(rect: PageRect) -> QRectF:
    return QRectF(QPointF(rect.left, rect.top), QPointF(rect.right, rect.bottom))


class PageOverlay:
    def __init__(self, pages: PageSettings):
        self.pages = pages
        self.options = PageViewSettings()
        self._fits: dict[str, tuple[PageRect, PageFit]] = {}

    def set_pages(self, pages: PageSettings) -> None:
        if pages != self.pages:
            self.reset(pages)

    def reset(self, pages: PageSettings) -> None:
        self.pages = pages
        self._fits.clear()

    def forget(self, identifier: str) -> None:
        self._fits.pop(identifier, None)

    def fit(self, identifier: str, rect: QRectF) -> PageFit:
        bounds = _bounds(rect)
        cached = self._fits.get(identifier)
        if cached is None or cached[0] != bounds:
            cached = bounds, page_fit(self.pages, bounds)
            self._fits[identifier] = cached
        return cached[1]

    def paint_guides(self, painter: QPainter, rect: QRectF, palette: QPalette, scale: float) -> None:
        if not self.options.boundaries:
            return
        rows, columns = page_ranges(self.pages, _bounds(rect))
        if not rows or not columns:
            return
        paper_color = palette.color(QPalette.ColorRole.Highlight)
        label_color = palette.color(QPalette.ColorRole.Text)
        label_color.setAlpha(215)
        margin_color = QColor(label_color)
        margin_color.setAlpha(155)
        painter.save()
        painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
        pen = QPen(paper_color, 2)
        pen.setCosmetic(True)
        painter.setPen(pen)
        # Shared borders are drawn once along each axis.
        width, height = self.pages.size_mm
        origin = self.pages.origin
        lines = []
        for column in range(columns.start, columns.stop + 1):
            x = origin.x_mm + column * width
            lines.append(QLineF(x, rect.top(), x, rect.bottom()))
        for row in range(rows.start, rows.stop + 1):
            y = origin.y_mm + row * height
            lines.append(QLineF(rect.left(), y, rect.right(), y))
        painter.drawLines(lines)
        labels = self.options.labels and width * scale >= 58 and height * scale >= 24
        if self.options.margins or labels:
            pen.setColor(margin_color)
            pen.setWidthF(1)
            pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            font = QFont()
            font.setPixelSize(11)
            painter.setFont(font)
            for row, column in product(rows, columns):
                index = PageIndex(row, column)
                if self.options.margins:
                    painter.drawRect(_qt_rect(work_rect(self.pages, index)))
                if labels:
                    page = page_rect(self.pages, index)
                    painter.save()
                    painter.translate(page.left, page.top)
                    painter.scale(1 / scale, 1 / scale)
                    painter.setPen(label_color)
                    painter.drawText(QPointF(5, 14), index.label)
                    painter.restore()
        painter.restore()

    def paint_warnings(self, painter: QPainter, items: Iterable, palette: QPalette, scale: float) -> None:
        if not (self.options.boundaries and self.options.warnings):
            return
        dark = palette.color(QPalette.ColorRole.Base).lightness() < 128
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        for item in items:
            bounds = item.sceneBoundingRect()
            fit = self.fit(item.region.id, bounds)
            if fit == PageFit.INSIDE:
                continue
            # Small screen-sized badges sit outside the measured content.
            x, y = bounds.right() + 5 / scale, bounds.top()
            size = 8 / scale
            if fit == PageFit.CROSSES_PAGE:
                painter.setBrush(QColor("#ff826f" if dark else "#b83228"))
                painter.drawPolygon(QPolygonF([QPointF(x, y), QPointF(x + size, y),
                                                QPointF(x + size / 2, y - size)]))
            else:
                painter.setBrush(QColor("#ffca74" if dark else "#906000"))
                painter.drawEllipse(QRectF(x, y - size, size, size))
        painter.restore()

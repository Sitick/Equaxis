"""Grid paint in ViewBox coordinates using its axes' tick positions."""

from itertools import chain
from math import ceil, floor, log10
from weakref import ref

from pyqtgraph import AxisItem
from PySide6.QtCore import QLineF, Qt
from PySide6.QtGui import QPalette, QPen
from PySide6.QtWidgets import QGraphicsItem


class PlotAxisItem(AxisItem):
    def __init__(self, orientation, *, paper=False):
        super().__init__(orientation)
        self.paper = paper
        if paper:
            self.setStyle(autoReduceTextSpace=False)

    def paint(self, painter, option, widget=None):
        if not self.paper:
            super().paint(painter, option, widget)
            return
        # QPicture playback adapts to the device DPI. The page painter already
        # has the physical scale, so draw the same axis specs directly.
        painter.save()
        try:
            if (specs := self.generateDrawSpecs(painter)) is not None:
                self.drawPicture(painter, *specs)
        finally:
            painter.restore()

    def drawPicture(self, painter, axis_spec, tick_specs, text_specs):
        painter.setRenderHint(painter.RenderHint.Antialiasing, False)
        painter.setRenderHint(painter.RenderHint.TextAntialiasing, True)
        for pen, start, end in chain((axis_spec,), tick_specs):
            painter.setPen(pen)
            painter.drawLine(start, end)
        if self.style["tickFont"] is not None:
            painter.setFont(self.style["tickFont"])
        painter.setPen(self.textPen())
        painter.setClipRect(self.boundingRect().toAlignedRect(), Qt.ClipOperation.IntersectClip)
        for rect, flags, text in text_specs:
            painter.drawText(rect, int(flags), text)

    def logTickValues(self, minVal, maxVal, size, stdTicks):
        first, last = ceil(minVal), floor(maxVal)
        if first > last:
            return [(spacing, values) for spacing, values in stdTicks if values]
        step = max(1, ceil((last - first + 1) / max(2, size / 60)))
        major = [float(tick) for tick in range(first, last + 1) if tick % step == 0]
        _, minor = super().logTickValues(minVal, maxVal, size, [])[-1]
        return [(step, major), (None, [tick for tick in minor if tick not in major])]

    def logTickStrings(self, values, scale, spacing):
        if spacing is not None and 0 < spacing < 1:
            precision = min(15, max(3, ceil(-log10(spacing)) + 2))
            return [format(10.0 ** value * scale, f".{precision}g") for value in values]
        return super().logTickStrings(values, scale, spacing)


class PlotGrid(QGraphicsItem):
    def __init__(self, item):
        super().__init__(parent=item.view_box)
        # Qt owns the grid through the ViewBox. A strong back-reference keeps removed plots alive.
        self._item = ref(item)
        self._rect = item.view_box.rect()
        self.setZValue(-10)
        item.view_box.sigRangeChanged.connect(self.refresh)
        item.view_box.sigResized.connect(self.resize)

    def resize(self):
        if (item := self._item()) is None:
            return
        self.prepareGeometryChange()
        self._rect = item.view_box.rect()
        self.update()

    def refresh(self):
        self.update()

    def boundingRect(self):
        return self._rect

    def paint(self, painter, option, widget=None):
        if (item := self._item()) is None:
            return
        style = item.region.appearance
        offsets = (style.major_intensity if style.major_grid else 0,
                   style.minor_intensity if style.minor_grid else 0)
        if not any(offsets):
            return
        rect = self.boundingRect()
        bounds = item.plot_bounds()
        color = item.view.palette().color(QPalette.ColorRole.Text)
        painter.save()
        painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
        for axis, pixels, horizontal in zip(item.axes, (bounds.height(), bounds.width()), (True, False), strict=True):
            lo, hi = axis.range
            if pixels <= 0 or hi <= lo:
                continue
            for level, (_, ticks) in enumerate(axis.tickValues(lo, hi, pixels)):
                intensity = offsets[0] if level == 0 else offsets[1]
                if intensity == 0:
                    continue
                color.setAlpha(intensity)
                pen = QPen(color)
                pen.setCosmetic(not item.paper)
                painter.setPen(pen)
                for tick in ticks:
                    fraction = (tick - lo) / (hi - lo)
                    if horizontal:
                        y = rect.bottom() - fraction * rect.height()
                        painter.drawLine(QLineF(rect.left(), y, rect.right(), y))
                    else:
                        x = rect.left() + fraction * rect.width()
                        painter.drawLine(QLineF(x, rect.top(), x, rect.bottom()))
        painter.restore()

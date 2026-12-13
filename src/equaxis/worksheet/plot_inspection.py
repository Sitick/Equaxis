"""Picking and drawing samples in the worksheet viewport."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from PySide6.QtCore import QLineF, QPointF, QRectF, QSizeF, Qt
from PySide6.QtGui import QFont, QPainter, QPalette, QPen

@dataclass(frozen=True)
class PlotSample:
    curve_id: str
    x: float
    y: float


def nearest_sample(curves, target: QPointF, ranges, pixel_size: QSizeF,
                   *, radius: float | None = None, x_only: bool = False) -> PlotSample | None:
    """Use actual samples and measure distance in pixels, even on anisotropic axes."""
    import numpy as np

    (x_min, x_max), (y_min, y_max) = ranges
    x_span, y_span = x_max - x_min, y_max - y_min
    width, height = pixel_size.width(), pixel_size.height()
    if not all(isfinite(value) and value > 0 for value in (x_span, y_span, width, height)):
        return None
    target_x, target_y = target.x(), target.y()
    if not (isfinite(target_x) and isfinite(target_y)):
        return None
    best_distance = float("inf") if radius is None else radius
    best = None
    if radius is not None:
        x_tolerance, y_tolerance = x_span * (radius / width), y_span * (radius / height)
        x_min, x_max = max(x_min, target_x - x_tolerance), min(x_max, target_x + x_tolerance)
        y_min, y_max = max(y_min, target_y - y_tolerance), min(y_max, target_y + y_tolerance)
    for curve_id, curve, physical in curves:
        x, y = curve.getOriginalDataset()
        if x is None or not len(x):
            continue
        if x_only:
            samples = x if physical is None else physical[:, 0]
            scale = max(abs(target_x), abs(float(samples.min())), abs(float(samples.max()))) or 1
            offset = target_x / scale
            values = samples / scale
            if not values.min() - 1e-14 <= offset <= values.max() + 1e-14:
                continue
            index = np.abs(values - offset).argmin()
            sample = (x[index], y[index]) if physical is None else physical[index]
            return PlotSample(curve_id, *map(float, sample))
        if radius is not None:
            nearby = (x >= x_min) & (x <= x_max) & (y >= y_min) & (y <= y_max)
            x, y = x[nearby], y[nearby]
            if physical is not None:
                physical = physical[nearby]
            if not len(x):
                continue
        with np.errstate(over="ignore"):
            # Divide before multiplying so the scale itself cannot overflow on very small spans.
            distance = np.hypot((x - target_x) / x_span * width, (y - target_y) / y_span * height)
        index = distance.argmin()
        if distance[index] < best_distance:
            best_distance = distance[index]
            sample = (x[index], y[index]) if physical is None else physical[index]
            best = PlotSample(curve_id, *map(float, sample))
    return best


def paint_inspection(painter: QPainter, bounds: QRectF, palette: QPalette, font: QFont,
                     *, marker: QPointF | None, pinned: bool, color, lines: list[str]) -> None:
    if bounds.isEmpty():
        return
    painter.save()
    painter.setClipRect(bounds)
    if marker is not None and bounds.contains(marker):
        painter.setPen(QPen(color, 1))
        painter.drawLine(QLineF(marker + QPointF(-8, 0), marker + QPointF(8, 0)))
        painter.drawLine(QLineF(marker + QPointF(0, -8), marker + QPointF(0, 8)))
        if pinned:
            painter.drawEllipse(marker, 4, 4)
    if lines:
        font = QFont(font)
        font.setPixelSize(12)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        limit = int(bounds.width()) - 18
        if limit > 0 and metrics.height() * len(lines) + 14 < bounds.height():
            lines = [metrics.elidedText(line, Qt.TextElideMode.ElideRight, limit) for line in lines]
            width = max(map(metrics.horizontalAdvance, lines)) + 10
            card = QRectF(bounds.right() - width - 4, bounds.top() + 4, width, metrics.height() * len(lines) + 6)
            if marker is not None and card.contains(marker):
                card.moveLeft(bounds.left() + 4)
            painter.fillRect(card, palette.brush(QPalette.ColorRole.Base))
            painter.setPen(QPen(palette.color(QPalette.ColorRole.Mid), 1))
            painter.drawRect(card)
            painter.setPen(palette.color(QPalette.ColorRole.Text))
            baseline = card.top() + 3 + metrics.ascent()
            for line in lines:
                painter.drawText(QPointF(card.left() + 5, baseline), line)
                baseline += metrics.height()
    painter.restore()

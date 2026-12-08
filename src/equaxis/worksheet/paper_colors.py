"""Foreground colors for the paper rendering of text and plots."""

from PySide6.QtGui import QColor


def _luminance(color: QColor) -> float:
    def linear(channel: float) -> float:
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    return (0.2126 * linear(color.redF()) + 0.7152 * linear(color.greenF())
            + 0.0722 * linear(color.blueF()))


def paper_foreground(source: str, background: QColor, *, minimum: float = 4.5) -> QColor:
    light = _luminance(background) + 0.05
    darken = light / 0.05 >= 1.05 / light
    if source == "auto":
        return QColor("black" if darken else "white")
    color = QColor(source)
    if not color.isValid():
        return QColor("black" if darken else "white")

    def contrast(candidate: QColor) -> float:
        foreground = _luminance(candidate) + 0.05
        return max(light, foreground) / min(light, foreground)

    if contrast(color) >= minimum:
        return color
    # Adjust toward black or white only as far as the contrast requires.
    channels = color.redF(), color.greenF(), color.blueF()
    endpoint = 0.0 if darken else 1.0
    low, high = 0.0, 1.0
    for _ in range(12):
        middle = (low + high) / 2
        candidate = QColor.fromRgbF(*(value + middle * (endpoint - value) for value in channels))
        if contrast(candidate) < minimum:
            low = middle
        else:
            high = middle
    return QColor.fromRgbF(*(value + high * (endpoint - value) for value in channels))

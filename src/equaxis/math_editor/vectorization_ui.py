"""Shared controls for the two structural vectorization commands."""

from PySide6.QtCore import QLineF, QRectF, Qt
from PySide6.QtGui import QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QToolButton


VECTORIZATION = "Векторизация"
VECTORIZATION_WITH_GAPS = "Векторизация с пропусками"
STRICT_SHORTCUT = "Ctrl+Alt+V"
GAPS_SHORTCUT = "Ctrl+Alt+Shift+V"


def set_vectorization_icons(strict, gaps, foreground):
    for action, with_gaps in ((strict, False), (gaps, True)):
        pixmap = QPixmap(48, 48)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(foreground, 3))
        y = 31 if with_gaps else 24
        painter.drawLines((QLineF(5, y, 42, y), QLineF(32, y - 8, 42, y), QLineF(32, y + 8, 42, y)))
        if with_gaps:
            font = QFont(painter.font())
            font.setPixelSize(17)
            painter.setFont(font)
            painter.drawText(QRectF(1, 0, 46, 22), Qt.AlignmentFlag.AlignCenter, "undef")
        painter.end()
        action.setIcon(QIcon(pixmap))


def configure_vectorization_button(button, strict, gaps):
    for action, shortcut in ((strict, STRICT_SHORTCUT), (gaps, GAPS_SHORTCUT)):
        action.setShortcut(shortcut)
        action.setShortcutVisibleInContextMenu(True)
    strict.setToolTip(f"{VECTORIZATION} · {STRICT_SHORTCUT}\n{VECTORIZATION_WITH_GAPS} · {GAPS_SHORTCUT}")
    gaps.setToolTip(f"{VECTORIZATION_WITH_GAPS} · {GAPS_SHORTCUT}")
    menu = QMenu(button)
    menu.setToolTipsVisible(True)
    menu.addActions((strict, gaps))
    button.setMenu(menu)
    button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)

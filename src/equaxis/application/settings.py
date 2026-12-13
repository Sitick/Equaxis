"""Versioned QMainWindow layout, separate from worksheet data."""

from PySide6.QtCore import QByteArray, QRect, QSettings, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QDockWidget, QMainWindow
import json
from dataclasses import asdict
from equaxis.engine import DisplaySettings
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.worksheet.text import TextStyle


def user_display_defaults(store):
    """Last document-wide profile; the historical key remains readable."""
    value=store.value('application/display/defaults','')
    try:
        if not isinstance(value,str) or len(value)>4096:
            return DisplaySettings()
        settings=DisplaySettings(**json.loads(value))
        return settings if settings.decimal_places<=DEFAULT_LIMITS.max_precision else DisplaySettings()
    except (ValueError,TypeError):
        return DisplaySettings()


def save_user_display_defaults(store,settings):
    if not isinstance(settings,DisplaySettings) or settings.decimal_places>DEFAULT_LIMITS.max_precision:
        raise ValueError('Invalid default display settings')
    store.setValue('application/display/defaults',json.dumps(asdict(settings)))
    store.sync()


def user_text_defaults(store: QSettings) -> TextStyle | None:
    value = store.value("application/text/defaults", "")
    if not isinstance(value, str) or not value or len(value) > 4096:
        return None
    try:
        return TextStyle(**json.loads(value))
    except (ValueError, TypeError):
        return None


def save_user_text_defaults(store: QSettings, style: TextStyle) -> None:
    store.setValue("application/text/defaults", json.dumps(asdict(style)))
    store.sync()

LAYOUT_VERSION = 2
GROUP = "application/layout"


def accessible_rect(rect: QRect, screens: list[QRect]) -> QRect:
    if not screens:
        return rect
    screen = max(screens, key=lambda s: s.intersected(rect).width() * s.intersected(rect).height())
    width, height = min(max(100, rect.width()), screen.width()), min(max(80, rect.height()), screen.height())
    x = max(screen.left(), min(rect.x(), screen.right() - width + 1))
    y = max(screen.top(), min(rect.y(), screen.bottom() - height + 1))
    return QRect(x, y, width, height)


def ensure_accessible(window: QMainWindow) -> None:
    screens = [screen.availableGeometry() for screen in QApplication.screens()]
    for widget in (window, *(dock for dock in window.findChildren(QDockWidget) if dock.isFloating())):
        if widget.isMaximized() or widget.isMinimized() or widget.isFullScreen():
            # A native maximized frame can extend past the work area by its resize borders.
            continue
        frame = widget.frameGeometry()
        target = accessible_rect(frame, screens)
        if target != frame:
            # geometry excludes the native frame: keep its title bar inside the screen as well.
            margins = widget.geometry().topLeft() - frame.topLeft()
            widget.resize(max(1, target.width() - frame.width() + widget.width()),
                          max(1, target.height() - frame.height() + widget.height()))
            widget.move(target.topLeft() + margins)


class InterfaceSettings:
    def __init__(self, store: QSettings | None = None) -> None:
        self.store = store if store is not None else QSettings(QSettings.defaultFormat(), QSettings.Scope.UserScope,
                                                             "Equaxis", "Equaxis")

    def restore(self, window: QMainWindow) -> tuple[bool, str]:
        values = {key: self.store.value(f"{GROUP}/{key}") for key in ("version", "geometry", "state", "theme")}
        if all(value is None for value in values.values()):
            return True, "system"
        geometry, state = values["geometry"], values["state"]
        if (str(values["version"]) != str(LAYOUT_VERSION)
                or not isinstance(geometry, QByteArray) or geometry.isEmpty()
                or not isinstance(state, QByteArray) or state.isEmpty()):
            return False, "system"
        if not window.restoreGeometry(geometry) or not window.restoreState(state, LAYOUT_VERSION):
            return False, "system"
        theme = values["theme"]
        return True, theme if theme in ("system", "light", "dark") else "system"

    def save(self, window: QMainWindow, theme: str) -> bool:
        for key, value in (("version", LAYOUT_VERSION), ("geometry", window.saveGeometry()),
                           ("state", window.saveState(LAYOUT_VERSION)), ("theme", theme)):
            self.store.setValue(f"{GROUP}/{key}", value)
        self.store.sync()
        return self.store.status() == QSettings.Status.NoError


def theme_palette(theme: str) -> QPalette:
    if theme == "system":
        scheme = QApplication.styleHints().colorScheme()
        if scheme in (Qt.ColorScheme.Dark, Qt.ColorScheme.Light):
            return theme_palette("dark" if scheme == Qt.ColorScheme.Dark else "light")
        return QApplication.style().standardPalette()
    palette = QPalette()
    dark = theme == "dark"
    background, base, text = ("#292d33", "#1f2329", "#e7eaf0") if dark else ("#edf0f4", "#ffffff", "#202630")
    for role in (QPalette.ColorRole.Window, QPalette.ColorRole.Button):
        palette.setColor(role, QColor(background))
    palette.setColor(QPalette.ColorRole.Base, QColor(base))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(background))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(base))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText,
                 QPalette.ColorRole.ToolTipText):
        palette.setColor(role, QColor(text))
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#9298a2" if dark else "#777e89"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#3467b0"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    return palette

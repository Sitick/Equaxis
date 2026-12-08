"""Native movable toolbars and tab-capable docks with stable object names."""

from collections.abc import Callable, Mapping, Sequence
from math import ceil

from PySide6.QtCore import QPointF, QSize, Qt
from PySide6.QtGui import QAction, QPaintDevice, QPalette
from PySide6.QtWidgets import (
    QDockWidget, QGridLayout, QMainWindow, QMenu, QProxyStyle, QStyle, QStyleOptionMenuItem,
    QToolBar, QToolButton, QWidget,
)

from equaxis.math_editor.layout import LayoutBox
from equaxis.math_editor.renderer import paint_layout


_MathLabels = Mapping[str, Callable[[QPaintDevice], LayoutBox]]


class _MathMenuStyle(QProxyStyle):
    """Keep native menu selection and size the mathematical labels at their natural height."""

    _inset = 10
    _vertical_padding = 3

    def __init__(self, menu: QMenu, labels: _MathLabels):
        # The proxy owns its base style. Use the same style key as the toolbar
        # so the selection background matches the highlighted text palette.
        super().__init__(menu.style().name())
        self.setParent(menu)
        self._labels = labels

    def _label(self, option, widget) -> LayoutBox | None:
        if isinstance(option, QStyleOptionMenuItem) and (layout := self._labels.get(option.text)) is not None:
            return layout(widget)
        return None

    def sizeFromContents(self, item_type, option, size, widget=None):
        measured = super().sizeFromContents(item_type, option, size, widget)
        if item_type == QStyle.ContentsType.CT_MenuItem and (label := self._label(option, widget)) is not None:
            measured = measured.expandedTo(QSize(
                ceil(label.width) + 2 * self._inset, ceil(label.height) + 2 * self._vertical_padding,
            ))
        return measured

    def drawControl(self, element, option, painter, widget=None):
        if element != QStyle.ControlElement.CE_MenuItem or (label := self._label(option, widget)) is None:
            return super().drawControl(element, option, painter, widget)
        background = QStyleOptionMenuItem(option)
        background.text = ""
        super().drawControl(element, background, painter, widget)
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        palette = option.palette
        group = palette.currentColorGroup() if enabled else QPalette.ColorGroup.Disabled
        role = (QPalette.ColorRole.HighlightedText if enabled and option.state & QStyle.StateFlag.State_Selected
                else QPalette.ColorRole.Text)
        x = option.rect.x() + self._inset
        y = option.rect.y() + (option.rect.height() - label.height) / 2
        paint_layout(painter, label, QPointF(x, y), palette.color(group, role))


def toolbar(window: QMainWindow, name: str, title: str, actions: list[QAction]) -> QToolBar:
    bar = QToolBar(title, window)
    bar.setObjectName(f"toolbar.{name}")
    bar.setAllowedAreas(Qt.ToolBarArea.AllToolBarAreas)
    bar.setMovable(True)
    bar.setFloatable(True)
    window.addToolBar(bar)
    bar.addActions(actions)
    for action in actions:
        button = bar.widgetForAction(action)
        if button is not None:
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    return bar


def configure_action_menu(bar: QToolBar, actions: Sequence[QAction], *, labels: _MathLabels | None = None) -> None:
    button = bar.widgetForAction(actions[0])
    menu = QMenu(button)
    menu.setToolTipsVisible(True)
    menu.addActions(actions)
    if labels:
        menu.setStyle(_MathMenuStyle(menu, labels))
    button.setMenu(menu)
    button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)


def dock(window: QMainWindow, name: str, title: str, widget: QWidget,
         area: Qt.DockWidgetArea = Qt.DockWidgetArea.RightDockWidgetArea) -> QDockWidget:
    panel = QDockWidget(title, window)
    panel.setObjectName(f"dock.{name}")
    panel.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
    panel.setWidget(widget)
    window.addDockWidget(area, panel)
    return panel


def action_grid(actions: list[QAction]) -> QWidget:
    widget = QWidget()
    layout = QGridLayout(widget)
    layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
    for index, action in enumerate(actions):
        button = QToolButton()
        button.setDefaultAction(action)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(button, index // 3, index % 3)
    return widget

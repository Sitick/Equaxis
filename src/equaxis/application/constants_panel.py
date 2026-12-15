"""Grouped controls backed by the same catalog used by the evaluator."""

from decimal import Decimal, localcontext
from html import escape

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QGridLayout, QLabel, QLayout, QScrollArea, QStyle, QStyleOptionToolButton, QStylePainter, QToolButton, QVBoxLayout,
    QWidget,
)

from equaxis.units.constants import BUILTIN_CONSTANTS, BuiltinConstant, ConstantCategory


def _symbol(item: BuiltinConstant) -> str:
    subscript = f"<sub>{escape(item.subscript)}</sub>" if item.subscript else ""
    return f"<i>{escape(item.symbol)}{subscript}</i>"


def _tooltip(item: BuiltinConstant) -> str:
    number = item.number
    if number.is_Rational:
        numerator, denominator = map(int, number.as_numer_denom())
        with localcontext() as context:
            context.prec = len(str(abs(numerator))) + len(str(denominator)) * 4
            value = str(Decimal(numerator) / Decimal(denominator))
        sign = "="
    elif number.is_real is False:
        value = str(number).replace("I", "√(−1)")
        sign = "="
    else:
        value = str(number.evalf(item.significant_digits or 10))
        sign = "≈" if item.exact else "="
    unit = f" {escape(item.unit.source)}" if item.unit is not None else ""
    if item.category == ConstantCategory.MATHEMATICAL:
        precision = "Точная математическая константа"
        if sign == "≈":
            precision += " · приближённое справочное значение"
    elif item.exact:
        precision = "Точная физическая константа"
        if sign == "≈":
            precision += " · приближённое справочное значение"
    else:
        precision = f"Измеренная константа · {item.significant_digits} значащих цифр"
        if item.uncertainty is not None:
            precision += f" · стандартная неопределённость {item.uncertainty.evalf(2)}{unit}"
    source = f"{item.edition} · {item.source}" if item.edition else item.source
    return (f"<b>{escape(item.name)}</b><br>{_symbol(item)} {sign} {escape(value)}{unit}"
            f"<br>{precision}<br>Источник: {escape(source)}<br>Синтаксис: const({item.identifier})")


class _ConstantButtons(QWidget):
    def __init__(self, buttons: list[QToolButton]):
        super().__init__()
        self.buttons = buttons
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(3)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        # A wide grid must be able to shrink before its resize event can reflow it.
        self.grid.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.columns = 0
        self._arrange(1)

    def minimumSizeHint(self) -> QSize:
        return QSize(self.buttons[0].minimumWidth(), self.grid.minimumSize().height())

    def _arrange(self, columns: int):
        if self.columns == columns:
            return
        self.columns = columns
        for index, button in enumerate(self.buttons):
            self.grid.removeWidget(button)
            self.grid.addWidget(button, index // columns, index % columns)
        self.updateGeometry()

    def resizeEvent(self, event):
        spacing = self.grid.spacing()
        width = self.buttons[0].width()
        columns = max(1, min(len(self.buttons), (event.size().width() + spacing) // (width + spacing)))
        self._arrange(columns)
        super().resizeEvent(event)


class _ConstantButton(QToolButton):
    def paintEvent(self, event):
        # Draw the native button state, leaving the glyph to the rich text label.
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        option.text = ""
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, option)


def constant_groups(menu, action_for):
    groups = []
    for category in ConstantCategory:
        group = menu.addMenu(category.value)
        actions = []
        for item in BUILTIN_CONSTANTS.values():
            if item.category == category:
                action = action_for(item)
                action.setToolTip(_tooltip(item))
                group.addAction(action)
                actions.append((item, action))
        groups.append((category, actions))
    return groups


class ConstantsPanel(QScrollArea):
    def __init__(self, math, insert, menu):
        super().__init__()

        def action_for(item):
            return math.add(f"constant.{item.identifier}", item.label, lambda: insert(item.identifier))

        self._groups = constant_groups(menu, action_for)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def populate(self, visible: bool) -> None:
        if not visible or self.widget() is not None:
            return

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(4)

        for category, actions in self._groups:
            label = QLabel(category.value)
            label.setWordWrap(True)
            layout.addWidget(label)
            buttons = []
            for item, action in actions:
                button = _ConstantButton()
                button.setObjectName(f"constant.{item.identifier}")
                button.setDefaultAction(action)
                button.setAccessibleName(item.name)
                button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                symbol = QLabel(_symbol(item), button)
                symbol.setAlignment(Qt.AlignmentFlag.AlignCenter)
                symbol.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                size = symbol.sizeHint()
                button.setFixedSize(max(34, size.width() + 10), max(25, size.height() + 6))
                symbol.setGeometry(button.rect())
                button.setToolTip(action.toolTip())
                buttons.append(button)
            width = max(button.width() for button in buttons)
            for button in buttons:
                button.setFixedWidth(width)
                button.findChild(QLabel).setGeometry(button.rect())
            layout.addWidget(_ConstantButtons(buttons))
        layout.addStretch()
        self.setWidget(content)

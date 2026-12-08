"""One native dock's three alphabets, sharing the application's math actions."""

from collections.abc import Callable

from PySide6.QtWidgets import QTabWidget

from equaxis.engine.identifiers import GREEK_LOWER, GREEK_UPPER, GREEK_VARIANTS

from .actions import MathActions
from .toolbars import action_grid

_NAMES = ("Альфа", "Бета", "Гамма", "Дельта", "Эпсилон", "Дзета", "Эта", "Тета", "Йота", "Каппа",
          "Лямбда", "Мю", "Ню", "Кси", "Омикрон", "Пи", "Ро", "Сигма", "Тау", "Ипсилон", "Фи", "Хи", "Пси", "Омега")
_VARIANTS = ("Тета (вариант)", "Фи (вариант)", "Эпсилон (вариант)", "Ро (вариант)", "Пи (вариант)", "Сигма конечная")


def greek_panel(math: MathActions, insert: Callable[[str], None], menu) -> QTabWidget:
    tabs = QTabWidget()
    tabs.setObjectName("greek.alphabets")
    groups = (("Строчные", GREEK_LOWER, tuple(f"{name}, строчная" for name in _NAMES)),
              ("Прописные", GREEK_UPPER, tuple(f"{name}, прописная" for name in _NAMES)),
              ("Варианты", GREEK_VARIANTS, _VARIANTS))
    for title, letters, names in groups:
        actions = []
        for letter, name in zip(letters, names):
            action = math.add(f"greek.{letter}", letter, lambda letter=letter: insert(letter))
            action.setToolTip(f"{name} — {letter}")
            actions.append(action)
        tabs.addTab(action_grid(actions), title)
        menu.addMenu(title).addActions(actions)
    return tabs

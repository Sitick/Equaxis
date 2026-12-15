"""One QAction per mathematical command, shared by all command surfaces."""

from collections.abc import Callable
from typing import TYPE_CHECKING
from weakref import ref

from PySide6.QtGui import QAction

from equaxis.math_editor.structural import Command
from equaxis.worksheet.controller import CommandRouter

if TYPE_CHECKING:
    from .main_window import MainWindow


class MathActions:
    def __init__(self, window: "MainWindow", router: CommandRouter) -> None:
        self._window = ref(window)
        self.router = router
        self.actions: dict[str, QAction] = {}

    def add(self, key: str, label: str, callback: Callable[[], None]) -> QAction:
        action = QAction(label, self._window())
        action.setObjectName(f"action.{key}")
        action.setEnabled(False)

        def run() -> None:
            window = self._window()
            if window is not None and (self.router.active is not None or window._ensure_editor()):
                callback()
                window._focus_editor()

        action.triggered.connect(run)
        self.actions[key] = action
        return action

    def command(self, command: Command, label: str) -> QAction:
        return self.add(command.name.lower(), label, lambda: self.router.dispatch(command))

    def set_enabled(self, enabled: bool) -> None:
        for action in self.actions.values():
            action.setEnabled(enabled)

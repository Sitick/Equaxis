"""One QAction per mathematical command, shared by all command surfaces."""

from collections.abc import Callable

from PySide6.QtGui import QAction
from PySide6.QtCore import QObject

from equaxis.math_editor.structural import Command
from equaxis.worksheet.controller import CommandRouter


class MathActions:
    def __init__(self, parent: QObject, router: CommandRouter, focus: Callable[[], None],
                 prepare: Callable[[], bool] | None = None) -> None:
        self.parent, self.router, self.focus = parent, router, focus
        self.actions: dict[str, QAction] = {}
        self.prepare = prepare

    def add(self, key: str, label: str, callback: Callable[[], None]) -> QAction:
        action = QAction(label, self.parent)
        action.setObjectName(f"action.{key}")
        action.setEnabled(False)

        def run() -> None:
            if self.router.active is not None or self.prepare is not None and self.prepare():
                callback()
                self.focus()

        action.triggered.connect(run)
        self.actions[key] = action
        return action

    def command(self, command: Command, label: str) -> QAction:
        return self.add(command.name.lower(), label, lambda: self.router.dispatch(command))

    def set_enabled(self, enabled: bool) -> None:
        for action in self.actions.values():
            action.setEnabled(enabled)

"""Qt-free routing to the one active mathematical command target."""

from typing import Protocol

from equaxis.math_editor.structural import Command


class MathTarget(Protocol):
    def run_command(self, command: Command) -> None: ...


class CommandRouter:
    def __init__(self) -> None:
        self.active: MathTarget | None = None

    def dispatch(self, command: Command) -> bool:
        if self.active is None:
            return False
        self.active.run_command(command)
        return True

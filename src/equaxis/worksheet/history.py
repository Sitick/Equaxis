"""Bounded worksheet transactions, independent of Qt and the worker."""

from dataclasses import dataclass, fields, is_dataclass, replace
import sys

from .regions import MathRegion
from .model import Region


@dataclass(frozen=True)
class DocumentCommand:
    label: str
    before: tuple[Region, ...]
    after: tuple[Region, ...]
    before_state: int = 0
    after_state: int = 0
    before_settings: tuple[tuple[str, object], ...] = ()
    after_settings: tuple[tuple[str, object], ...] = ()

    @property
    def affected_ids(self) -> frozenset[str]:
        if self.before is self.after:
            return frozenset()
        before = {r.id: r for r in self.before}
        after = {r.id: r for r in self.after}
        return frozenset(identifier for identifier in before.keys() | after.keys()
                         if before.get(identifier) != after.get(identifier))


@dataclass(frozen=True)
class DocumentChange:
    command: DocumentCommand
    revision: int
    direction: str = "forward"


class DocumentHistory:
    def __init__(self, limit: int = 200, *, memory_limit: int = 32 * 1024 * 1024) -> None:
        if type(limit) is not int or limit < 1:
            raise ValueError("History limit must be a positive integer")
        self.limit = limit
        if type(memory_limit) is not int or memory_limit < 1:
            raise ValueError("History memory budget must be positive")
        self.memory_limit = memory_limit
        self.estimated_bytes = 0
        self._objects: dict[int, list] = {}
        self.state = 0
        self._next_state = 1
        self._past: list[DocumentCommand] = []
        self._future: list[DocumentCommand] = []

    def _retain(self, obj) -> None:
        key = id(obj)
        if key in self._objects:
            self._objects[key][0] += 1
            return
        children = (tuple(getattr(obj, f.name) for f in fields(obj)) if is_dataclass(obj)
                    else obj if isinstance(obj, tuple) else ())
        if isinstance(obj, MathRegion):
            children = (*children, *(obj.__dict__[key] for key in ('tree', '_plain_tree', 'statement', 'mathematical_source')
                                    if key in obj.__dict__))
        # Include an allowance for the identity/refcount bookkeeping itself.
        size = sys.getsizeof(obj) + 160
        if is_dataclass(obj) and hasattr(obj, "__dict__"):
            size += sys.getsizeof(obj.__dict__)
        self._objects[key] = [1, size, children]
        self.estimated_bytes += size
        for child in children:
            self._retain(child)

    def _release(self, obj) -> None:
        key = id(obj)
        entry = self._objects[key]
        entry[0] -= 1
        if entry[0]:
            return
        del self._objects[key]
        self.estimated_bytes -= entry[1]
        for child in entry[2]:
            self._release(child)

    @property
    def can_undo(self) -> bool:
        return bool(self._past)

    @property
    def can_redo(self) -> bool:
        return bool(self._future)

    @property
    def undo_label(self) -> str:
        return self._past[-1].label if self._past else ""

    @property
    def redo_label(self) -> str:
        return self._future[-1].label if self._future else ""

    def record(self, before: tuple[Region, ...], after: tuple[Region, ...],
               label: str, *, before_settings=(), after_settings=(), affects_file: bool = True) -> DocumentCommand | None:
        if before == after and before_settings == after_settings:
            return None
        # A session-only command is undoable without advancing the file save point.
        after_state = self.state
        if affects_file:
            after_state = self._next_state
            self._next_state += 1
        command = DocumentCommand(label, before, after, self.state, after_state, before_settings, after_settings)
        self.state = after_state
        for old in self._future:
            self._release(old)
        self._future.clear()
        self._past.append(command)
        self._retain(command)
        while len(self._past) > self.limit or len(self._past) > 1 and self.estimated_bytes > self.memory_limit:
            self._release(self._past.pop(0))
        return command

    def undo(self, current: tuple[Region, ...]) -> DocumentCommand | None:
        if not self._past:
            return None
        command = self._past[-1]
        if current != command.after:
            raise ValueError("Document changed outside the command history")
        self._future.append(self._past.pop())
        self.state = command.before_state
        return command

    def amend_current_regions(self, before: tuple[Region, ...], after: tuple[Region, ...]) -> DocumentCommand:
        """Attach validated display settings to the current document state."""
        state = self._next_state
        self._next_state += 1
        for commands in (self._past, self._future):
            for index in range(len(commands) - 1, -1, -1):
                command = commands[index]
                updates = {}
                if command.before_state == self.state and command.before == before:
                    updates.update(before=after, before_state=state)
                if command.after_state == self.state and command.after == before:
                    updates.update(after=after, after_state=state)
                if updates:
                    updated = replace(command, **updates)
                    self._retain(updated)
                    self._release(command)
                    commands[index] = updated
        old_state, self.state = self.state, state
        return DocumentCommand("Сбросить несовместимые единицы элементов", before, after, old_state, state)

    def redo(self, current: tuple[Region, ...]) -> DocumentCommand | None:
        if not self._future:
            return None
        command = self._future[-1]
        if current != command.before:
            raise ValueError("Document changed outside the command history")
        self._past.append(self._future.pop())
        self.state = command.after_state
        return command

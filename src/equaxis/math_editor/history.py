"""Bounded editor-state history, with no widget or evaluation state."""

from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from .cursor import Position, _is_text
from .editing import EditorState
from .model import Address, Placeholder, get_at, replace_at


@dataclass(frozen=True)
class _Typing:
    address: Address
    after: EditorState
    time: float


class EditorHistory:
    def __init__(self, limit: int = 200, *, interval: float = 0.75, clock: Callable[[], float] = monotonic):
        if limit < 1 or interval < 0:
            raise ValueError("История требует положительного предела и неотрицательного интервала")
        self._limit = limit
        self._interval = interval
        self._clock = clock
        self._past: list[EditorState] = []
        self._future: list[EditorState] = []
        self._typing: _Typing | None = None

    @property
    def can_undo(self) -> bool:
        return bool(self._past)

    @property
    def can_redo(self) -> bool:
        return bool(self._future)

    def end_group(self) -> None:
        self._typing = None

    def clear(self) -> None:
        self.end_group()
        self._past.clear()
        self._future.clear()

    def record(self, before: EditorState, after: EditorState, *, typing: bool = False) -> None:
        if before.tree == after.tree:
            return
        address = _typing_address(before, after) if typing else None
        previous = self._typing
        now = self._clock() if address is not None else 0
        joined = previous is not None and address == previous.address and before == previous.after and (
            0 <= now - previous.time <= self._interval
        )
        if not joined:
            self._past.append(before)
            if len(self._past) > self._limit:
                self._past.pop(0)
        self._future.clear()
        self._typing = _Typing(address, after, now) if address is not None else None

    def undo(self, current: EditorState) -> EditorState | None:
        self.end_group()
        if not self._past:
            return None
        self._future.append(current)
        return self._past.pop()

    def redo(self, current: EditorState) -> EditorState | None:
        self.end_group()
        if not self._future:
            return None
        self._past.append(current)
        return self._future.pop()


def _typing_address(before: EditorState, after: EditorState) -> Address | None:
    address = after.cursor.address
    if before.selection is not None or before.cursor.address != address or after.cursor.position != Position.TEXT:
        return None
    old, new = get_at(before.tree, address), get_at(after.tree, address)
    if not _is_text(new) or not (isinstance(old, Placeholder) or _is_text(old) and old.kind == new.kind):
        return None
    # Commands classified as typed must modify only one token, even when inserted into a slot.
    return address if replace_at(before.tree, address, new) == after.tree else None

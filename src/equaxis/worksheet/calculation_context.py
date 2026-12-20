"""Bindings and dependency reads for one worksheet calculation pass."""

from typing import TYPE_CHECKING

from equaxis.engine.context import Binding, EvaluationContext

if TYPE_CHECKING:
    from .calculation import MathReplay


class WorksheetContext(EvaluationContext):
    reads: dict[str, tuple[Binding | None, bool]] | None = None
    physical_reads: dict | None = None

    def get(self, name):
        value = super().get(name)
        if self.reads is not None:
            self.reads[name] = value, self.is_unavailable(name)
        return value

    def physical_signature(self, name):
        signature = super().physical_signature(name)
        if self.physical_reads is not None:
            self.physical_reads[name] = signature
        return signature

    def replay(self, effect: "MathReplay"):
        if effect.target is not None:
            if effect.binding is None:
                self.invalidate(effect.target)
            else:
                self.bind(effect.target, effect.binding)
        self._unit_registry = effect.registry

"""Request-local reuse of successful, budgeted symbolic preparation."""

from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, fields
from time import perf_counter
from typing import TYPE_CHECKING, TypeVar, cast
from weakref import ReferenceType, ref

import sympy as sp

from .ast import Expression, Node

if TYPE_CHECKING:
    from .context import UserFunction
    from .limits import EvaluationBudget


_Result = TypeVar("_Result")
_FORMAL = object()


@dataclass
class PreparationMetrics:
    attempts: Counter[str] = field(default_factory=Counter)
    successes: Counter[str] = field(default_factory=Counter)
    hits: Counter[str] = field(default_factory=Counter)
    evictions: Counter[str] = field(default_factory=Counter)
    seconds: Counter[str] = field(default_factory=Counter)
    operand_walks: Counter[str] = field(default_factory=Counter)
    operand_hits: Counter[str] = field(default_factory=Counter)
    peak_weight: int = 0


@dataclass(frozen=True)
class _Prepared:
    value: object
    formals: tuple[sp.Symbol, ...]
    cost: int
    weight: int
    owner: ReferenceType["UserFunction"] | None = None


class _TooLarge(Exception):
    pass


class _EntrySize:
    def __init__(self, maximum: int):
        self.maximum = maximum
        self.weight = 0

    def add(self, weight: int) -> None:
        self.weight += weight
        if self.weight > self.maximum:
            raise _TooLarge

    def ast(self, value: object) -> None:
        self.add(1)
        if isinstance(value, Node):
            for item in fields(value):
                if item.name != "span":
                    self.ast(getattr(value, item.name))
        elif isinstance(value, tuple):
            for child in value:
                self.ast(child)
        elif isinstance(value, str):
            self.add(len(value) // 32)

    def number(self, number: sp.Basic) -> None:
        self.add(1)
        if isinstance(number, sp.Rational):
            self.add((number.p.bit_length() + number.q.bit_length()) // 256)
        elif isinstance(number, sp.Float):
            self.add(number._prec // 256)
        elif isinstance(number, sp.Symbol):
            self.add(len(number.name) // 32)

    def key(self, number: sp.Basic, formals: dict[sp.Symbol, int]) -> tuple:
        self.number(number)
        if isinstance(number, sp.Symbol) and number in formals:
            return _FORMAL, formals[number]
        if isinstance(number, sp.Float):
            return type(number), number._mpf_, number._prec
        if number.args:
            return type(number), tuple(self.key(child, formals) for child in number.args)
        return type(number), number


class PreparedExpressions:
    """Keep mathematical data only. Bindings and errors stay in the evaluator."""

    def __init__(
        self, *, max_entries: int = 128, max_weight: int = 32768, max_entry_weight: int = 4096,
        metrics: PreparationMetrics | None = None, reuse_operands: bool = True,
    ) -> None:
        self.max_entries = max_entries
        self.max_weight = max_weight
        self.max_entry_weight = min(max_entry_weight, max_weight)
        self.metrics = metrics
        self.reuse_operands = reuse_operands and bool(max_entries)
        self.weight = 0
        self._entries: OrderedDict[tuple, _Prepared] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def prepare(
        self, operation: str, definition: int, node: Expression, budget: "EvaluationBudget",
        inputs: tuple[sp.Expr, ...], formals: tuple[sp.Symbol, ...],
        build: Callable[[], _Result], expressions: Callable[[_Result], Iterable[sp.Expr]],
        *, controls: tuple = (), owner: "UserFunction | None" = None,
        retain: Callable[[_Result], bool] | None = None,
    ) -> tuple[_Result, tuple[sp.Symbol, ...]]:
        if not self.max_entries and self.metrics is None:
            return build(), formals
        key = None
        size = _EntrySize(self.max_entry_weight)
        if self.max_entries:
            positions = {symbol: index for index, symbol in enumerate(formals)}
            try:
                arguments = tuple(size.key(number, positions) for number in inputs)
                formal_signature = tuple((symbol.name, tuple(sorted(symbol.assumptions0.items()))) for symbol in formals)
                key = (operation, definition, node, budget.settings, budget.limits, controls, formal_signature, arguments,
                       owner is not None)
                entry = self._entries.get(key)
            except (_TooLarge, RecursionError):
                key = None
        if key is not None and entry is not None and entry.owner is not None and entry.owner() is not owner:
            self.weight -= self._entries.pop(key).weight
            entry = None
        if key is not None and entry is not None:
            # A miss at the budget boundary reproduces the original failing
            # operation, its source span and its partial budget consumption.
            if entry.cost <= budget.available:
                if entry.cost:
                    budget.consume(node.span, entry.cost)
                self._entries.move_to_end(key)
                if self.metrics is not None:
                    hits = self.metrics.hits if owner is None else self.metrics.operand_hits
                    hits[operation] += 1
                return cast(_Result, entry.value), entry.formals
            key = None

        before = budget.remaining
        if self.metrics is None:
            value = build()
        elif owner is not None:
            self.metrics.operand_walks[operation] += 1
            value = build()
        else:
            self.metrics.attempts[operation] += 1
            started = perf_counter()
            try:
                value = build()
            finally:
                self.metrics.seconds[operation] += perf_counter() - started
            self.metrics.successes[operation] += 1
        if key is not None and (retain is None or retain(value)):
            try:
                size.ast(node)
                for expression in expressions(value):
                    for part in sp.preorder_traversal(expression):
                        size.number(part)
                for symbol in formals:
                    size.number(symbol)
            except (_TooLarge, RecursionError):
                return value, formals
            self._store(key, _Prepared(value, formals, before - budget.remaining, size.weight,
                                       None if owner is None else ref(owner)))
        return value, formals

    def _store(self, key: tuple, entry: _Prepared) -> None:
        while len(self._entries) >= self.max_entries or self.weight + entry.weight > self.max_weight:
            previous, evicted = self._entries.popitem(last=False)
            self.weight -= evicted.weight
            if self.metrics is not None and evicted.owner is None:
                self.metrics.evictions[previous[0]] += 1
        self._entries[key] = entry
        self.weight += entry.weight
        if self.metrics is not None:
            self.metrics.peak_weight = max(self.metrics.peak_weight, self.weight)

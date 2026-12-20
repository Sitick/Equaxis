"""One Qt-free sequential pass over an immutable worksheet snapshot."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from time import monotonic
from typing import TYPE_CHECKING

from equaxis.engine import Diagnostic, EngineError, parse
from equaxis.engine.ast import Assignment, FunctionDefinition, IndexAssignment, NumericResult, SymbolicResult, UnitDefinitionStatement
from equaxis.engine.identifiers import ORIGIN_NAME, RESERVED_NAMES
from equaxis.engine.isolated import CatalogUnit, IsolatedResult, IsolatedStatus, isolated_failure, encode_isolated_result, MAX_ISOLATED_REPLY_BYTES
from equaxis.engine.limits import DEFAULT_LIMITS, EvaluationBudget, EvaluationLimits, calculation_limits, fail_limit
from equaxis.engine.parser import assignment_target
from equaxis.engine.settings import BUDGET_MULTIPLIERS, DOCUMENT_OPERATIONS, CalculationSettings
from equaxis.engine.validation import normalize_name
from equaxis.math_editor.diagnostic_location import address_for_parsed
from equaxis.math_editor.model import EditNode, Kind, to_ast
from equaxis.units.registry import SI_REGISTRY, UnitRegistry

from .model import Worksheet
from .plot import (
    MAX_PASS_PLOT_OPERATIONS, MAX_PASS_PLOT_POINTS, PLOT_TIMEOUT, PLOT_TIME_SECONDS,
    CurveSeries, PlotPoints, PlotRegion, PlotResult, series_key,
)
from .regions import MathRegion, RegionDisplay

if TYPE_CHECKING:
    from equaxis.engine.context import Binding
    from equaxis.engine.prepared import PreparedExpressions
    from equaxis.engine.sequence import ResultValue


class ResultPhase(StrEnum):
    NOT_CALCULATED = "not_calculated"
    RUNNING = "running"
    SUCCESS = "success"
    ERROR = "error"
    INCOMPLETE = "incomplete"
    STALE = "stale"
    STOPPED = "stopped"


@dataclass(frozen=True)
class PassLimits:
    max_regions: int = 10000
    max_operations: int = DOCUMENT_OPERATIONS
    timeout_seconds: float = 30.0

    def __post_init__(self):
        if type(self.max_regions) is not int or not 1 <= self.max_regions <= 10000:
            raise ValueError("Pass region limit must be between 1 and 10000")
        if type(self.max_operations) is not int or not 1 <= self.max_operations <= DOCUMENT_OPERATIONS * max(BUDGET_MULTIPLIERS):
            raise ValueError("Invalid pass operation budget")
        if type(self.timeout_seconds) not in (int, float) or not 0 < self.timeout_seconds <= 120:
            raise ValueError("Pass timeout must be between 0 and 120 seconds")


DEFAULT_PASS_LIMITS = PassLimits()
PASS_BUDGET = Diagnostic(
    "pass_budget_exceeded",
    "Исчерпан общий вычислительный бюджет документа. Его можно увеличить в параметрах вычислений.",
)
PLOT_BUDGET = Diagnostic("operation_limit_exceeded", "Исчерпан общий бюджет вычисления графиков листа")


def document_pass_limits(settings: CalculationSettings, override: PassLimits | None = None) -> PassLimits:
    if override is not None:
        return override
    if settings.document_budget_multiplier == 1:
        return DEFAULT_PASS_LIMITS
    return replace(DEFAULT_PASS_LIMITS, max_operations=DOCUMENT_OPERATIONS * settings.document_budget_multiplier)


@dataclass(frozen=True)
class MathReplay:
    reads: tuple[tuple[str, tuple[Binding | None, bool]], ...]
    target: str | None
    binding: Binding | None
    registry: UnitRegistry
    cost: int
    required: int
    physical_reads: tuple = ()


@dataclass(frozen=True)
class BindingTrace:
    reads: tuple[str, ...]
    target: str | None
    defines_unit: bool = False
    physical_reads: tuple[str, ...] = ()


@dataclass(frozen=True)
class RegionResult:
    region_id: str
    phase: ResultPhase = ResultPhase.NOT_CALCULATED
    presentation: IsolatedResult | None = None
    address: tuple[int, ...] | None = None
    catalog: tuple[CatalogUnit, ...] = ()
    show_result: bool = False
    value: "ResultValue | None" = field(default=None, compare=False, repr=False)
    registry: UnitRegistry = field(default=SI_REGISTRY, compare=False, repr=False)
    presented: "ResultValue | None" = field(default=None, compare=False, repr=False)
    points: PlotPoints | None = None
    plot_operations: int = field(default=0, compare=False, repr=False)
    replay: MathReplay | None = field(default=None, compare=False, repr=False)
    binding_trace: BindingTrace | None = field(default=None, compare=False, repr=False)
    plot_data: PlotResult | None = None

    @property
    def current_diagnostic(self) -> Diagnostic | None:
        if self.presentation is not None:
            if self.phase in (ResultPhase.ERROR, ResultPhase.INCOMPLETE):
                return self.presentation.diagnostic
            if self.phase == ResultPhase.SUCCESS:
                return self.presentation.unit_issue
        return None

    @property
    def plot_point_count(self):
        if self.plot_data is not None:
            return self.plot_data.point_count
        return len(self.points) if self.points is not None else 0


@dataclass(frozen=True)
class PassResult:
    regions: tuple[RegionResult, ...]
    completed: bool = True
    diagnostic: Diagnostic | None = None
    operations: int = 0
    elapsed_seconds: float = 0
    executed_operations: int = 0


class _RegionBudget(EvaluationBudget):
    def __init__(self, limits, total, *, total_diagnostic=PASS_BUDGET, check_time=None):
        super().__init__(limits, prepared=total.prepared)
        self.total = total
        self.total_diagnostic = total_diagnostic
        self.check_time = check_time
        self.required = 0
        self.start = total.remaining
        self.total_limited = False

    @property
    def available(self) -> int:
        return min(self.remaining, self.total.remaining)

    @property
    def can_replay_operand(self) -> bool:
        # Plot sampling checks a deadline at individual budget debits.
        return self.check_time is None

    def require(self, span, cost):
        if self.check_time is not None:
            self.check_time()
        if cost > self.total.remaining and self.total.remaining < self.remaining:
            self.total_limited = True
            fail_limit(self.total_diagnostic.code, self.total_diagnostic.message, span)
        if cost > self.remaining:
            # A replay must still reach the formula limit first.
            self.required = max(self.required, self.start - self.total.remaining + self.remaining)
            fail_limit(
                "operation_limit_exceeded",
                "Превышен вычислительный бюджет формулы. Его можно увеличить в параметрах вычислений.",
                span,
            )
        self.required = max(self.required, self.start - self.total.remaining + cost)

    def consume(self, span, cost=1):
        self.require(span, cost)
        self.remaining -= cost
        self.total.consume(span, cost)


def region_content(region):
    # Coordinates matter through order only; display never changes the environment.
    if isinstance(region, PlotRegion):
        return region.id, series_key(region.series), None
    return region.id, region.mathematical_source, region.draft


def wants_result(region):
    return region.draft is None and (region.source.rstrip().endswith('=') or region.symbolic_result is not None)


def _origin_span(region, address, parse_source=None):
    from equaxis.math_editor.model import _from_ast_with_origins
    node = region.statement if parse_source is None else parse_source(region.source)
    _, origins = _from_ast_with_origins(node)
    while address not in origins and address:
        address = address[:-1]
    return origins[address].span


def result_for_region(record, previous_source, after, *, parse_source=None):
    """Reuse a value while adapting visibility and diagnostic addresses to the marker."""
    visible = wants_result(after) if record.phase == ResultPhase.SUCCESS else record.show_result
    address, presentation = record.address, record.presentation
    if previous_source is not None and previous_source != after.source and after.draft is None:
        if address is not None and previous_source.rstrip().endswith(('=', '->')) != wants_result(after):
            address = (0, *address) if wants_result(after) else (address[1:] if address[:1] == (0,) else None)
        if (presentation is not None and presentation.diagnostic is not None
                and presentation.diagnostic.span is not None and address is not None):
            span = _origin_span(after, address, parse_source)
            presentation = replace(presentation, diagnostic=replace(presentation.diagnostic, span=span))
    if (visible, address, presentation) == (record.show_result, record.address, record.presentation):
        return record
    return replace(record, show_result=visible, address=address, presentation=presentation)


def mathematical_signature(document):
    sources = {}
    contents = []
    for region in document.ordered_calculation_regions:
        if isinstance(region, MathRegion) and region.draft is None:
            if region.source not in sources:
                sources[region.source] = region.mathematical_source
            contents.append((region.id, sources[region.source], None))
        else:
            contents.append(region_content(region))
    return document.calculation, document.row_height_mm, tuple(contents)


def draft_target(region: MathRegion) -> str | None:
    """Only an unambiguous structural binding target may invalidate an old name."""
    tree = region.draft
    if isinstance(tree, EditNode) and tree.kind == Kind.RESULT:
        tree = tree.children[0]
    if not isinstance(tree, EditNode) or tree.kind not in (Kind.ASSIGNMENT, Kind.DEFINITION):
        return None
    target = tree.children[0]
    if isinstance(target, EditNode) and target.kind == Kind.INDEX:
        target = target.children[0]
    if isinstance(target, EditNode) and target.kind == Kind.NAME and not target.draft:
        return target.token if normalize_name(target.token) == target.token else None
    return None


def _address(region: MathRegion, diagnostic: Diagnostic, limits, node, parse_source) -> tuple[int, ...] | None:
    if node is None or diagnostic.span is None:
        return None
    try:
        if region.structured_solvers:
            tree = region.tree
        else:
            from equaxis.math_editor.model import from_ast
            tree = from_ast(node if limits == DEFAULT_LIMITS else parse_source(region.source, limits=DEFAULT_LIMITS))
        return address_for_parsed(to_ast(tree, limits=limits), node, diagnostic.span)
    except (EngineError, ValueError):
        return None


def _record_replay(record, context, target, budget, *, defines_unit=False):
    reads, context.reads = context.reads, None
    physical_reads, context.physical_reads = context.physical_reads, None
    if reads is None or budget.total_limited:
        return record
    if target in RESERVED_NAMES and target != ORIGIN_NAME:
        target = None
    binding = context.get(target) if target is not None else None
    return replace(record, replay=MathReplay(tuple(reads.items()), target, binding, context.unit_registry,
                                            budget.start - budget.total.remaining, budget.required,
                                            tuple(physical_reads.items()) if physical_reads is not None else ()),
                   binding_trace=BindingTrace(tuple(reads), target, defines_unit,
                                              tuple(physical_reads) if physical_reads is not None else ()))


def _can_replay_math(record, context, remaining):
    if record is None:
        return False
    effect = record.replay
    return (effect is not None and context.unit_registry is record.registry and effect.required <= remaining
            and all(context.get(name) is value and context.is_unavailable(name) == unavailable
                    for name, (value, unavailable) in effect.reads)
            and all(context.physical_signature(name) == signature for name, signature in effect.physical_reads))


def _catalog_unit(unit):
    try:
        scale = float(unit.scale)
    except OverflowError:
        scale = None
    if scale is not None and not 0 < scale < float("inf"):
        scale = None
    return CatalogUnit(unit.name, unit.dimension, unit.kind, scale)


def _binding_target(node):
    if isinstance(node, NumericResult):
        node = node.expression
    if isinstance(node, (Assignment, FunctionDefinition)):
        return node.target.identifier
    if isinstance(node, IndexAssignment):
        return node.target.base.identifier
    return None


def format_region(record: RegionResult, display: RegionDisplay, limits: EvaluationLimits = DEFAULT_LIMITS,
                  *, budget: EvaluationBudget | None = None) -> RegionResult:
    if record.value is None:
        return record
    from equaxis.engine.result_formatting import _format_unit_choice

    budget = EvaluationBudget(limits) if budget is None else budget
    base = IsolatedResult(status=IsolatedStatus.VALUE)
    reply, presented, active = _format_unit_choice(record.value, record.presented if record.presented is not None else record.value,
        record.presentation.active_unit if record.presentation else None, display.result_unit,
        record.registry, display.formatting, base, budget, cell_units=display.cell_units)
    reply = replace(reply, active_unit=active if reply.text is not None else None)
    if len(encode_isolated_result(reply)) > MAX_ISOLATED_REPLY_BYTES:
        raise EngineError(Diagnostic("output_limit_exceeded", "Превышен размер представления одной области"))
    return replace(record, presentation=reply, presented=presented,
                   phase=ResultPhase.ERROR if reply.diagnostic is not None else ResultPhase.SUCCESS)


def _prepare_pass(document: Worksheet, limits: EvaluationLimits, pass_limits: PassLimits | None):
    ordered = document.ordered_calculation_regions
    pass_limits = document_pass_limits(document.calculation, pass_limits)
    if len(ordered) > pass_limits.max_regions:
        raise ValueError("Document exceeds the pass region limit")
    return ordered, calculation_limits(document.calculation, limits), pass_limits


def evaluate_document(document: Worksheet, *, limits: EvaluationLimits = DEFAULT_LIMITS,
                      pass_limits: PassLimits | None = None, clock=monotonic,
                      _context=None, _prefix=(), _prefix_cost=0, _after=None, _parse=parse, _plot_cache=None,
                      _math_replays=None, _observe=None, _prepared: PreparedExpressions | None = None) -> PassResult:
    ordered, limits, pass_limits = _prepare_pass(document, limits, pass_limits)
    return _evaluate_ordered(document, ordered, limits=limits, pass_limits=pass_limits, clock=clock,
                             _context=_context, _prefix=_prefix, _prefix_cost=_prefix_cost, _after=_after,
                             _parse=_parse, _plot_cache=_plot_cache, _math_replays=_math_replays,
                             _observe=_observe, _prepared=_prepared)


def _evaluate_ordered(document: Worksheet, ordered: tuple[MathRegion | PlotRegion, ...], *,
                      limits: EvaluationLimits, pass_limits: PassLimits, clock=monotonic,
                      _context=None, _prefix=(), _prefix_cost=0, _after=None, _parse=parse, _plot_cache=None,
                      _math_replays=None, _observe=None, _prepared: PreparedExpressions | None = None) -> PassResult:
    from equaxis.engine.sequence import _evaluate_statement

    from .calculation_context import WorksheetContext
    from .plot_calculation import VariablePlotCache, evaluate_curves, evaluate_series

    started = clock()
    total = EvaluationBudget(replace(limits, max_operations=pass_limits.max_operations), prepared=_prepared)
    total.consume(None, _prefix_cost)
    context = WorksheetContext() if _context is None else _context
    results = list(_prefix)
    catalogs = {}
    builtins = frozenset(unit.name for unit in SI_REGISTRY.units)
    aborted = None
    plot_total = EvaluationBudget(replace(limits, max_operations=MAX_PASS_PLOT_OPERATIONS), prepared=total.prepared)
    plot_total.consume(None, sum(record.plot_operations for record in _prefix))
    plot_points_left = MAX_PASS_PLOT_POINTS - sum(record.plot_point_count for record in _prefix)
    plot_elapsed = 0.0
    replayed_operations = 0
    plot_cache = VariablePlotCache() if _plot_cache is None else _plot_cache
    for index in range(len(results), len(ordered)):
        if _observe is not None:
            _observe(index, context, pass_limits.max_operations - total.remaining)
        region = ordered[index]
        registry = context.unit_registry
        catalog_key = id(registry)
        if catalog_key not in catalogs:
            catalogs[catalog_key] = tuple(_catalog_unit(u) for u in registry.units if u.name not in builtins)
        record = RegionResult(region.id, catalog=catalogs[catalog_key], registry=registry)
        if aborted is None and clock() - started - plot_elapsed > pass_limits.timeout_seconds:
            aborted = Diagnostic("evaluation_timeout", "Превышено время полного вычислительного прохода")
        if aborted is None and isinstance(region, MathRegion) and total.remaining < 1:
            aborted = PASS_BUDGET
        if aborted is not None:
            results.append(replace(record, phase=ResultPhase.ERROR, presentation=isolated_failure(aborted)))
            continue
        replay = _math_replays.get(region.id) if _math_replays is not None else None
        effect = replay.replay if replay is not None else None
        reuse = _can_replay_math(replay, context, total.remaining)
        if _after is not None:
            _after(index, context, pass_limits.max_operations - total.remaining, reuse)
        if reuse:
            total.consume(None, effect.cost)
            context.replay(effect)
            results.append(replay)
            replayed_operations += effect.cost
            continue
        if isinstance(region, PlotRegion):
            plot_started = clock()

            def check_plot_time():
                if plot_elapsed + clock() - plot_started > PLOT_TIME_SECONDS:
                    raise EngineError(Diagnostic(PLOT_TIMEOUT, "Превышено время вычисления графиков листа"))

            plot_start_operations = plot_total.remaining

            def budget_for_curve():
                return _RegionBudget(limits, plot_total, total_diagnostic=PLOT_BUDGET, check_time=check_plot_time)

            if isinstance(region.series, CurveSeries):
                plot = evaluate_curves(region.series, context, document.calculation, budget_for_curve,
                                       remaining_points=plot_points_left, cache=plot_cache)
                plot_points_left -= plot.point_count
                if plot.axes is None:
                    diagnostic = next(curve.diagnostic for curve in plot.curves)
                    record = replace(record, phase=ResultPhase.ERROR, presentation=isolated_failure(diagnostic),
                                     plot_data=plot)
                else:
                    record = replace(record, phase=ResultPhase.SUCCESS,
                                     presentation=IsolatedResult(status=IsolatedStatus.DEFINITION),
                                     points=plot.single_points, plot_data=plot)
                plot_elapsed += clock() - plot_started
                results.append(replace(record, plot_operations=plot_start_operations - plot_total.remaining))
                continue
            plot_budget = budget_for_curve()
            try:
                points = evaluate_series(region.series, context, document.calculation, plot_budget, _parse,
                                         remaining_points=plot_points_left, cache=plot_cache)
                check_plot_time()
                plot_points_left -= len(points)
                record = replace(record, points=points, phase=ResultPhase.SUCCESS,
                                 presentation=IsolatedResult(status=IsolatedStatus.DEFINITION))
            except EngineError as error:
                record = replace(record, phase=ResultPhase.ERROR, presentation=isolated_failure(error.diagnostic))
            plot_elapsed += clock() - plot_started
            results.append(replace(record, plot_operations=plot_start_operations - plot_total.remaining))
            continue
        budget = _RegionBudget(limits, total)
        if _math_replays is not None:
            context.reads = {}
            context.physical_reads = {}
        budget.consume(None)  # Even constants and drafts consume the whole-pass budget.
        if region.draft is not None:
            target = draft_target(region)
            if target is not None:
                context.invalidate(target)
            conversion = to_ast(region.draft, limits=limits)
            issue = conversion.issue
            diagnostic = Diagnostic(issue.code if issue else "incomplete_expression", issue.message if issue else "Незавершённое выражение")
            record = replace(record, phase=ResultPhase.INCOMPLETE, address=issue.address if issue else None,
                             presentation=isolated_failure(diagnostic))
            results.append(_record_replay(record, context, target, budget) if _math_replays is not None else record)
            continue
        node = None
        try:
            node = _parse(region.source, limits=limits)
            value = _evaluate_statement(node, context, document.calculation, budget, assignment_result=True)
            record = replace(record, phase=ResultPhase.SUCCESS, value=value, presented=value,
                             show_result=isinstance(node, (NumericResult, SymbolicResult)),
                             presentation=IsolatedResult(status=IsolatedStatus.DEFINITION))
        except EngineError as error:
            target = assignment_target(region.source, limits)
            if target is not None:
                context.invalidate(target)
            diagnostic = error.diagnostic
            record = replace(record, phase=ResultPhase.ERROR, presentation=isolated_failure(diagnostic),
                             address=_address(region, diagnostic, limits, node, _parse))
            if total.remaining <= 0:
                aborted = PASS_BUDGET
        else:
            target = _binding_target(node) if _math_replays is not None else None
            try:
                record = format_region(record, document.effective_display(region), limits, budget=budget)
            except EngineError as error:
                # Presentation failure must not revoke a successfully computed binding.
                record = replace(record, phase=ResultPhase.ERROR, presentation=isolated_failure(error.diagnostic))
                if total.remaining <= 0:
                    aborted = PASS_BUDGET
        if _math_replays is not None:
            record = _record_replay(record, context, target, budget, defines_unit=isinstance(node, UnitDefinitionStatement))
        results.append(record)
    elapsed = clock() - started
    if aborted is None and elapsed - plot_elapsed > pass_limits.timeout_seconds:
        aborted = Diagnostic("evaluation_timeout", "Превышено время полного вычислительного прохода")
    operations = pass_limits.max_operations - total.remaining
    if _observe is not None:
        _observe(len(ordered), context, operations)
    return PassResult(tuple(results), aborted is None, aborted, operations, elapsed,
                      operations - _prefix_cost - replayed_operations)

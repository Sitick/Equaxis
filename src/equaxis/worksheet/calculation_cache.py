"""Bounded single-revision caches and sparse environment checkpoints, without Qt."""

from collections import OrderedDict
from dataclasses import dataclass, fields, is_dataclass, replace
from collections.abc import Mapping
import re
from sys import getsizeof

from equaxis.engine import EngineError, parse
from equaxis.engine.ast import DERIVATIVE_ARITY, DISCRETE_OPERATORS
from equaxis.engine.isolated import IsolatedStatus, isolated_failure
from equaxis.engine.limits import DEFAULT_LIMITS, calculation_limits
from .calculation import ResultPhase, WorksheetContext, document_pass_limits, evaluate_document, format_region
from .order import calculation_order
from .plot import NamedSeries, PlotRegion, series_key
from .plot_calculation import PLOT_TIMEOUT, VariablePlotCache


_CALCULUS_CALL = re.compile(r"\b(?:" + "|".join((*DERIVATIVE_ARITY, "integrate", "lim", "taylor", *DISCRETE_OPERATORS)) + r")\s*\(")


def region_content(region):
    # Coordinates matter through order only; display never changes the environment.
    if isinstance(region, PlotRegion):
        return region.id, series_key(region.series), None
    return region.id, region.mathematical_source, region.draft


def wants_result(region):
    return region.draft is None and (region.source.rstrip().endswith('=') or region.symbolic_result is not None)


def _origin_span(region, address):
    from equaxis.math_editor.model import _from_ast_with_origins
    _, origins = _from_ast_with_origins(region.statement)
    while address not in origins and address:
        address = address[:-1]
    return origins[address].span


def result_for_region(record, previous_source, after):
    """Reuse a value while adapting visibility and diagnostic addresses to the marker."""
    visible = wants_result(after) if record.phase == ResultPhase.SUCCESS else record.show_result
    address, presentation = record.address, record.presentation
    if previous_source is not None and previous_source != after.source and after.draft is None:
        if address is not None and previous_source.rstrip().endswith(('=', '->')) != wants_result(after):
            address = (0, *address) if wants_result(after) else (address[1:] if address[:1] == (0,) else None)
        if (presentation is not None and presentation.diagnostic is not None
                and presentation.diagnostic.span is not None and address is not None):
            span = _origin_span(after, address)
            presentation = replace(presentation, diagnostic=replace(presentation.diagnostic, span=span))
    if (visible, address, presentation) == (record.show_result, record.address, record.presentation):
        return record
    return replace(record, show_result=visible, address=address, presentation=presentation)


def mathematical_signature(document):
    return document.calculation, document.row_height_mm, tuple(region_content(r) for r in
        calculation_order(document.regions, document.row_height_mm))


def unchanged_prefix(before, after):
    if before is None or (before.calculation, before.row_height_mm) != (after.calculation, after.row_height_mm):
        return 0
    count = 0
    for a, b in zip(calculation_order(before.regions, before.row_height_mm),
                    calculation_order(after.regions, after.row_height_mm)):
        if region_content(a) != region_content(b):
            break
        count += 1
    return count


def retained_size(value, maximum):
    """Bounded graph estimate, counting shared objects once, including SymPy args."""
    pending, seen, size = [value], set(), 0
    while pending:
        obj = pending.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        size += getsizeof(obj)
        if size > maximum or len(seen) > 250000:
            return maximum + 1
        if isinstance(obj, Mapping):
            pending.extend(obj.keys())
            pending.extend(obj.values())
        elif isinstance(obj, (tuple, list, set, frozenset)):
            pending.extend(obj)
        elif is_dataclass(obj) and not isinstance(obj, type):
            pending.extend(getattr(obj, f.name) for f in fields(obj))
        elif type(obj).__module__.startswith('sympy'):
            pending.extend(getattr(obj, 'args', ()))
            if hasattr(obj, 'shape'):
                pending.extend(obj)
    return size


@dataclass(frozen=True)
class CacheLimits:
    ast_entries: int = 2048
    ast_bytes: int = 8 * 1024 * 1024
    checkpoint_interval: int = 64
    checkpoint_entries: int = 8
    checkpoint_bytes: int = 16 * 1024 * 1024
    result_bytes: int = 32 * 1024 * 1024
    plot_entries: int = 256
    plot_bytes: int = 8 * 1024 * 1024

    def __post_init__(self):
        if any(type(getattr(self, f.name)) is not int or getattr(self, f.name) < 0 for f in fields(self)) or self.checkpoint_interval < 1:
            raise ValueError('Invalid cache limits')


class DocumentEvaluation:
    def __init__(self, cache_limits=CacheLimits()):
        self.cache_limits = cache_limits
        self.ast = OrderedDict()
        self.ast_bytes = 0
        self.clear()

    def clear(self):
        self.document = None
        self.results = ()
        self.checkpoints = OrderedDict()
        self.limits = None
        self.max_operations = None
        self.operations = 0
        self.reformatted_ids = set()
        self.retained_bytes = 0
        self.result_retained_bytes = 0
        self.statistics = {}
        self.plot_cache = VariablePlotCache(max_bytes=self.cache_limits.plot_bytes,
                                            max_entries=self.cache_limits.plot_entries)

    def reset(self):
        self.clear()
        self.ast.clear()
        self.ast_bytes = 0

    def _parse(self, source, *, limits):
        key = source, limits
        if key in self.ast:
            self.statistics['ast_hits'] += 1
            self.ast.move_to_end(key)
            return self.ast[key][0]
        node = parse(source, limits=limits)
        self.statistics['parsed'] += 1
        size = retained_size((source, node), self.cache_limits.ast_bytes)
        if size <= self.cache_limits.ast_bytes:
            self.ast[key] = node, size
            self.ast_bytes += size
            while len(self.ast) > self.cache_limits.ast_entries or self.ast_bytes > self.cache_limits.ast_bytes:
                _, (_, removed) = self.ast.popitem(last=False)
                self.ast_bytes -= removed
        return node

    def reformat(self, preferences):
        records = {record.region_id: record for record in self.results}
        formulas = {region.id for region in self.document.math_regions} if self.document is not None else set()
        if not preferences.keys() <= formulas:
            raise ValueError("Missing cached value; perform calculation")
        updated = []
        for identifier, display in preferences.items():
            original = records[identifier]
            try:
                record = format_region(original, display, self.limits)
            except EngineError as error:
                record = replace(original, phase=ResultPhase.ERROR,
                                 presentation=replace(isolated_failure(error.diagnostic), status=IsolatedStatus.FORMAT_ERROR))
            updated.append(record)
            records[identifier] = record
        self.results = tuple(records[record.region_id] for record in self.results)
        self.reformatted_ids.update(preferences)
        self.result_retained_bytes += retained_size(tuple(updated), self.cache_limits.result_bytes)
        if self.result_retained_bytes > self.cache_limits.result_bytes:
            self.clear()
        return tuple(updated)

    def calculate(self, document, *, full=False, limits=DEFAULT_LIMITS, pass_limits=None, _observe=None):
        document = document.calculation_snapshot()
        limits = calculation_limits(document.calculation, limits)
        pass_limits = document_pass_limits(document.calculation, pass_limits)
        ordered = calculation_order(document.regions, document.row_height_mm)
        if len(ordered) > pass_limits.max_regions:
            raise ValueError("Document exceeds the pass region limit")
        if not ordered:
            self.reset()
        prefix = 0
        previous = self.results
        displays = {r.id: self.document.effective_display(r) for r in self.document.math_regions} if self.document else {}
        previous_regions = {r.id: r for r in self.document.math_regions} if self.document else {}
        # Even a completed pass can have a region-local error caused by the total
        # budget. A different cap can therefore change results before a checkpoint.
        compatible = (not full and self.document is not None and self.document.calculation == document.calculation
                      and self.limits == limits and self.max_operations == pass_limits.max_operations)
        if compatible:
            prefix = unchanged_prefix(self.document, document)
            for index, region in enumerate(ordered[:prefix]):
                if isinstance(region, PlotRegion):
                    presentation = previous[index].presentation
                    plot = previous[index].plot_data
                    if (presentation.diagnostic is not None and presentation.diagnostic.code == PLOT_TIMEOUT
                            or plot is not None and any(curve.diagnostic and curve.diagnostic.code == PLOT_TIMEOUT
                                                        for curve in plot.curves)):
                        prefix = index
                        break
                    continue
                # Formatting is charged to the pass and a separate format request
                # can overwrite a record without having paid that same cost.
                if region.id in self.reformatted_ids or displays[region.id] != document.effective_display(region):
                    prefix = index
                    break
                before = previous_regions[region.id]
                previous_source = before.source
                if previous_source != region.source:
                    old = previous[index]
                    diagnostic = old.presentation.diagnostic
                    if diagnostic is not None and diagnostic.span is not None and (
                        old.address is None or diagnostic.span != _origin_span(before, old.address)
                    ):
                        # A structural highlight can cover more text than the
                        # diagnostic, for example a name inside a compound unit.
                        prefix = index
                        break
                if limits != DEFAULT_LIMITS and previous_source != region.source:
                    try:
                        parse(previous_source, limits=limits)
                        parse(region.source, limits=limits)
                    except EngineError:
                        # A different spelling or result wrapper may exceed a stricter parser limit.
                        prefix = index
                        break
        if full or self.limits != limits or self.document is not None and self.document.calculation != document.calculation:
            self.plot_cache = VariablePlotCache(max_bytes=self.cache_limits.plot_bytes,
                                                max_entries=self.cache_limits.plot_entries)
        self.statistics = dict(prefix=prefix, restored=0, evaluated=0, math_evaluated=0, parsed=0, ast_hits=0)
        restore = max((index for index in self.checkpoints if index <= prefix), default=0)
        context = WorksheetContext()
        cost = 0
        complete_reuse = bool(previous) and prefix == len(ordered) == len(previous)
        if complete_reuse:
            restore = prefix  # No environment is needed when no expression changed.
            cost = self.operations
        elif restore:
            bindings, registry, cost, unavailable = self.checkpoints[restore]
            context = WorksheetContext(bindings, _seed_origin=False, _unit_registry=registry, _unavailable=unavailable)
        self.statistics['restored'] = restore
        checkpoints = OrderedDict((i, state) for i, state in self.checkpoints.items() if i <= restore)
        checkpoint_size = None

        slots = self.cache_limits.checkpoint_entries
        interval = self.cache_limits.checkpoint_interval
        recent = min(2, slots)
        stride = max(interval, ((len(ordered) + max(1, slots-recent)*interval - 1) // (max(1, slots-recent)*interval))*interval)
        planned = set(range(stride, len(ordered), stride)) if slots > recent else set()
        last = (len(ordered)-1)//interval*interval if ordered else 0
        planned.update(index for index in (last-i*interval for i in range(recent)) if index > 0)
        use_math_replays = any(
            isinstance(region.series, NamedSeries) if isinstance(region, PlotRegion)
            else region.symbolic_result is not None or _CALCULUS_CALL.search(region.source) is not None
            for region in ordered
        )
        if slots and use_math_replays:
            # Keep exact prefix states at plot runs and near the end of short sheets.
            planned.update(index for index, region in enumerate(ordered[1:], 1)
                           if isinstance(region, PlotRegion) != isinstance(ordered[index - 1], PlotRegion))
            planned.add(len(ordered) - 1)

        def checkpoint(index, current, operations, reused):
            nonlocal checkpoint_size
            self.statistics['evaluated'] += 1
            if not reused and not isinstance(ordered[index], PlotRegion):
                self.statistics['math_evaluated'] += 1
            if index in planned:
                checkpoints[index] = current.snapshot(), current.unit_registry, operations, current.unavailable_names()
                while len(checkpoints) > self.cache_limits.checkpoint_entries:
                    checkpoints.popitem(last=False)
                checkpoint_size = retained_size(tuple(checkpoints.values()), self.cache_limits.checkpoint_bytes)
                while checkpoints and checkpoint_size > self.cache_limits.checkpoint_bytes:
                    checkpoints.popitem(last=False)
                    checkpoint_size = retained_size(tuple(checkpoints.values()), self.cache_limits.checkpoint_bytes)

        before_prepared, before_hits = self.plot_cache.prepared, self.plot_cache.hits
        before_prepare_seconds = self.plot_cache.prepare_seconds
        replays = None
        if use_math_replays:
            replays = {}
            if compatible:
                current = {region.id: region for region in document.math_regions}
                replays = {record.region_id: record for record in previous
                           if record.replay is not None and record.region_id in current
                           and record.region_id not in self.reformatted_ids
                           and displays[record.region_id] == document.effective_display(current[record.region_id])
                           and previous_regions[record.region_id].source == current[record.region_id].source
                           and previous_regions[record.region_id].draft == current[record.region_id].draft}
        result = evaluate_document(document, limits=limits, pass_limits=pass_limits, _context=context,
            _prefix=previous[:restore], _prefix_cost=cost, _after=checkpoint, _parse=self._parse,
            _plot_cache=self.plot_cache, _math_replays=replays,
            _observe=None if complete_reuse else _observe)
        if not result.completed:
            self.clear()
            return result
        records = list(result.regions)
        changed_presentations = []
        for index in range(restore):
            region = ordered[index]
            if isinstance(region, PlotRegion):
                continue
            before = previous_regions[region.id]
            records[index] = result_for_region(previous[index], before.source if before.draft is None else None, region)
            if records[index] is not previous[index]:
                changed_presentations.append(records[index])
        result = replace(result, regions=tuple(records))
        if restore and use_math_replays:
            previous_ids = {id(record) for record in previous}
            new_records = tuple(record for record in result.regions[restore:] if id(record) not in previous_ids)
        else:
            new_records = result.regions[restore:]
        result_size = (self.result_retained_bytes + retained_size((*changed_presentations, *new_records), self.cache_limits.result_bytes)
                       if restore else retained_size(result.regions, self.cache_limits.result_bytes))
        self.document, self.results, self.checkpoints, self.limits = document, result.regions, checkpoints, limits
        self.max_operations, self.operations = pass_limits.max_operations, result.operations
        self.reformatted_ids.clear()
        self.result_retained_bytes = result_size
        del previous
        self.plot_cache.prune()
        self.statistics.update(plot_prepared=self.plot_cache.prepared - before_prepared,
                               plot_cache_hits=self.plot_cache.hits - before_hits, plot_bytes=self.plot_cache.bytes,
                               plot_prepare_seconds=self.plot_cache.prepare_seconds - before_prepare_seconds)
        if checkpoint_size is None:
            checkpoint_size = retained_size(tuple(checkpoints.values()), self.cache_limits.checkpoint_bytes)
        self.retained_bytes = result_size + checkpoint_size
        # Eviction is whole-revision and safe: the next request falls back to a fresh pass.
        if result_size > self.cache_limits.result_bytes:
            stats = self.statistics
            self.clear()
            self.statistics = {**stats, 'evicted': True}
        return result

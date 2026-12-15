"""Bounded single-revision caches and sparse environment checkpoints, without Qt."""

from collections import OrderedDict
from dataclasses import dataclass, fields, is_dataclass, replace
from collections.abc import Mapping
import re
from sys import getsizeof, modules

from sympy import ImmutableDenseMatrix
from sympy.polys.matrices import DomainMatrix

from equaxis.engine import EngineError, parse
from equaxis.engine.ast import DERIVATIVE_ARITY, DISCRETE_OPERATORS, SymbolicResult
from equaxis.engine.isolated import IsolatedStatus, isolated_failure
from equaxis.engine.limits import DEFAULT_LIMITS, calculation_limits
from .calculation import ResultPhase, WorksheetContext, document_pass_limits, evaluate_document, format_region
from .plot import NamedSeries, PlotRegion, series_key
from .plot_calculation import PLOT_TIMEOUT, VariablePlotCache
from .regions import MathRegion


_CALCULUS_CALL = re.compile(r"\b(?:" + "|".join((*DERIVATIVE_ARITY, "integrate", "lim", "taylor", *DISCRETE_OPERATORS)) + r")\s*\(")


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


def unchanged_prefix(before, after, *, parse_source=None, accepts=None):
    if before is None or (before.calculation, before.row_height_mm) != (after.calculation, after.row_height_mm):
        return 0
    count = 0
    for a, b in zip(before.ordered_calculation_regions, after.ordered_calculation_regions):
        if a.id != b.id or type(a) is not type(b):
            break
        if isinstance(a, PlotRegion):
            if a is not b and series_key(a.series) != series_key(b.series):
                break
        elif a is not b:
            if a.draft != b.draft:
                break
            if a.source != b.source:
                left = a.mathematical_source if parse_source is None else a._mathematical_source(parse_source)
                right = b.mathematical_source if parse_source is None else b._mathematical_source(parse_source)
                if left != right:
                    break
        if accepts is not None and not accepts(count, a, b):
            break
        count += 1
    return count


def retained_size(value, maximum):
    """Bounded graph estimate, counting shared objects once, including SymPy args."""
    pending, seen, size = [value], set(), 0
    ndarray = getattr(modules.get('numpy'), 'ndarray', ())
    while pending:
        obj = pending.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        size += getsizeof(obj)
        if size > maximum or len(seen) > 250000:
            return maximum + 1
        if type(obj) in (str, bytes, int, float, bool, complex, bytearray, type(None)):
            continue
        if isinstance(obj, Mapping):
            pending.extend(obj.keys())
            pending.extend(obj.values())
        elif isinstance(obj, (tuple, list, set, frozenset)):
            pending.extend(obj)
        elif is_dataclass(obj) and not isinstance(obj, type):
            pending.extend(getattr(obj, f.name) for f in fields(obj))
        elif isinstance(obj, ImmutableDenseMatrix):
            # The symbolic cells and the DomainMatrix are both retained. Indexing
            # the matrix would create temporary symbolic wrappers for its storage.
            pending.extend(obj.args)
            pending.append(obj._rep)
        elif isinstance(obj, DomainMatrix):
            pending.extend((obj.rep, obj.shape))
        elif type(obj).__module__.startswith('sympy'):
            pending.extend(getattr(obj, 'args', ()))
            if hasattr(obj, 'shape'):
                pending.extend(obj)
        elif isinstance(obj, memoryview):
            pending.append(obj.obj)
        elif isinstance(obj, ndarray):
            if obj.base is not None:
                pending.append(obj.base)
            if obj.dtype.hasobject:
                # Object arrays can retain values independently of their pointer buffer.
                # The owning array already covers all entries of a view into it.
                if not isinstance(obj.base, ndarray):
                    pending.extend(obj.flat)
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
        self.statistics['parsed'] += 1
        node = parse(source, limits=limits)
        size = retained_size((source, node), self.cache_limits.ast_bytes)
        if size <= self.cache_limits.ast_bytes:
            self.ast[key] = node, size
            self.ast_bytes += size
            while len(self.ast) > self.cache_limits.ast_entries or self.ast_bytes > self.cache_limits.ast_bytes:
                _, (_, removed) = self.ast.popitem(last=False)
                self.ast_bytes -= removed
        return node

    def _requires_replay(self, region):
        if isinstance(region, PlotRegion):
            return isinstance(region.series, NamedSeries)
        if _CALCULUS_CALL.search(region.source):
            return True
        if '->' in region.source:
            try:
                return isinstance(self._parse(region.source, limits=DEFAULT_LIMITS), SymbolicResult)
            except EngineError:
                pass
        return False

    def _result_size(self, records, updates=None):
        maximum = self.cache_limits.result_bytes
        if updates is not None:
            added = retained_size(updates, maximum)
            if added > maximum:
                return added
            estimate = self.result_retained_bytes + added
            if estimate <= maximum:
                return estimate
            # The running estimate also counts records replaced since the last
            # full measurement. Check the live graph before evicting it.
        return retained_size(records, maximum)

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
        self.result_retained_bytes = self._result_size(self.results, tuple(updated))
        if self.result_retained_bytes > self.cache_limits.result_bytes:
            self.clear()
        return tuple(updated)

    def calculate(self, document, *, full=False, limits=DEFAULT_LIMITS, pass_limits=None, _observe=None):
        document = document.calculation_snapshot()
        limits = calculation_limits(document.calculation, limits)
        pass_limits = document_pass_limits(document.calculation, pass_limits)
        ordered = document.ordered_calculation_regions
        if len(ordered) > pass_limits.max_regions:
            raise ValueError("Document exceeds the pass region limit")
        if not ordered:
            self.reset()
        previous = self.results
        previous_document = self.document
        self.statistics = dict(prefix=0, restored=0, evaluated=0, math_evaluated=0, parsed=0, ast_hits=0)
        # Even a completed pass can have a region-local error caused by the total
        # budget. A different cap can therefore change results before a checkpoint.
        compatible = (not full and self.document is not None and self.document.calculation == document.calculation
                      and self.limits == limits and self.max_operations == pass_limits.max_operations)
        display_unchanged = compatible and previous_document.display == document.display

        def same_display(before, after):
            return (display_unchanged and before.display == after.display
                    or previous_document.effective_display(before) == document.effective_display(after))

        def parse_source(source):
            return self._parse(source, limits=DEFAULT_LIMITS)

        def can_restore(index, before, region):
            old = previous[index]
            if isinstance(region, PlotRegion):
                diagnostic = old.presentation.diagnostic
                return not (diagnostic is not None and diagnostic.code == PLOT_TIMEOUT
                            or old.plot_data is not None and any(curve.diagnostic and curve.diagnostic.code == PLOT_TIMEOUT
                                                                for curve in old.plot_data.curves))
            # Formatting consumes pass budget, including when a prior standalone
            # format request has since replaced the cached presentation.
            if region.id in self.reformatted_ids or not same_display(before, region):
                return False
            if before.source == region.source:
                return True
            diagnostic = old.presentation.diagnostic
            if diagnostic is not None and diagnostic.span is not None and (
                    old.address is None or diagnostic.span != _origin_span(before, old.address, parse_source)):
                # The editor node can cover more text than the original diagnostic.
                return False
            if limits != DEFAULT_LIMITS:
                try:
                    self._parse(before.source, limits=limits)
                    self._parse(region.source, limits=limits)
                except EngineError:
                    # A different spelling or result wrapper can exceed a parser limit.
                    return False
            return True

        prefix = unchanged_prefix(previous_document, document, accepts=can_restore, parse_source=parse_source) if compatible else 0
        if full or self.limits != limits or self.document is not None and self.document.calculation != document.calculation:
            self.plot_cache = VariablePlotCache(max_bytes=self.cache_limits.plot_bytes,
                                                max_entries=self.cache_limits.plot_entries)
        self.statistics['prefix'] = prefix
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
        if slots and restore < prefix < len(ordered):
            # The next edit may touch the same boundary. Capture its environment
            # while already replaying the gap from the nearest saved checkpoint.
            planned.add(prefix)
        use_math_replays = any(map(self._requires_replay, ordered))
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
        before_axis_hits, before_converted, before_scaled = self.plot_cache.axis_hits, self.plot_cache.converted, self.plot_cache.scaled
        before_prepare_seconds = self.plot_cache.prepare_seconds
        replays = None
        if use_math_replays:
            replays = {}
            if compatible:
                records_by_id = {record.region_id: record for record in previous[restore:] if record.replay is not None}
                for region in ordered[restore:]:
                    original = records_by_id.get(region.id)
                    if original is None or not isinstance(region, MathRegion) or region.id in self.reformatted_ids:
                        continue
                    before = previous_document.region(region.id)
                    if before.source == region.source and before.draft == region.draft and same_display(before, region):
                        replays[region.id] = original
        result = evaluate_document(document, limits=limits, pass_limits=pass_limits, _context=context,
            _prefix=previous[:restore], _prefix_cost=cost, _after=checkpoint, _parse=self._parse,
            _plot_cache=self.plot_cache, _math_replays=replays,
            _observe=None if complete_reuse else _observe)
        if not result.completed:
            self.clear()
            return result
        changed_presentations = {}
        if restore:
            for index, (before, region) in enumerate(zip(previous_document.ordered_calculation_regions, ordered[:restore])):
                if isinstance(region, MathRegion) and before.source != region.source:
                    record = result_for_region(previous[index], before.source, region, parse_source=parse_source)
                    if record is not previous[index]:
                        changed_presentations[index] = record
        if changed_presentations:
            records = list(result.regions)
            for index, record in changed_presentations.items():
                records[index] = record
            result = replace(result, regions=tuple(records))
        if restore and use_math_replays:
            previous_ids = {id(record) for record in previous}
            new_records = tuple(record for record in result.regions[restore:] if id(record) not in previous_ids)
        else:
            new_records = result.regions[restore:]
        updates = (*changed_presentations.values(), *new_records) if restore else None
        result_size = self._result_size(result.regions, updates)
        self.document, self.results, self.checkpoints, self.limits = document, result.regions, checkpoints, limits
        self.max_operations, self.operations = pass_limits.max_operations, result.operations
        self.reformatted_ids.clear()
        self.result_retained_bytes = result_size
        del previous
        self.plot_cache.prune()
        self.statistics.update(plot_prepared=self.plot_cache.prepared - before_prepared,
                               plot_cache_hits=self.plot_cache.hits - before_hits, plot_bytes=self.plot_cache.bytes,
                               plot_axis_hits=self.plot_cache.axis_hits - before_axis_hits,
                               plot_coordinates=self.plot_cache.converted - before_converted,
                               plot_scaled_coordinates=self.plot_cache.scaled - before_scaled,
                               plot_prepare_seconds=self.plot_cache.prepare_seconds - before_prepare_seconds)
        if checkpoint_size is None:
            checkpoint_size = retained_size(tuple(checkpoints.values()), self.cache_limits.checkpoint_bytes)
        self.retained_bytes = result_size + checkpoint_size
        # Eviction is whole-revision and safe: the next request falls back to a fresh pass.
        if result_size > self.cache_limits.result_bytes:
            stats = self.statistics
            self.clear()
            self.statistics = {**stats, 'evicted': True}
        self.statistics.update(retained_result_bytes=self.result_retained_bytes,
                               retained_checkpoint_bytes=self.retained_bytes - self.result_retained_bytes,
                               retained_plot_bytes=self.plot_cache.bytes, retained_ast_bytes=self.ast_bytes)
        return result

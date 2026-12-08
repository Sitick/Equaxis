"""Verify that a published plot still has the same inputs during an edit."""

from dataclasses import dataclass

from equaxis.engine import EngineError
from equaxis.engine.ast import Assignment, NumericResult
from equaxis.engine.context import RESERVED_NAMES
from equaxis.engine.settings import CalculationSettings

from .calculation import BindingTrace, ResultPhase, draft_target
from .calculation_cache import region_content
from .order import calculation_order
from .plot import NamedSeries, PlotRegion, source_names
from .regions import RegionDisplay


@dataclass(frozen=True)
class _RegionTrace:
    content: tuple
    display: RegionDisplay | None
    bindings: BindingTrace | None


@dataclass(frozen=True)
class PlotDependencyBasis:
    calculation: CalculationSettings
    row_height_mm: float
    traces: tuple[_RegionTrace, ...]

    @classmethod
    def capture(cls, document, results):
        ordered = calculation_order(document.regions, document.row_height_mm)
        last_plot = max((index for index, region in enumerate(ordered)
                         if isinstance(region, PlotRegion) and isinstance(region.series, NamedSeries)
                         and results[region.id].plot_point_count), default=-1)
        if last_plot < 0:
            return None
        # A trace needs no region or worksheet objects from an old revision.
        traces = tuple(_RegionTrace(
            region_content(region),
            None if isinstance(region, PlotRegion) else document.effective_display(region),
            results[region.id].binding_trace,
        ) for region in ordered[:last_plot + 1])
        return cls(document.calculation, document.row_height_mm, traces)


def _edited_target(region):
    if region.draft is not None:
        return draft_target(region)
    try:
        node = region.statement
    except EngineError:
        return None
    if isinstance(node, NumericResult):
        node = node.expression
    return node.target.identifier if isinstance(node, Assignment) else None


def unchanged_plots(before, after, results):
    """Follow changed bindings in order using the preceding pass's read traces."""
    if before is None or (before.calculation, before.row_height_mm) != (after.calculation, after.row_height_mm):
        return frozenset()
    if not any(record.plot_point_count for record in results.values()):
        return frozenset()
    dirty, retained = set(), set()
    for old, new in zip(before.traces, calculation_order(after.regions, after.row_height_mm)):
        is_plot = isinstance(new, PlotRegion)
        if old.content[0] != new.id or (old.display is None) != is_plot:
            # A different order may change which definition is visible.
            break
        if is_plot:
            result = results[new.id]
            if (isinstance(new.series, NamedSeries) and old.content == region_content(new)
                    and result.phase == ResultPhase.SUCCESS and result.plot_point_count
                    and dirty.isdisjoint(source_names(new.series))):
                retained.add(new.id)
            continue
        if old.display != after.effective_display(new):
            break
        trace = old.bindings
        if old.content != region_content(new):
            if trace is None or trace.defines_unit or trace.target is None or trace.target in RESERVED_NAMES:
                break
            if _edited_target(new) != trace.target:
                break
            dirty.add(trace.target)
        elif dirty:
            if trace is None or trace.defines_unit:
                break
            if trace.target is not None:
                if dirty.isdisjoint(trace.reads) and dirty.isdisjoint(trace.physical_reads):
                    # The unchanged writer replaces the previous binding, even when it
                    # deterministically invalidates the name after a failed assignment.
                    dirty.discard(trace.target)
                else:
                    dirty.add(trace.target)
    return frozenset(retained)

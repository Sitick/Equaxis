"""Qt-free ownership of revisions, request identities and derived worksheet results."""

from dataclasses import replace
from uuid import uuid4

from equaxis.engine import Diagnostic, EngineError
from equaxis.engine.limits import DEFAULT_LIMITS, EvaluationLimits
from equaxis.math_editor.model import EditNode, Kind, _walk

from .calculation import PassLimits, RegionResult, ResultPhase
from .calculation_protocol import CalculationReply, CalculationSnapshot, RequestTag
from .model import Worksheet
from .order import calculation_order
from .plot import CurveSeries, FunctionSeries, ParametricSeries, PlotRegion
from .calculation_cache import mathematical_signature, region_content, wants_result, result_for_region
from .plot_dependencies import PlotDependencyBasis, unchanged_plots


def _limit_directions(region):
    try:
        return tuple(node.token for node, _ in _walk(region.tree)
                     if isinstance(node, EditNode) and node.kind == Kind.LIMIT)
    except EngineError:
        return ()


class CalculationController:
    def __init__(self, document: Worksheet, *, document_id: str | None = None):
        self.document_id = document_id or str(uuid4())
        self.document = document.calculation_snapshot()
        self.revision = 0
        self._signature = mathematical_signature(self.document)
        self._next_request = 0
        self.active: RequestTag | None = None
        self.operation = "calculate"
        self.phase = "not_calculated"
        self.diagnostic: Diagnostic | None = None
        self.results = {r.id: RegionResult(r.id) for r in document.calculation_regions}
        self.snapshot: CalculationSnapshot | None = None
        self.cache_request: int | None = None
        self._formatted = {}
        self._formatting = {}
        self._catalog_signature = None
        self._catalog_policy = None
        self._catalogs = {}
        self._calculated_sources = {}
        self.last_reply = None
        self._plot_basis = None
        self._retained_plots = frozenset()

    def synchronize(self, document: Worksheet) -> bool:
        self.visibility_changed = False
        previous = self.document
        regions = document.calculation_regions
        self.formatting_changed = previous.display != document.display
        same_settings = (previous.calculation, previous.row_height_mm) == (document.calculation, document.row_height_mm)
        if same_settings and not self.formatting_changed and regions == previous.regions:
            return False
        document = document.calculation_snapshot()
        same_members = len(regions) == len(previous.regions)
        check_order = previous.row_height_mm != document.row_height_mm
        updated = []
        if same_members:
            for before, after in zip(previous.regions, regions, strict=True):
                if before is after:
                    continue
                if before.id != after.id or type(before) is not type(after):
                    same_members = False
                    break
                check_order |= before.position != after.position
                updated.append((before, after))
        if not same_members:
            updated = []
            for region in regions:
                try:
                    before = previous.region(region.id)
                except KeyError:
                    continue
                if before is not region and type(before) is type(region):
                    updated.append((before, region))
        replacements = {}
        for before, after in updated:
            if isinstance(after, PlotRegion):
                if before.series != after.series:
                    replacements[after.id] = region_content(after)
            else:
                self.formatting_changed |= before.display != after.display
                if (before.source, before.draft) != (after.source, after.draft):
                    replacements[after.id] = region_content(after)
        content = self._signature[2]
        if not same_members:
            content = tuple(region_content(region) for region in calculation_order(regions, document.row_height_mm))
        elif check_order:
            known = {entry[0]: entry for entry in content}
            known.update(replacements)
            content = tuple(known[region.id] for region in calculation_order(regions, document.row_height_mm))
        elif replacements:
            content = tuple(replacements.get(entry[0], entry) for entry in content)
        signature = document.calculation, document.row_height_mm, content
        changed = signature != self._signature
        before, after = self.document.calculation, document.calculation
        policy_changed = before.mode != after.mode or before.budget_multipliers != after.budget_multipliers
        self.document, self._signature = document, signature
        if not same_members:
            records = self.results
            old_types = {r.id: type(r) for r in previous.regions}
            self.results = {r.id: records[r.id] if old_types.get(r.id) is type(r) else RegionResult(r.id) for r in regions}
        for before, region in updated:
            if isinstance(region, PlotRegion) or region.id not in replacements:
                continue
            record = self.results[region.id]
            if region_content(before) == replacements[region.id]:
                self.results[region.id] = result_for_region(record, before.source if before.draft is None else None, region)
            elif record.presentation is not None and _limit_directions(before) != _limit_directions(region):
                self.results[region.id] = replace(record, presentation=None, show_result=False)
            self.visibility_changed |= self.results[region.id] is not record
        if changed:
            self.revision += 1
            self.discard_request()
            self.cache_request = None
            self._calculated_sources.clear()
            self.phase = "stale"
            self.diagnostic = None
            if policy_changed:
                self.results = {identifier: RegionResult(identifier) for identifier in self.results}
                self._formatted.clear()
                self._catalog_signature = self._catalog_policy = self._plot_basis = self.last_reply = None
                self._catalogs.clear()
                self._retained_plots = frozenset()
                return changed
            keep = self._prune_catalogs()
            self._retained_plots = unchanged_plots(self._plot_basis, document, self.results)
            self._stale(set(keep) | self._retained_plots)
            if not any(record.plot_point_count for record in self.results.values()):
                self._plot_basis = None
        return changed

    def _catalog_prefix(self):
        old = self._catalog_signature
        if old is None or old[:2] != self._signature[:2]:
            return ()
        prefix = []
        for before, after in zip(old[2], self._signature[2]):
            if before != after:
                break
            prefix.append(before[0])
        return tuple(prefix)

    def _prune_catalogs(self):
        keep = self._catalog_prefix()
        old = self._catalog_signature
        if old is None or old[:2] != self._signature[:2]:
            self._catalog_signature, self._catalogs = None, {}
            return keep
        length = len(keep)
        content = old[2][:length]
        if length < min(len(old[2]), len(self._signature[2])):
            identifier = old[2][length][0]
            if identifier == self._signature[2][length][0]:
                # A region's catalog precedes its own expression.
                content += ((identifier, None, None),)
        self._catalog_signature = (*old[:2], content)
        self._catalogs = {item[0]: self._catalogs[item[0]] for item in content}
        return keep

    def discard_request(self):
        self.active = self.snapshot = None
        self._formatting.clear()

    def _stale(self, keep=()):
        self.results = {key: replace(record, phase=ResultPhase.STALE, address=None, points=None, plot_data=None)
                        if key not in keep and record.phase != ResultPhase.NOT_CALCULATED else record for key, record in self.results.items()}

    def _tag(self):
        self._next_request += 1
        self.active = RequestTag(self.document_id, self.revision, self._next_request)
        return self.active

    def start(self, *, pass_limits: PassLimits | None = None, limits: EvaluationLimits | None = None,
              full=True) -> CalculationSnapshot:
        tag = self._tag()
        self.snapshot = CalculationSnapshot(tag, self.document, DEFAULT_LIMITS if limits is None else limits, pass_limits)
        self.operation = "calculate"
        self.phase = "running"
        self.diagnostic = None
        self.cache_request = None
        same_policy = self._catalog_policy == (self.snapshot.limits, self.snapshot.pass_limits.max_operations)
        keep = set(self._catalog_prefix()) | self._retained_plots if not full and same_policy else set()
        self.results = {r.id: self.results[r.id] if r.id in keep else replace(self.results[r.id], phase=ResultPhase.RUNNING, address=None, points=None, plot_data=None)
                        for r in self.document.calculation_regions}
        return self.snapshot

    def accept(self, reply: CalculationReply) -> bool:
        if reply.tag != self.active or reply.operation != self.operation:
            return False
        expected = (tuple(entry[0] for entry in self._signature[2])
                    if self.operation == "calculate" else tuple(self._formatting))
        if reply.completed and tuple(record.region_id for record in reply.regions) != expected:
            raise ValueError("Worker returned a mismatched region set or order")
        snapshot = self.snapshot
        before = ({r.id: r.source for r in snapshot.document.math_regions if r.draft is None}
                  if snapshot is not None else self._calculated_sources)
        if before:
            after = {r.id: r for r in self.document.math_regions}
            reply = replace(reply, regions=tuple(result_for_region(record, before[record.region_id], after[record.region_id])
                                                if record.region_id in before and record.region_id in after else record
                                                for record in reply.regions))
        from equaxis.math_editor.model import get_at
        plots = {r.id: r.series for r in self.document.calculation_regions if isinstance(r, PlotRegion)}
        for record in reply.regions:
            is_plot = record.region_id in plots
            if (bool(record.plot_point_count) != (is_plot and record.phase == ResultPhase.SUCCESS)
                    or (is_plot and (record.address is not None or record.show_result or record.binding_trace is not None))):
                raise ValueError("Worker returned invalid plot metadata")
            series = plots.get(record.region_id)
            if record.plot_data is not None:
                if not isinstance(series, CurveSeries) or tuple(curve.id for curve in record.plot_data.curves) != tuple(
                    curve.id for curve in series.curves
                ):
                    raise ValueError("Worker returned mismatched curves")
            elif isinstance(series, CurveSeries) and record.phase == ResultPhase.SUCCESS:
                raise ValueError("Worker omitted the curves")
            if record.points is not None:
                if isinstance(series, (FunctionSeries, ParametricSeries)) and len(record.points) != series.sampling.count:
                    raise ValueError("Worker returned a mismatched sample count")
            if record.address is not None:
                try:
                    get_at(self.document.region(record.region_id).tree, record.address)
                except (KeyError, IndexError, ValueError, EngineError) as error:
                    raise ValueError("Worker returned an invalid diagnostic node") from error
        if not reply.completed:
            self.fail(reply.diagnostic or Diagnostic("worker_failed", "Незавершённый вычислительный проход"))
            return True
        if self.operation == "calculate":
            self.results = {record.region_id: record for record in reply.regions}
            self.cache_request = reply.request_id
            self._formatted = {r.id: snapshot.document.effective_display(r) for r in snapshot.document.math_regions}
            self._calculated_sources = before
            self._catalog_signature = self._signature
            self._catalog_policy = (snapshot.limits, snapshot.pass_limits.max_operations)
            self._catalogs = {record.region_id: record.catalog for record in reply.regions}
            self._plot_basis = PlotDependencyBasis.capture(snapshot.document, self.results)
            self._retained_plots = frozenset()
        else:
            current = {r.id: self.document.effective_display(r) for r in self.document.math_regions}
            for record in reply.regions:
                if current.get(record.region_id) == self._formatting[record.region_id]:
                    self.results[record.region_id] = record
                    self._formatted[record.region_id] = self._formatting[record.region_id]
        for region in self.document.math_regions:
            record = self.results[region.id]
            if record.phase == ResultPhase.SUCCESS and record.show_result != wants_result(region):
                self.results[region.id] = replace(record, show_result=wants_result(region))
        self.phase = "ready"
        self.last_reply = reply
        self.discard_request()
        return True

    def pending_formats(self):
        if self.cache_request is None or self.active is not None:
            return {}
        return {r.id: effective for r in self.document.math_regions
                if r.id in self._formatted and (effective := self.document.effective_display(r)) != self._formatted[r.id]}

    def results_for_copy(self, identifiers):
        """Hide presentations whose settings changed, including during another active request."""
        identifiers = frozenset(identifiers)
        if not identifiers:
            return {}
        return {r.id: self.results[r.id] for r in self.document.math_regions if r.id in identifiers
                if self._formatted.get(r.id) == self.document.effective_display(r)}

    def start_format(self, preferences):
        if self.cache_request is None or self.active is not None:
            return None
        tag = self._tag()
        self.operation = "format"
        self._formatting = dict(preferences)
        for key in preferences:
            self.results[key] = replace(self.results[key], phase=ResultPhase.RUNNING)
        return tag, self.cache_request, preferences

    def fail(self, diagnostic: Diagnostic):
        self.discard_request()
        self.cache_request = None
        self._calculated_sources.clear()
        self.phase = "failed"
        self.diagnostic = diagnostic
        self._plot_basis = None
        self._retained_plots = frozenset()
        self._stale()

    def cancel(self):
        self.fail(Diagnostic("calculation_cancelled", "Вычисление листа отменено"))
        self.phase = "cancelled"
        for region in self.document.calculation_regions:
            if isinstance(region, PlotRegion):
                self.results[region.id] = RegionResult(region.id, phase=ResultPhase.STOPPED)

    def catalog_for(self, identifier):
        """Validate an unchanged prefix; never recompute or expose future definitions."""
        old = self._catalog_signature
        if old is None or old[:2] != self._signature[:2]:
            return (), False
        for before, after in zip(old[2], self._signature[2]):
            if before[0] != after[0]:
                return (), False
            if after[0] == identifier:
                return self._catalogs[identifier], True
            if before != after:
                return (), False
        return (), False

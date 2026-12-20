"""Bounded JSON messages for one document calculation and cached presentation."""

from dataclasses import asdict, dataclass, replace
import base64
import json
import math

from equaxis._json_validation import check_depth
from equaxis.engine import Diagnostic, EngineError
from equaxis.engine.isolated import (
    PROTOCOL_VERSION as ISOLATED_VERSION, IsolatedResult, IsolatedStatus, _decode_dimension, _encode_dimension,
    _isolated_result_fields, _unique_fields, decode_isolated_result,
)
from equaxis.engine.limits import DEFAULT_LIMITS, EvaluationLimits, calculation_limits
from equaxis.engine.settings import CalculationSettings, DisplaySettings
from equaxis.engine.validation import normalize_name
from equaxis.math_editor.clipboard import ClipboardError, decode_tree, encode_tree
from equaxis.units import DIMENSIONLESS, UnitKind
from equaxis.units.definitions import MAX_UNIT_SOURCE_LENGTH
from equaxis.units.parser import parse_unit_syntax, unit_signature

from .calculation import BindingTrace, PassLimits, PassResult, RegionResult, ResultPhase, document_pass_limits
from .model import Worksheet
from .plot import (
    MAX_CURVES, MAX_PASS_PLOT_POINTS, MAX_PLOT_POINTS, POINT, CurveResult, PlotAxis, PlotPoints, PlotRegion,
    PlotResult, read_series, series_fields,
)
from .regions import MathRegion, Position, RegionDisplay
from .settings import MAX_REGION_ID_LENGTH

VERSION = 1
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_REPLY_BYTES = 32 * 1024 * 1024
MAX_BINDING_READS = 256
_DEFAULT_REGION_DISPLAY = RegionDisplay()


@dataclass(frozen=True)
class RequestTag:
    document_id: str
    revision: int
    request_id: int


@dataclass(frozen=True)
class CalculationSnapshot:
    tag: RequestTag
    document: Worksheet
    limits: EvaluationLimits = DEFAULT_LIMITS
    pass_limits: PassLimits | None = None

    def __post_init__(self):
        object.__setattr__(self, 'limits', calculation_limits(self.document.calculation, self.limits))
        object.__setattr__(self, 'pass_limits', document_pass_limits(self.document.calculation, self.pass_limits))
        object.__setattr__(self, 'document', self.document.calculation_snapshot())


@dataclass(frozen=True)
class CalculationReply:
    tag: RequestTag
    regions: tuple[RegionResult, ...] = ()
    completed: bool = True
    diagnostic: Diagnostic | None = None
    operation: str = "calculate"
    operations: int = 0
    elapsed_seconds: float = 0
    executed_operations: int = 0

    @property
    def request_id(self):
        return self.tag.request_id


def _tag(data) -> RequestTag:
    name, revision, request = data["document_id"], data["revision"], data["request_id"]
    if not isinstance(name, str) or not 1 <= len(name) <= 128:
        raise ValueError("Invalid document identifier")
    if type(revision) is not int or not 0 <= revision < 2**63 or type(request) is not int or not 1 <= request < 2**63:
        raise ValueError("Invalid calculation revision or request")
    return RequestTag(name, revision, request)


def message(data: dict, maximum: int) -> bytes:
    payload = (json.dumps({"version": VERSION, **data}, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > maximum:
        raise ValueError("Calculation message exceeds the byte limit")
    return payload


def read_message(payload: bytes, maximum: int) -> dict:
    if not isinstance(payload, bytes) or len(payload) > maximum:
        raise ValueError("Invalid calculation message size")
    text = payload.decode("utf-8")
    check_message_depth(text)
    def invalid_constant(value):
        raise ValueError(f"Non-finite JSON constant: {value}")
    return json.loads(text, object_pairs_hook=_unique_fields, parse_constant=invalid_constant)


def check_message_depth(text: str, *, envelope_depth: int = 0):
    check_depth(text, envelope_depth + 1 + 2 * (DEFAULT_LIMITS.max_ast_depth + 40),
                ClipboardError("Превышена глубина формулы в буфере обмена"),
                unbalanced=ClipboardError("Повреждённые данные формулы в буфере обмена"))


def _message_tag(data) -> RequestTag:
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != VERSION:
        raise ValueError("Unsupported worksheet calculation protocol")
    return _tag(data)


def display_data(display: RegionDisplay) -> dict:
    data = {"unit": display.result_unit, "formatting": asdict(display.formatting), "inherit": display.inherit}
    if display.cell_units:
        data["cell_units"] = display.cell_units
    return data


def read_display(data) -> RegionDisplay:
    required = {"unit", "formatting"}
    if not isinstance(data, dict) or not required <= data.keys() <= required | {"inherit", "cell_units"}:
        raise ValueError("Invalid result preferences")
    if data["unit"] is not None and (not isinstance(data["unit"], str) or not 0 < len(data["unit"]) <= 1024):
        raise ValueError("Invalid preferred unit")
    if not isinstance(data["formatting"], dict):
        raise ValueError("Invalid formatting fields")
    display = DisplaySettings(**data["formatting"])
    if display.decimal_places > DEFAULT_LIMITS.max_precision:
        raise ValueError("Display precision exceeds limits")
    return RegionDisplay(data["unit"], display, data.get("inherit", False), cell_units=data.get("cell_units", ()))


def encode_snapshot(snapshot: CalculationSnapshot) -> bytes:
    return message(_snapshot_data(snapshot), MAX_REQUEST_BYTES)


def _snapshot_data(snapshot: CalculationSnapshot) -> dict:
    document = snapshot.document
    if len(document.regions) > snapshot.pass_limits.max_regions:
        raise ValueError("Too many regions in calculation snapshot")
    regions = []
    size = 4096  # Reserve the small fixed header before constructing the complete frame.
    for region in document.regions:
        row = {"id": region.id, "position": {"x_mm": region.position.x_mm, "y_mm": region.position.y_mm}}
        if isinstance(region, PlotRegion):
            row["series"] = series_fields(region.series, include_style=False)
        else:
            row["source"] = region.source
            if region.display != _DEFAULT_REGION_DISPLAY:
                row["display"] = display_data(region.display)
            if region.draft is not None:
                row["draft"] = json.loads(encode_tree(region.draft))
        size += len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > MAX_REQUEST_BYTES:
            raise ValueError("Calculation snapshot exceeds the byte limit")
        regions.append(row)
    return {"version": VERSION, **asdict(snapshot.tag), "operation": "calculate", "regions": regions,
        "calculation": asdict(document.calculation), "row_height_mm": document.row_height_mm, 'display':asdict(document.display),
        "limits": asdict(snapshot.limits), "pass_limits": asdict(snapshot.pass_limits)}


def decode_snapshot(payload: bytes) -> CalculationSnapshot:
    return _read_snapshot_data(read_message(payload, MAX_REQUEST_BYTES))


def _read_snapshot_data(data) -> CalculationSnapshot:
    tag = _message_tag(data)
    fields = {"version", "document_id", "revision", "request_id", "operation", "regions",
              "calculation", "row_height_mm", "limits", "pass_limits"}
    if not fields <= data.keys() <= fields | {"display"} or data["operation"] != "calculate":
        raise ValueError("Invalid calculation snapshot fields")
    document_display = DisplaySettings(**data.get('display', {}))
    settings = CalculationSettings(**data["calculation"])
    hard_limits = replace(calculation_limits(settings), max_vector_elements=100_000)
    limits = EvaluationLimits(**data["limits"])
    if any(value > getattr(hard_limits, key) for key, value in asdict(limits).items()):
        raise ValueError("Expression limits exceed the worker hard limits")
    pass_limits = PassLimits(**data["pass_limits"])
    if pass_limits.max_operations > max(10_000_000, document_pass_limits(settings).max_operations):
        raise ValueError("Document budget exceeds the worker hard limits")
    if not isinstance(data["regions"], list) or len(data["regions"]) > pass_limits.max_regions:
        raise ValueError("Invalid snapshot regions")
    regions = []
    formula_fields = {"id", "source", "position"}
    formula_options = formula_fields | {"draft", "display"}
    plot_fields = {"id", "position", "series"}
    for region in data["regions"]:
        if not isinstance(region, dict) or not (region.keys() == plot_fields or formula_fields <= region.keys() <= formula_options):
            raise ValueError("Invalid calculation region")
        if not isinstance(region["id"], str) or not 1 <= len(region["id"]) <= MAX_REGION_ID_LENGTH:
            raise ValueError("Invalid calculation region id")
        if "series" in region:
            regions.append(PlotRegion(read_series(region["series"]), Position(**region["position"]), id=region["id"]))
            continue
        if not isinstance(region["source"], str) or len(region["source"]) > DEFAULT_LIMITS.max_expression_length:
            raise ValueError("Invalid calculation source")
        draft_data = region.get("draft")
        draft = decode_tree(json.dumps(draft_data).encode("utf-8")) if draft_data is not None else None
        display = read_display(region["display"]) if "display" in region else _DEFAULT_REGION_DISPLAY
        regions.append(MathRegion(region["source"], Position(**region["position"]), display, region["id"], draft=draft))
    if document_display.decimal_places > DEFAULT_LIMITS.max_precision:
        raise ValueError('Invalid document display precision')
    document = Worksheet(tuple(regions), calculation=settings, row_height_mm=data["row_height_mm"], display=document_display)
    return CalculationSnapshot(tag, document, limits, pass_limits)


def _format_data(tag, calculation_request, preferences):
    return {"version": VERSION, **asdict(tag), "operation": "format", "calculation_request": calculation_request,
            "regions": {key: display_data(value) for key, value in preferences.items()}}


def _read_format_data(data):
    tag = _message_tag(data)
    if set(data) != {"version", "document_id", "revision", "request_id", "operation", "calculation_request", "regions"} or data["operation"] != "format":
        raise ValueError("Invalid formatting request")
    if type(data["calculation_request"]) is not int or not 1 <= data["calculation_request"] < 2**63:
        raise ValueError("Invalid cached calculation identifier")
    if not isinstance(data["regions"], dict) or len(data["regions"]) > PassLimits().max_regions:
        raise ValueError("Invalid format region set")
    if any(not isinstance(key, str) or not 1 <= len(key) <= 128 for key in data["regions"]):
        raise ValueError("Invalid format region identifier")
    return tag, data["calculation_request"], {key: read_display(value) for key, value in data["regions"].items()}


@dataclass(frozen=True)
class ReplyBasis:
    tag: RequestTag
    regions: dict[str, RegionResult]

    @classmethod
    def from_results(cls, tag, records):
        return cls(tag, {record.region_id: record for record in records})

    def matches(self, tag):
        return (self.tag.document_id == tag.document_id and self.tag.request_id < tag.request_id
                and self.tag.revision <= tag.revision)

    def previous_points(self, record):
        previous = self.regions.get(record.region_id)
        return previous is not None and record.points is not None and previous.points is record.points

    def previous_curves(self, identifier):
        record = self.regions.get(identifier)
        return ({curve.id: curve.points for curve in record.plot_data.curves}
                if record is not None and record.plot_data is not None else {})

    def previous_record(self, record):
        previous = self.regions.get(record.region_id)
        if previous is record:
            return True
        if previous is None:
            return False
        if record.points is None and previous.points is None and record.plot_data is None and previous.plot_data is None:
            return previous == record and previous.binding_trace == record.binding_trace
        if record.plot_data is None or previous.plot_data is None:
            return self.previous_points(record) and previous == record
        left, right = previous.plot_data.curves, record.plot_data.curves
        return (len(left) == len(right) and all(a.points is b.points for a, b in zip(left, right, strict=True))
                and previous == record)


def _encoded_points(points):
    row = {"points": base64.b64encode(points.data).decode("ascii")}
    if points.validity is not None:
        row["validity"] = base64.b64encode(points.validity).decode("ascii")
    return row


def _encode_plot(record, basis, point_indices):
    plot = record.plot_data
    axes = [[_encode_dimension(axis.dimension), axis.unit] for axis in plot.axes] if plot.axes is not None else None
    previous = basis.previous_curves(record.region_id) if basis is not None else {}
    curves = []
    for curve in plot.curves:
        row = {"id": curve.id}
        points = curve.points
        if points is None:
            row["issue"] = [curve.diagnostic.code, curve.diagnostic.message]
        elif previous.get(curve.id) is points:
            row["points_previous"] = basis.tag.request_id
        elif id(points) in point_indices:
            row["points_ref"] = point_indices[id(points)]
        else:
            point_indices[id(points)] = len(point_indices)
            row.update(_encoded_points(points))
        curves.append(row)
    return {"axes": axes, "curves": curves}


def encode_reply(reply: CalculationReply, *, basis: ReplyBasis | None = None) -> bytes:
    return message(_reply_data(reply, basis=basis), MAX_REPLY_BYTES)


def _presentation_data(result):
    return {"version": ISOLATED_VERSION, **_isolated_result_fields(result)}


def _reply_data(reply, *, basis=None):
    catalogs, catalog_ids = [], {}
    rows = []
    point_indices = {}
    curve_indices = {}
    size = 4096
    if reply.operation != "calculate" or basis is not None and not basis.matches(reply.tag):
        basis = None
    for record in reply.regions:
        if basis is not None and basis.previous_record(record):
            rows.append({"id": record.region_id, "record_previous": basis.tag.request_id})
            size += 80 + len(record.region_id.encode("utf-8"))
            if size > MAX_REPLY_BYTES:
                raise ValueError("Calculation results exceed the byte limit")
            continue
        if record.catalog not in catalog_ids:
            catalog_ids[record.catalog] = len(catalogs)
            encoded_catalog = _presentation_data(IsolatedResult(status=IsolatedStatus.DEFINITION, custom_units=record.catalog))
            size += len(json.dumps(encoded_catalog, ensure_ascii=False).encode("utf-8"))
            if size > MAX_REPLY_BYTES:
                raise ValueError("Calculation catalogs exceed the byte limit")
            catalogs.append(encoded_catalog)
        row = {"id": record.region_id, "phase": record.phase, "address": record.address,
                     "show_result": record.show_result, "catalog": catalog_ids[record.catalog],
                     "presentation": _presentation_data(record.presentation) if record.presentation else None}
        trace = record.binding_trace
        if (reply.operation == "calculate" and trace is not None
                and len(trace.reads) + len(trace.physical_reads) <= MAX_BINDING_READS):
            row["bindings"] = asdict(trace)
            if not trace.physical_reads:
                del row["bindings"]["physical_reads"]
        if record.plot_data is not None:
            row["plot_data"] = _encode_plot(record, basis, curve_indices)
        elif basis is not None and basis.previous_points(record):
            row["points_previous"] = basis.tag.request_id
        elif record.points is not None:
            key = id(record.points)
            if key in point_indices:
                row["points_ref"] = point_indices[key]
            else:
                point_indices[key] = len(rows)
                row.update(_encoded_points(record.points))
        size += len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > MAX_REPLY_BYTES:
            raise ValueError("Calculation results exceed the byte limit")
        rows.append(row)
    diagnostic = _presentation_data(IsolatedResult(status=IsolatedStatus.ERROR, diagnostic=reply.diagnostic)) if reply.diagnostic else None
    return {"version": VERSION, **asdict(reply.tag), "operation": reply.operation, "regions": rows, "catalogs": catalogs,
                    "completed": reply.completed, "diagnostic": diagnostic, "operations": reply.operations,
                    "elapsed_seconds": reply.elapsed_seconds, "executed_operations": reply.executed_operations}


def _read_points(encoded, limits, validity=None):
    maximum = min(limits.max_vector_elements, MAX_PLOT_POINTS) * POINT.size
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= (maximum + 2) // 3 * 4:
        raise ValueError("Invalid encoded plot size")
    points = base64.b64decode(encoded, validate=True)
    if not 0 < len(points) <= maximum or len(points) % POINT.size:
        raise ValueError("Invalid plot point count")
    if any(not (math.isfinite(x) and math.isfinite(y)) for x, y in POINT.iter_unpack(points)):
        raise ValueError("Invalid plot coordinates")
    if validity is None:
        return PlotPoints(points)
    count = len(points) // POINT.size
    if not isinstance(validity, str) or len(validity) != (count + 2) // 3 * 4:
        raise ValueError("Invalid encoded plot validity mask size")
    mask = base64.b64decode(validity, validate=True)
    if len(mask) != count or any(value not in (0, 1) for value in mask) or not any(mask) or all(mask):
        raise ValueError("Invalid plot validity mask")
    if any(not valid and pair != (0.0, 0.0) for valid, pair in zip(mask, POINT.iter_unpack(points), strict=True)):
        raise ValueError("Nonempty invalid sample")
    return PlotPoints(points, mask)


def _read_bindings(value, limits):
    required = {"reads", "target", "defines_unit"}
    if not isinstance(value, dict) or set(value) not in (required, required | {"physical_reads"}):
        raise ValueError("Invalid binding trace")
    reads, target = value["reads"], value["target"]
    physical_reads = value.get("physical_reads", [])

    def valid(name):
        return isinstance(name, str) and 0 < len(name) <= limits.max_expression_length and normalize_name(name) == name

    if (not isinstance(reads, list) or not isinstance(physical_reads, list)
            or len(reads) + len(physical_reads) > min(MAX_BINDING_READS, limits.max_ast_nodes)
            or not all(valid(name) for name in reads) or len(set(reads)) != len(reads)
            or not all(valid(name) for name in physical_reads) or len(set(physical_reads)) != len(physical_reads)
            or target is not None and not valid(target) or type(value["defines_unit"]) is not bool):
        raise ValueError("Invalid binding trace names")
    return BindingTrace(tuple(reads), target, value["defines_unit"], tuple(physical_reads))


def _read_plot(data, limits, previous, request, point_sources):
    if not isinstance(data, dict) or set(data) != {"axes", "curves"}:
        raise ValueError("Invalid curve plot fields")
    axes = data["axes"]
    if axes is not None:
        if not isinstance(axes, list) or len(axes) != 2:
            raise ValueError("Invalid plot axes")
        parsed = []
        for axis in axes:
            if not isinstance(axis, list) or len(axis) != 2:
                raise ValueError("Invalid plot axis")
            dimension, unit = _decode_dimension(axis[0]), axis[1]
            if not isinstance(unit, str) or len(unit) > MAX_UNIT_SOURCE_LENGTH or not unit and dimension != DIMENSIONLESS:
                raise ValueError("Invalid plot axis unit")
            if unit:
                try:
                    parse_unit_syntax(unit)
                    if dimension == DIMENSIONLESS and unit_signature(unit)[1] is not UnitKind.ANGLE:
                        raise ValueError("Invalid angular plot axis unit")
                except EngineError as error:
                    raise ValueError("Invalid plot axis unit syntax") from error
            parsed.append(PlotAxis(dimension, unit))
        axes = tuple(parsed)
    entries = data["curves"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_CURVES:
        raise ValueError("Invalid curve count")
    curves, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) not in (
            {"id", "issue"}, {"id", "points"}, {"id", "points", "validity"},
            {"id", "points_ref"}, {"id", "points_previous"},
        ):
            raise ValueError("Invalid curve fields")
        identifier = entry["id"]
        if not isinstance(identifier, str) or not 1 <= len(identifier) <= MAX_REGION_ID_LENGTH or identifier in seen:
            raise ValueError("Invalid curve id")
        seen.add(identifier)
        if "issue" in entry:
            issue = entry["issue"]
            if (not isinstance(issue, list) or len(issue) != 2 or not isinstance(issue[0], str)
                    or not 1 <= len(issue[0]) <= 128 or not isinstance(issue[1], str)
                    or not 1 <= len(issue[1]) <= 2 * limits.max_expression_length):
                raise ValueError("Invalid curve diagnostic")
            curves.append(CurveResult(identifier, diagnostic=Diagnostic(*issue)))
            continue
        if "points_previous" in entry:
            reference = entry["points_previous"]
            points = previous.get(identifier)
            if (type(reference) is not int or request != reference or points is None
                    or len(points) > min(limits.max_vector_elements, MAX_PLOT_POINTS)):
                raise ValueError("Invalid reference to previous curve")
        elif "points_ref" in entry:
            index = entry["points_ref"]
            if type(index) is not int or not 0 <= index < len(point_sources):
                raise ValueError("Invalid reference to curve coordinates")
            points = point_sources[index]
        else:
            if "validity" in entry and not isinstance(entry["validity"], str):
                raise ValueError("Invalid curve validity field")
            points = _read_points(entry["points"], limits, entry.get("validity"))
            point_sources.append(points)
        curves.append(CurveResult(identifier, points))
    if (axes is not None) != any(curve.points is not None for curve in curves):
        raise ValueError("Inconsistent axes and curve data")
    return PlotResult(tuple(curves), axes)


def decode_reply(payload: bytes, *, limits: EvaluationLimits = DEFAULT_LIMITS,
                 basis: ReplyBasis | None = None) -> CalculationReply:
    return _read_reply_data(read_message(payload, MAX_REPLY_BYTES), limits=limits, basis=basis)


def _read_reply_data(data, *, limits, basis=None):
    tag = _message_tag(data)
    if set(data) != {"version", "document_id", "revision", "request_id", "operation", "regions", "catalogs",
                    "completed", "diagnostic", "operations", "elapsed_seconds", "executed_operations"} or data["operation"] not in ("calculate", "format"):
        raise ValueError("Invalid calculation reply fields")
    if data["operation"] != "calculate" or basis is not None and not basis.matches(tag):
        basis = None
    if type(data["completed"]) is not bool or type(data["operations"]) is not int or not 0 <= data["operations"] <= 10_000_000:
        raise ValueError("Invalid completion or operation count")
    executed = data["executed_operations"]
    if type(executed) is not int or not 0 <= executed <= data["operations"]:
        raise ValueError("Invalid executed operation count")
    elapsed = data["elapsed_seconds"]
    if type(elapsed) not in (float, int) or not math.isfinite(elapsed) or elapsed < 0:
        raise ValueError("Invalid calculation duration")
    if not isinstance(data["regions"], list) or len(data["regions"]) > PassLimits().max_regions:
        raise ValueError("Invalid result list")
    if not isinstance(data["catalogs"], list) or len(data["catalogs"]) > PassLimits().max_regions:
        raise ValueError("Invalid catalogs")
    def presentation(value):
        return decode_isolated_result(json.dumps(value).encode("utf-8"), limits=limits)
    catalogs = [presentation(value).custom_units for value in data["catalogs"]]
    records = []
    seen = set()
    point_count = 0
    point_sources = {}
    curve_sources = []
    maximum_points = min(limits.max_vector_elements, MAX_PLOT_POINTS)

    def previous_record(identifier, reference):
        if (type(reference) is not int or basis is None or reference != basis.tag.request_id
                or identifier not in basis.regions):
            raise ValueError("Invalid reference to previous region")
        previous = basis.regions[identifier]
        if previous.points is not None and len(previous.points) > maximum_points:
            raise ValueError("Previous plot coordinates exceed current limits")
        if previous.plot_data is not None and any(len(curve.points) > maximum_points
                for curve in previous.plot_data.curves if curve.points is not None):
            raise ValueError("Previous curve coordinates exceed current limits")
        return previous

    for row in data["regions"]:
        fields = {"id", "phase", "address", "show_result", "catalog", "presentation"}
        if not isinstance(row, dict) or set(row) not in (
            fields, fields | {"points"}, fields | {"points", "validity"}, fields | {"points_ref"},
            fields | {"points_previous"}, fields | {"bindings"}, fields | {"plot_data"}, {"id", "record_previous"},
        ):
            raise ValueError("Invalid region result fields")
        identifier = row["id"]
        if not isinstance(identifier, str) or not 1 <= len(identifier) <= 128 or identifier in seen:
            raise ValueError("Invalid or duplicate result region identifier")
        seen.add(identifier)
        if "record_previous" in row:
            previous = previous_record(identifier, row["record_previous"])
            point_count += previous.plot_point_count
            if point_count > MAX_PASS_PLOT_POINTS:
                raise ValueError("Too many plot points in reply")
            records.append(previous)
            continue
        address, catalog = row["address"], row["catalog"]
        if address is not None and (not isinstance(address, list) or len(address) > limits.max_ast_depth or any(type(i) is not int or i < 0 or i > limits.max_ast_nodes for i in address)):
            raise ValueError("Invalid diagnostic address")
        if type(row["show_result"]) is not bool or type(catalog) is not int or not 0 <= catalog < len(catalogs):
            raise ValueError("Invalid region metadata")
        result = presentation(row["presentation"]) if row["presentation"] is not None else None
        phase = ResultPhase(row["phase"])
        if phase not in (ResultPhase.SUCCESS, ResultPhase.ERROR, ResultPhase.INCOMPLETE) or result is None:
            raise ValueError("Invalid finished region status")
        if (phase == ResultPhase.SUCCESS) != (result.diagnostic is None):
            raise ValueError("Inconsistent region result and diagnostic")
        points = None
        plot_data = None
        if "plot_data" in row:
            if data["operation"] != "calculate" or address is not None or row["show_result"]:
                raise ValueError("Invalid curve plot result")
            plot_data = _read_plot(row["plot_data"], limits, basis.previous_curves(identifier) if basis else {},
                                   basis.tag.request_id if basis else None, curve_sources)
            if bool(plot_data.axes) != (phase == ResultPhase.SUCCESS):
                raise ValueError("Inconsistent curve plot status")
            points = plot_data.single_points
            point_count += plot_data.point_count
            if point_count > MAX_PASS_PLOT_POINTS:
                raise ValueError("Too many plot points in reply")
        if "points" in row or "points_ref" in row or "points_previous" in row:
            if (data["operation"] != "calculate" or phase != ResultPhase.SUCCESS or address is not None
                    or row["show_result"] or result.status != IsolatedStatus.DEFINITION):
                raise ValueError("Invalid plot result fields")
            if "validity" in row and not isinstance(row["validity"], str):
                raise ValueError("Invalid plot validity field")
            if "points_previous" in row:
                points = previous_record(identifier, row["points_previous"]).points
                if points is None:
                    raise ValueError("Previous plot coordinates are unavailable")
            elif "points_ref" in row:
                reference = row["points_ref"]
                if type(reference) is not int or reference not in point_sources:
                    raise ValueError("Invalid reference to plot coordinates")
                points = point_sources[reference]
            else:
                points = _read_points(row["points"], limits, row.get("validity"))
                point_sources[len(records)] = points
            point_count += len(points)
            if point_count > MAX_PASS_PLOT_POINTS:
                raise ValueError("Too many plot points in reply")
        trace = None
        if "bindings" in row:
            if data["operation"] != "calculate":
                raise ValueError("Unexpected binding trace")
            trace = _read_bindings(row["bindings"], limits)
        records.append(RegionResult(identifier, phase, result, tuple(address) if address is not None else None,
                                    catalogs[catalog], row["show_result"], points=points, binding_trace=trace,
                                    plot_data=plot_data))
    diagnostic = presentation(data["diagnostic"]).diagnostic if data["diagnostic"] is not None else None
    if data["completed"] != (diagnostic is None):
        raise ValueError("Inconsistent pass completion")
    return CalculationReply(tag, tuple(records), data["completed"], diagnostic, data["operation"],
                            data["operations"], elapsed, executed)

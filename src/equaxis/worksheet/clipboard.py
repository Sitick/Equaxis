"""Versioned region interchange; deliberately distinct from formula fragments and YAML."""

from dataclasses import asdict, dataclass, replace
import json
from uuid import uuid4

from equaxis.engine import EngineError
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.matrix_display import VectorOrientation
from equaxis.engine.settings import DisplaySettings
from equaxis.math_editor.clipboard import ClipboardData, ClipboardError, _check_json_depth, _unique_members, decode_tree, encode_tree, plain_expression
from equaxis.math_editor.model import Editable
from equaxis.units.parser import MAX_UNIT_DEPTH

from .movement import translate_points
from .image import ImageData, ImageRegion
from .model import Region
from .plot import CurveSeries, PLOT_DISPLAY_FIELDS, PlotRegion, PlotViewState, VariableSeries, VectorSeries, plot_fields, read_series
from .regions import MathRegion, Position, RegionDisplay
from .settings import GridSettings, MAX_COORDINATE_MM, finite_number
from .text import TextRegion, text_data, read_text_data

MIME_TYPE = "application/x-equaxis-regions+json"
FORMAT_VERSION = 14
MAX_BYTES = 4 * 1024 * 1024
MAX_REGIONS = 5000


@dataclass(frozen=True)
class RegionFragment:
    content: Region
    x_mm: float
    y_mm: float


def encode_regions(regions: tuple[Region, ...]) -> bytes:
    if not regions or len(regions) > MAX_REGIONS:
        raise ClipboardError("Недопустимое число областей в буфере")
    anchor_x = min(r.position.x_mm for r in regions)
    anchor_y = min(r.position.y_mm for r in regions)
    entries = []
    version = 10
    for region in regions:
        anchor = {"x_mm": region.position.x_mm - anchor_x, "y_mm": region.position.y_mm - anchor_y}
        if isinstance(region, ImageRegion):
            entries.append({"type": "image", **anchor, "data": region.image.encode(), "width_mm": region.width_mm})
            version = FORMAT_VERSION
            continue
        if isinstance(region, PlotRegion):
            fields = plot_fields(region)
            if "view_state" in fields:
                version = max(version, 13)
            entries.append({"type": "plot", **anchor, "plot": fields})
            continue
        if isinstance(region,TextRegion):
            entries.append({"type": "text", **anchor, "text": text_data(region)})
            continue
        entries.append({"type": region.kind, **anchor, "source": region.source,
                        "draft": json.loads(encode_tree(region.draft)) if region.draft is not None else None,
                        "result_unit": region.display.result_unit})
        if not region.display.inherit:
            entries[-1]["formatting"] = asdict(region.display.formatting)
        if region.display.cell_units:
            entries[-1]["cell_units"] = region.display.cell_units
        if region.structured_solvers:
            entries[-1]["structured_solvers"] = region.structured_solvers
        if region.display.vector_orientation != VectorOrientation.BY_SHAPE:
            entries[-1]["vector_orientation"] = region.display.vector_orientation.value
            version = max(version, 11)
        if not region.enabled:
            entries[-1]["enabled"] = False
            version = max(version, 12)
    payload = json.dumps({"version": version, "regions": entries}, ensure_ascii=False,
                         allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_BYTES:
        raise ClipboardError("Группа превышает предел буфера 4 МиБ")
    # Outbound data uses the same validation as inbound data, before a possible cut.
    decode_regions(payload)
    return payload


def _invalid_constant(value):
    raise ClipboardError("Нечисловые координаты в буфере")


def decode_regions(payload: bytes) -> tuple[RegionFragment, ...]:
    if not isinstance(payload, bytes) or len(payload) > MAX_BYTES:
        raise ClipboardError("Недопустимый размер буфера областей")
    try:
        source = payload.decode("utf-8")
        _check_json_depth(source, DEFAULT_LIMITS.max_ast_depth + MAX_UNIT_DEPTH + 8)
        data = json.loads(source, object_pairs_hook=_unique_members, parse_constant=_invalid_constant)
        if not isinstance(data, dict) or set(data) != {"version", "regions"}:
            raise ClipboardError("Ожидается структурированный буфер областей")
        if type(data["version"]) is not int or data["version"] not in range(1, FORMAT_VERSION + 1):
            raise ClipboardError("Несовместимая версия буфера областей")
        entries = data["regions"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_REGIONS:
            raise ClipboardError("Недопустимое число областей в буфере")
        result = []
        for entry in entries:
            if not isinstance(entry, dict) or not {"type", "x_mm", "y_mm"} <= entry.keys():
                raise ClipboardError("Неверные поля области")
            for key in ("x_mm", "y_mm"):
                finite_number(entry[key], key)
                if not 0 <= entry[key] <= 2 * MAX_COORDINATE_MM:
                    raise ClipboardError("Относительные координаты вне допустимого диапазона")
            if entry["type"] == "text":
                if data["version"] < 2 or set(entry) != {"type", "x_mm", "y_mm", "text"}:
                    raise ClipboardError("Неверные поля текстовой области")
                result.append(RegionFragment(read_text_data(entry["text"]), entry["x_mm"], entry["y_mm"]))
                continue
            if entry["type"] == "image":
                if data["version"] < 14 or set(entry) != {"type", "x_mm", "y_mm", "data", "width_mm"}:
                    raise ClipboardError("Неверные поля изображения")
                region = ImageRegion(ImageData.decode(entry["data"]), entry["width_mm"])
                result.append(RegionFragment(region, entry["x_mm"], entry["y_mm"]))
                continue
            if entry["type"] == "plot":
                if data["version"] < 3 or set(entry) != {"type", "x_mm", "y_mm", "plot"}:
                    raise ClipboardError("Неверные поля графика")
                fields = entry["plot"]
                required = {"series", "width_mm", "height_mm", "title", "x_label", "y_label"}
                optional = set(PLOT_DISPLAY_FIELDS) if data["version"] >= 7 else set()
                if data["version"] >= 13:
                    optional.add("view_state")
                if not isinstance(fields, dict) or not required <= fields.keys() <= required | optional:
                    raise ClipboardError("Неверные параметры графика")
                series = read_series(fields["series"], allow_sampling=data["version"] >= 4,
                                     allow_variables=data["version"] >= 5, allow_curves=data["version"] >= 6,
                                     allow_style=data["version"] >= 7)
                settings = {key: model(**fields[key]) for key, model in PLOT_DISPLAY_FIELDS.items() if key in fields}
                if "view_state" in fields:
                    settings["view_state"] = PlotViewState.from_fields(fields["view_state"])
                region = PlotRegion(**{**fields, "series": series, **settings})
                result.append(RegionFragment(region, entry["x_mm"], entry["y_mm"]))
                continue
            required = {"type", "x_mm", "y_mm", "source", "draft", "result_unit"}
            optional = {"formatting", "cell_units"} if data["version"] >= 9 else {"formatting"}
            if data["version"] >= 10:
                optional.add("structured_solvers")
            if data["version"] >= 11:
                optional.add("vector_orientation")
            if data["version"] >= 12:
                optional.add("enabled")
            if not required <= entry.keys() <= required | optional:
                raise ClipboardError("Неверные поля области")
            if entry["type"] != "math":
                raise ClipboardError("Неподдерживаемый тип области")
            if not isinstance(entry["source"], str) or len(entry["source"]) > DEFAULT_LIMITS.max_expression_length:
                raise ClipboardError("Недопустимый исходник формулы")
            unit = entry["result_unit"]
            if unit is not None and (not isinstance(unit, str) or len(unit) > 1024):
                raise ClipboardError("Недопустимая настройка единицы результата")
            draft: Editable | None = None
            if entry["draft"] is not None:
                draft = decode_tree(json.dumps(entry["draft"], ensure_ascii=False, allow_nan=False).encode("utf-8"))
            formatting = DisplaySettings(**entry["formatting"]) if "formatting" in entry else None
            if formatting is not None and formatting.decimal_places > DEFAULT_LIMITS.max_precision:
                raise ClipboardError("Превышена точность представления в буфере")
            display = RegionDisplay(unit, formatting, cell_units=entry.get("cell_units", ()),
                                    vector_orientation=entry.get("vector_orientation", VectorOrientation.BY_SHAPE))
            layout = entry.get("structured_solvers", [])
            if not isinstance(layout, list) or len(layout) > DEFAULT_LIMITS.max_ast_nodes:
                raise ClipboardError("Недопустимый список структурных вызовов")
            region = MathRegion(entry["source"], display=display, draft=draft, structured_solvers=tuple(layout),
                                enabled=entry.get("enabled", True))
            _ = region.tree
            result.append(RegionFragment(region, entry["x_mm"], entry["y_mm"]))
        if data['version']==2 and not any(isinstance(f.content,TextRegion) for f in result):
            raise ClipboardError('Версия 2 требует текстовых областей')
        if data["version"] == 3 and not any(isinstance(f.content, PlotRegion) for f in result):
            raise ClipboardError("Версия 3 требует графических областей")
        if data["version"] == 4 and not any(isinstance(f.content, PlotRegion) and
                                           not isinstance(f.content.series, VectorSeries) for f in result):
            raise ClipboardError("Версия 4 требует графика с семплированием")
        if data["version"] == 5 and not any(isinstance(f.content, PlotRegion) and
                                           isinstance(f.content.series, VariableSeries) for f in result):
            raise ClipboardError("Версия 5 требует графика по именам переменных")
        if data["version"] == 6 and not any(isinstance(f.content, PlotRegion) and
                                           isinstance(f.content.series, CurveSeries) for f in result):
            raise ClipboardError("Версия 6 требует графика со списком кривых")
        if data["version"] == 7 and not any(isinstance(f.content, PlotRegion) and
                                           f.content.has_display_settings for f in result):
            raise ClipboardError("Версия 7 требует сохранённых настроек отображения графика")
        if min(r.x_mm for r in result) != 0 or min(r.y_mm for r in result) != 0:
            raise ClipboardError("Буфер должен иметь общую относительную опорную точку (0, 0)")
        return tuple(result)
    except ClipboardError:
        raise
    except (UnicodeError, ValueError, TypeError, OverflowError, RecursionError, EngineError) as error:
        raise ClipboardError("Повреждённый буфер областей") from error


def instantiate_regions(fragments: tuple[RegionFragment, ...], anchor: Position, grid: GridSettings,
                        *, bypass_snap: bool = False) -> tuple[Region, ...]:
    def copied(region, position):
        identifier = str(uuid4())
        if isinstance(region, PlotRegion) and not isinstance(region.series, CurveSeries) and region.view_state.pin:
            pin = replace(region.view_state.pin, curve_id=identifier)
            region = replace(region, view_state=replace(region.view_state, pin=pin))
        return replace(region, id=identifier, position=position)

    try:
        positions = translate_points(tuple((f.x_mm, f.y_mm) for f in fragments), anchor.x_mm, anchor.y_mm,
                                     grid, bypass_snap=bypass_snap)
        return tuple(copied(f.content, position) for f, position in zip(fragments, positions))
    except ValueError as error:
        raise ClipboardError(str(error)) from error


def expression_from_regions(payload: bytes) -> ClipboardData:
    """Explicit bridge: one validated region contributes content, never document data."""
    regions = decode_regions(payload)
    if len(regions) != 1:
        raise ClipboardError("Буфер содержит несколько областей. Завершите редактирование для их вставки на лист.")
    if isinstance(regions[0].content,TextRegion):
        raise ClipboardError('Текстовую область нельзя вставить внутрь формулы. Завершите редактирование.')
    if isinstance(regions[0].content, PlotRegion):
        raise ClipboardError("График можно вставить только на лист. Завершите редактирование формулы.")
    if isinstance(regions[0].content, ImageRegion):
        raise ClipboardError("Изображение можно вставить только на лист. Завершите редактирование формулы.")
    tree = regions[0].content.tree
    return ClipboardData(plain_expression(tree), encode_tree(tree))

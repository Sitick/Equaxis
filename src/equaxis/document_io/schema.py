"""Validation and model conversion for the supported FILE_FORMAT.md schemas."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TypeVar

from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.matrix_display import VectorOrientation
from equaxis.engine.settings import CalculationSettings, ComputationMode, DisplaySettings
from equaxis.math_editor.draft_codec import MAX_DRAFT_BYTES
from equaxis.worksheet import (
    GridSettings, MathRegion, PageMargins, PageSettings, Position, RegionDisplay,
    TextFormat, TextParagraph, TextRegion, TextRun, TextStyle, Worksheet,
)
from equaxis.worksheet.order import validate_row_height
from equaxis.worksheet.image import ImageData, ImageRegion, MAX_DOCUMENT_IMAGE_PIXELS, MAX_IMAGE_SIZE_MM
from equaxis.worksheet.model import Region
from equaxis.worksheet.plot import (
    MAX_PLOT_LABEL_LENGTH, MAX_PLOT_POINTS, MAX_PLOT_SIZE_MM, MIN_PLOT_HEIGHT_MM, MIN_PLOT_WIDTH_MM,
    MAX_CURVES, LINE_STYLES, MARKERS, PLOT_DISPLAY_FIELDS, CurveSeries, CurveStyle, FunctionSeries,
    ParametricSeries, PlotAppearance, PlotAxisSettings, PlotCurve, PlotPin, PlotRegion, PlotSeries, PlotViewRange, PlotViewState,
    SamplingRange, VariableSeries, VectorSeries, migrate_vector_series, named_curves,
)
from equaxis.worksheet.pages import MAX_PAPER_MM, MIN_PAPER_MM, PAPER_SIZES
from equaxis.worksheet.settings import MAX_COORDINATE_MM, finite_number, validate_region_id
from equaxis.worksheet.text import (
    MAX_PARAGRAPHS, MAX_RUNS, MAX_TEXT_CHARACTERS, MAX_TEXT_WIDTH_MM, MIN_TEXT_WIDTH_MM, check_color,
)

from ._yaml import Node, field_path
from .errors import DocumentErrorCode as Code
from .limits import MAX_REGIONS, MAX_RESULT_UNIT_LENGTH


_T = TypeVar("_T")
_MISSING = object()
SCHEMA_VERSION = 22

# Schema defaults are fixed even if the application changes its defaults.
_DISPLAY = DisplaySettings(6, True, ".", "auto", False, "derived", False)
_TEXT_STYLE = TextStyle("Sans Serif", 12, False, False, False, False, "auto")
_TEXT_FORMAT = TextFormat(None, None, None, None, None, None, None)
_POSITION = Position(0, 0)
_MARGINS = PageMargins(15, 15, 15, 15)
_PAGES = PageSettings("A4", 210, 297, "portrait", _MARGINS, _POSITION)
_CALCULATION = CalculationSettings(15, 10_000)
_GRID = GridSettings(step_mm=5)
_REGION_DISPLAY = RegionDisplay(formatting=_DISPLAY, inherit=True)


@dataclass(frozen=True, slots=True)
class _Field:
    node: Node
    path: str
    code: Code = Code.INVALID_SCHEMA

    def error(self, message: str, code: Code | None = None):
        return self.node.error(code or self.code, message, self.path)

    def read(self, *types: type[_T]) -> _T:
        if type(self.node.value) not in types:
            names = ", ".join(t.__name__ for t in types)
            raise self.error(f"Ожидался тип {names}")
        return self.node.value

    def checked(self, function: Callable[..., _T], *args, **kwargs) -> _T:
        try:
            return function(*args, **kwargs)
        except ValueError as error:
            raise self.error(str(error)) from error

    def mapping(self, allowed, *, required=()) -> dict[str, Node]:
        data = self.read(dict)
        for key in data:
            if key not in allowed:
                raise data[key].error(self.code, "Неизвестное поле", field_path(self.path, key))
        for key in required:
            if key not in data:
                raise self.node.error(self.code, "Отсутствует обязательное поле", field_path(self.path, key))
        return data

    def member(self, data: dict[str, Node], key: str, reader: Callable[["_Field"], _T],
               default: _T = _MISSING, *, code: Code | None = None) -> _T:
        node = data.get(key)
        if node is None:
            if default is _MISSING:
                raise self.node.error(code or self.code, "Отсутствует обязательное поле", field_path(self.path, key))
            return default
        return reader(_Field(node, field_path(self.path, key), code or self.code))

    def sequence(self) -> list[Node]:
        data = self.read(list)
        if not data:
            raise self.error("Последовательность должна содержать хотя бы один элемент")
        return data

    def element(self, index: int, node: Node) -> "_Field":
        return _Field(node, f"{self.path}[{index}]", self.code)


def _integer(field: _Field) -> int:
    return field.read(int)


def _int_range(low: int, high: int):
    def read(field: _Field) -> int:
        value = _integer(field)
        if not low <= value <= high:
            raise field.error(f"Допустимый диапазон {low}–{high}")
        return value
    return read


def _boolean(field: _Field) -> bool:
    return field.read(bool)


def _string(field: _Field) -> str:
    return field.read(str)


def _number(field: _Field) -> int | float:
    value = field.read(int, float)
    field.checked(finite_number, value, field.path)
    return value


def _number_range(low: float, high: float):
    def read(field: _Field) -> float:
        value = _number(field)
        if not low <= value <= high:
            raise field.error(f"Допустимый диапазон {low:g}–{high:g}")
        return value
    return read


def _choice(*choices: str):
    def read(field: _Field) -> str:
        value = _string(field)
        if value not in choices:
            raise field.error(f"Допустимые значения: {', '.join(choices)}")
        return value
    return read


def _nullable(reader):
    def read(field: _Field):
        return None if field.node.value is None else reader(field)
    return read


def _length(field: _Field, maximum: int, *, minimum: int = 0) -> str:
    value = _string(field)
    if not minimum <= len(value) <= maximum:
        raise field.error(f"Допустимая длина строки {minimum}–{maximum}")
    return value


def _overrides(field: _Field, readers: dict, model: _T) -> _T:
    data = field.mapping(readers)
    if not data:
        return model
    overrides = {key: field.member(data, key, readers[key]) for key in data}
    return field.checked(replace, model, **overrides)


_coordinate = _number_range(-MAX_COORDINATE_MM, MAX_COORDINATE_MM)


def _position(field: _Field) -> Position:
    return _overrides(field, {"x_mm": _coordinate, "y_mm": _coordinate}, _POSITION)


def _profile(field: _Field) -> DisplaySettings:
    return _overrides(field, _PROFILE_FIELDS, _DISPLAY)


_PROFILE_FIELDS = {
    "decimal_places": _int_range(0, DEFAULT_LIMITS.max_precision),
    "trim_zeros": _boolean,
    "decimal_separator": _choice(".", ","),
    "number_format": _choice("auto", "fixed", "scientific", "engineering", "fraction"),
    "compact_complex": _boolean,
    "unit_mode": _choice("base", "derived"),
    "auto_prefixes": _boolean,
}


def _cell_units(field: _Field) -> tuple:
    entries = []
    for index, node in enumerate(field.read(list)):
        entry = field.element(index, node)
        data = entry.mapping(("row", "col", "unit"), required=("row", "col", "unit"))
        entries.append((entry.member(data, "row", _integer), entry.member(data, "col", _integer),
                        entry.member(data, "unit", _string)))
    return tuple(entries)


def _result_display(field: _Field, version: int) -> RegionDisplay:
    keys = ("result_unit", "formatting", "inherit")
    if version >= 17:
        keys += ("cell_units",)
    if version >= 19:
        keys += ("vector_orientation",)
    data = field.mapping(keys)
    unit = field.member(data, "result_unit", _nullable(lambda item: _length(item, MAX_RESULT_UNIT_LENGTH, minimum=1)), None)
    profile = field.member(data, "formatting", _profile, _DISPLAY)
    inherit = field.member(data, "inherit", _boolean, True)
    cell_units = field.member(data, "cell_units", _cell_units, ())
    orientation = field.member(data, "vector_orientation", _choice(*VectorOrientation), VectorOrientation.BY_SHAPE)
    return field.checked(RegionDisplay, unit, profile, inherit=inherit, cell_units=cell_units,
                         vector_orientation=orientation)


def _text_style(field: _Field) -> TextStyle:
    return _overrides(field, _STYLE_FIELDS, _TEXT_STYLE)


def _run_style(field: _Field) -> TextFormat:
    return _overrides(field, _RUN_STYLE_FIELDS, _TEXT_FORMAT)


def _color(field: _Field, *, automatic: bool = True) -> str:
    value = _string(field)
    field.checked(check_color, value, automatic=automatic)
    return value


def _font_family(field: _Field) -> str:
    value = _length(field, 128, minimum=1)
    field.checked(TextFormat, family=value)
    return value


_STYLE_FIELDS = {
    "family": _font_family,
    "size_pt": _number_range(1, 288),
    "bold": _boolean,
    "italic": _boolean,
    "underline": _boolean,
    "strike": _boolean,
    "color": _color,
}
_RUN_STYLE_FIELDS = {key: _nullable(reader) for key, reader in _STYLE_FIELDS.items()}


def _math(field: _Field, data: dict[str, Node], identifier: str, position: Position, version: int) -> MathRegion:
    if ("source" in data) == ("draft" in data):
        raise field.error("Требуется ровно одно поле source или draft")
    display = field.member(data, "display", lambda item: _result_display(item, version), _REGION_DISPLAY,
                           code=Code.INVALID_SETTINGS)
    layout = _Field(data["structured_solvers"], f"{field.path}.structured_solvers") if "structured_solvers" in data else field
    indices = field.member(data, "structured_solvers", _structured_solvers, ())
    enabled = field.member(data, "enabled", _boolean, True)
    if "source" in data:
        source = field.member(data, "source", lambda item: _length(item, DEFAULT_LIMITS.max_expression_length))
        return layout.checked(MathRegion, source, position, display, identifier, structured_solvers=indices, enabled=enabled)
    draft = _Field(data["draft"], f"{field.path}.draft", Code.INVALID_DRAFT)
    source = _length(draft, MAX_DRAFT_BYTES)
    region = draft.checked(MathRegion.from_draft_source, source, position=position, display=display, id=identifier,
                           enabled=enabled)
    return layout.checked(replace, region, structured_solvers=indices) if indices else region


def _structured_solvers(field: _Field) -> tuple[int, ...]:
    entries = field.read(list)
    if len(entries) > DEFAULT_LIMITS.max_ast_nodes:
        raise field.error("Превышено число структурных вызовов", Code.RESOURCE_LIMIT)
    return tuple(_integer(field.element(index, node)) for index, node in enumerate(entries))


def _text(field: _Field, data: dict[str, Node], identifier: str, position: Position) -> TextRegion:
    paragraphs = field.member(data, "paragraphs", _paragraphs)
    width = field.member(data, "width_mm", _number_range(MIN_TEXT_WIDTH_MM, MAX_TEXT_WIDTH_MM), 120)
    style = field.member(data, "style", _text_style, _TEXT_STYLE)
    background = field.member(data, "background", _nullable(lambda item: _color(item, automatic=False)), None)
    return field.checked(TextRegion, paragraphs, position, width, style, background, identifier)


def _paragraphs(field: _Field) -> tuple[TextParagraph, ...]:
    paragraphs = field.sequence()
    if len(paragraphs) > MAX_PARAGRAPHS:
        raise field.error("Превышено число абзацев", Code.RESOURCE_LIMIT)
    run_budget = MAX_RUNS
    char_budget = MAX_TEXT_CHARACTERS - (len(paragraphs) - 1)
    result = []
    for index, node in enumerate(paragraphs):
        paragraph = field.element(index, node)
        data = paragraph.mapping(("runs", "alignment", "list_kind", "indent", "list_id"), required=("runs",))
        runs = _Field(data["runs"], f"{paragraph.path}.runs")
        children = runs.sequence()
        run_budget -= len(children)
        if run_budget < 0:
            raise runs.error("Превышено число фрагментов текстовой области", Code.RESOURCE_LIMIT)
        paragraph_runs = []
        for run_index, run_node in enumerate(children):
            run = runs.element(run_index, run_node)
            members = run.mapping(("text", "style"), required=("text",))
            text_field = _Field(members["text"], f"{run.path}.text")
            text = _string(text_field)
            char_budget -= len(text)
            if char_budget < 0:
                raise text_field.error("Превышен объём текстовой области", Code.RESOURCE_LIMIT)
            style = run.member(members, "style", _run_style, _TEXT_FORMAT)
            paragraph_runs.append(text_field.checked(TextRun, text, style))
        if len(paragraph_runs) > 1 and not any(run.text for run in paragraph_runs):
            raise runs.error("Пустой абзац должен содержать один пустой фрагмент")
        alignment = paragraph.member(data, "alignment", _choice("left", "center", "right", "justify"), "left")
        kind = paragraph.member(data, "list_kind", _nullable(_choice("bullet", "number")), None)
        indent = paragraph.member(data, "indent", _int_range(0, 8), 0)
        list_id = paragraph.member(data, "list_id", _nullable(_int_range(0, MAX_PARAGRAPHS - 1)), None)
        result.append(TextParagraph(tuple(paragraph_runs), alignment, kind, indent, list_id))
    return tuple(result)


_COMMON_FIELDS = ("type", "id", "position")
_REGION_FIELDS = {
    "math": (*_COMMON_FIELDS, "source", "draft", "display"),
    "text": (*_COMMON_FIELDS, "paragraphs", "width_mm", "style", "background"),
    "plot": (*_COMMON_FIELDS, "series", "width_mm", "height_mm", "title", "x_label", "y_label"),
    "image": (*_COMMON_FIELDS, "data", "width_mm"),
}


def _plot_source(field: _Field) -> str:
    return _length(field, DEFAULT_LIMITS.max_expression_length)


def _sampling(field: _Field) -> SamplingRange:
    keys = ("parameter", "start", "stop", "count")
    data = field.mapping(keys, required=keys)
    return SamplingRange(
        *(field.member(data, key, _plot_source) for key in keys[:3]),
        field.member(data, "count", _int_range(2, MAX_PLOT_POINTS)),
    )


def _series(field: _Field, version: int) -> PlotSeries:
    axes = ("x_source", "y_source")
    data = field.read(dict)
    if version >= 5 and "curves" in data:
        keys = ("curves", "x_unit", "y_unit", "legend")
        data = field.mapping(keys, required=("curves",))
        def curves(source):
            entries = source.sequence()
            if not 1 <= len(entries) <= MAX_CURVES:
                raise source.error("Недопустимое число кривых")
            result = []
            for index, value in enumerate(entries):
                entry = source.element(index, value)
                required = ("id", "x_variable", "y_variable")
                keys = (*required, "label", "style") if version >= 6 else (*required, "label")
                fields = entry.mapping(keys, required=required)
                label = entry.member(fields, "label", lambda item: _length(item, MAX_PLOT_LABEL_LENGTH), "")
                style = entry.member(fields, "style", _curve_style, CurveStyle())
                result.append(entry.checked(PlotCurve, entry.member(fields, "x_variable", _plot_source),
                                            entry.member(fields, "y_variable", _plot_source),
                                            entry.member(fields, "id", _string), label, style))
            return tuple(result)
        return field.checked(CurveSeries, field.member(data, "curves", curves),
                             field.member(data, "x_unit", _nullable(_plot_source), None),
                             field.member(data, "y_unit", _nullable(_plot_source), None),
                             field.member(data, "legend", _boolean, True))
    if version >= 4 and ("x_variable" in data or "y_variable" in data):
        variables = ("x_variable", "y_variable")
        field.mapping(variables, required=variables)
        return field.checked(VariableSeries, *(field.member(data, key, _plot_source) for key in variables))
    if version == 2 or "mode" not in data:
        field.mapping(axes, required=axes)
        series = VectorSeries(*(field.member(data, key, _plot_source) for key in axes))
        return migrate_vector_series(series)
    mode = field.member(data, "mode", _choice("function", "parametric"))
    sources = ("expression",) if mode == "function" else axes
    keys = ("mode", "sampling", *sources)
    field.mapping(keys, required=keys)
    sampling = field.member(data, "sampling", _sampling)
    if mode == "function":
        return FunctionSeries(field.member(data, "expression", _plot_source), sampling)
    return ParametricSeries(*(field.member(data, key, _plot_source) for key in axes), sampling)


def _curve_style(field: _Field) -> CurveStyle:
    return _overrides(field, {
        "color": _nullable(_string), "width": _number, "line": _choice(*LINE_STYLES),
        "marker": _choice(*MARKERS), "marker_size": _number,
    }, CurveStyle())


def _plot_axis(field: _Field) -> PlotAxisSettings:
    return _overrides(field, {"scale": _choice("linear", "log"),
                             "minimum": _nullable(_number), "maximum": _nullable(_number)}, PlotAxisSettings())


def _plot_appearance(field: _Field) -> PlotAppearance:
    return _overrides(field, {
        "antialias": _nullable(_boolean), "major_grid": _boolean, "minor_grid": _boolean,
        "major_intensity": _int_range(0, 255), "minor_intensity": _int_range(0, 255),
    }, PlotAppearance())


def _plot_view_state(field: _Field) -> PlotViewState:
    def bounds(item):
        if isinstance(item.node.value, str):
            return _choice("auto")(item)
        data = item.mapping(("minimum", "maximum", "unit"), required=("minimum", "maximum"))
        return item.checked(PlotViewRange, item.member(data, "minimum", _number),
                            item.member(data, "maximum", _number),
                            item.member(data, "unit", _string, ""))

    def pin(item):
        data = item.mapping(("curve_id", "x", "unit"), required=("curve_id", "x"))
        return item.checked(PlotPin, item.member(data, "curve_id", _string), item.member(data, "x", _number),
                            item.member(data, "unit", _string, ""))

    return _overrides(field, {"x": bounds, "y": bounds, "pin": pin}, PlotViewState())


def _plot(field: _Field, data: dict[str, Node], identifier: str, position: Position, version: int) -> PlotRegion:
    series = field.member(data, "series", lambda member: _series(member, version))
    if version >= 4 and isinstance(series, VariableSeries):
        series = named_curves(series, identifier)
    width = field.member(data, "width_mm", _number_range(MIN_PLOT_WIDTH_MM, MAX_PLOT_SIZE_MM), 120)
    height = field.member(data, "height_mm", _number_range(MIN_PLOT_HEIGHT_MM, MAX_PLOT_SIZE_MM), 80)
    labels = {key: field.member(data, key, lambda label: _length(label, MAX_PLOT_LABEL_LENGTH), "")
              for key in ("title", "x_label", "y_label")}
    return field.checked(PlotRegion, series, position, width, height, **labels, id=identifier,
                         x_axis=field.member(data, "x_axis", _plot_axis, PlotAxisSettings()),
                         y_axis=field.member(data, "y_axis", _plot_axis, PlotAxisSettings()),
                         appearance=field.member(data, "appearance", _plot_appearance, PlotAppearance()),
                         view_state=field.member(data, "view_state", _plot_view_state, PlotViewState()))


def _regions(field: _Field, version: int) -> tuple[Region, ...]:
    result = []
    identifiers = set()
    image_pixels = 0
    entries = field.read(list)
    if len(entries) > MAX_REGIONS:
        raise field.error("Превышено число областей", Code.RESOURCE_LIMIT)
    for index, node in enumerate(entries):
        region = field.element(index, node)
        data = region.read(dict)
        types = ("math", "text", "plot") if version >= 2 else ("math", "text")
        if version >= 22:
            types = (*types, "image")
        kind = region.member(data, "type", _choice(*types))
        keys = _REGION_FIELDS[kind]
        if kind == "plot" and version >= 6:
            keys = (*keys, *PLOT_DISPLAY_FIELDS)
        if kind == "plot" and version >= 21:
            keys = (*keys, "view_state")
        if kind == "math" and version >= 18:
            keys = (*keys, "structured_solvers")
        if kind == "math" and version >= 20:
            keys = (*keys, "enabled")
        region.mapping(keys, required=_COMMON_FIELDS)
        identifier = region.member(data, "id", _string)
        id_field = _Field(data["id"], f"{region.path}.id")
        id_field.checked(validate_region_id, identifier)
        if identifier in identifiers:
            raise id_field.error("Повторяющийся идентификатор области", Code.DUPLICATE_ID)
        identifiers.add(identifier)
        position = region.member(data, "position", _position)
        if kind == "plot":
            result.append(_plot(region, data, identifier, position, version))
        elif kind == "math":
            result.append(_math(region, data, identifier, position, version))
        elif kind == "text":
            result.append(_text(region, data, identifier, position))
        else:
            image = region.member(data, "data", lambda item: item.checked(ImageData.decode, _string(item)))
            image_pixels += image.width * image.height
            if image_pixels > MAX_DOCUMENT_IMAGE_PIXELS:
                raise region.error("Суммарное разрешение изображений в листе превышает 48 Мп", Code.RESOURCE_LIMIT)
            width = region.member(data, "width_mm", _number_range(0, MAX_IMAGE_SIZE_MM))
            result.append(region.checked(ImageRegion, image, width, position, identifier))
    return tuple(result)


def _calculation(field: _Field, version: int) -> CalculationSettings:
    readers = {
        "precision": _int_range(1, DEFAULT_LIMITS.max_precision),
        "max_vector_elements": _int_range(1, 100_000),
    }
    if version >= 7:
        readers["mode"] = _choice(*(mode.value for mode in ComputationMode))
    if version >= 9:
        readers["formula_budget_multiplier"] = _integer
        readers["document_budget_multiplier"] = _integer
    return _overrides(field, readers, _CALCULATION)


def _grid(field: _Field) -> GridSettings:
    data = field.mapping(("step_mm",))
    return field.member(data, "step_mm", lambda step: step.checked(replace, _GRID, step_mm=_number(step)), _GRID)


def _row_height(field: _Field) -> float:
    height = _number(field)
    field.checked(validate_row_height, height)
    return height


def _margin(field: _Field) -> float:
    value = _number(field)
    if value < 0:
        raise field.error("Поле страницы должно быть неотрицательным")
    return value


def _margins(field: _Field) -> PageMargins:
    return _overrides(field, dict.fromkeys(("left", "top", "right", "bottom"), _margin), _MARGINS)


def _pages(field: _Field) -> PageSettings:
    return _overrides(field, {
        "paper": _choice(*PAPER_SIZES, "custom"),
        "width_mm": _number_range(MIN_PAPER_MM, MAX_PAPER_MM),
        "height_mm": _number_range(MIN_PAPER_MM, MAX_PAPER_MM),
        "orientation": _choice("portrait", "landscape"),
        "margins": _margins,
        "origin": _position,
    }, _PAGES)


@dataclass(frozen=True, slots=True)
class WorksheetData:
    """Validated inputs for constructing a new independent worksheet."""

    regions: tuple[Region, ...]
    title: str
    calculation: CalculationSettings = _CALCULATION
    row_height_mm: float = 5
    display: DisplaySettings = _DISPLAY
    text_defaults: TextStyle = _TEXT_STYLE
    grid: GridSettings = _GRID
    pages: PageSettings = _PAGES


_SETTINGS = {
    "row_height_mm": _row_height,
    "display": _profile,
    "text_defaults": _text_style,
    "grid": _grid,
    "pages": _pages,
}


def _settings(field: _Field, version: int) -> dict:
    readers = {**_SETTINGS, "calculation": lambda calculation: _calculation(calculation, version)}
    data = field.mapping(readers)
    return {key: field.member(data, key, readers[key]) for key in data}


def _read_worksheet(root: _Field, version: int) -> WorksheetData:
    data = root.mapping(("version", "title", "settings", "regions"), required=("regions",))
    title = root.member(data, "title", _string, "Без названия")
    settings = root.member(data, "settings", lambda field: _settings(field, version), {}, code=Code.INVALID_SETTINGS)
    return WorksheetData(root.member(data, "regions", lambda field: _regions(field, version)), title, **settings)


def validate_schema(document: Node) -> WorksheetData:
    root = _Field(document, "$")
    data = root.read(dict)
    version = root.member(data, "version", _integer)
    if version not in range(1, SCHEMA_VERSION + 1):
        raise data["version"].error(Code.UNSUPPORTED_VERSION, "Неподдерживаемая версия схемы Equaxis", "$.version")
    return _read_worksheet(root, version)


def restore_worksheet(data: WorksheetData) -> Worksheet:
    return Worksheet(
        regions=data.regions, grid=data.grid, title=data.title, calculation=data.calculation,
        row_height_mm=data.row_height_mm, display=data.display, text_defaults=data.text_defaults,
        pages=data.pages,
    )

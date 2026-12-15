"""Deterministic serialization of the persistent worksheet fields."""

from collections.abc import Iterator
from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO
from math import isfinite
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.events import (
    DocumentEndEvent, DocumentStartEvent, MappingEndEvent, MappingStartEvent, ScalarEvent,
    SequenceEndEvent, SequenceStartEvent, StreamEndEvent, StreamStartEvent,
)
from ruamel.yaml.tag import Tag

from equaxis.engine.matrix_display import VectorOrientation
from equaxis.worksheet import MathRegion, TextRegion, Worksheet
from equaxis.worksheet.model import Region
from equaxis.worksheet.image import ImageRegion
from equaxis.worksheet.plot import PlotRegion, PlotViewState, VariableSeries, VectorSeries, migrate_vector_series, named_curves, plot_fields

from ._yaml import Node, field_path
from .atomic import atomic_write
from .errors import DocumentError, DocumentErrorCode as Code
from .limits import MAX_FILE_BYTES, MAX_REGIONS, MAX_YAML_DEPTH, MAX_YAML_NODES
from .loader import _check_worker_request, _file_too_large, file_revision
from .revision import FileRevision
from .schema import _DISPLAY, _REGION_DISPLAY, _TEXT_STYLE, restore_worksheet, validate_schema


_TAGS = {kind: Tag(suffix=f"tag:yaml.org,2002:{kind}") for kind in ("str", "null", "bool", "int", "float", "map", "seq")}


class _Output(BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > MAX_FILE_BYTES:
            raise _file_too_large()
        return super().write(data)


def _region_fields(region: Region) -> dict:
    data = {"id": region.id, "type": region.kind, "position": asdict(region.position)}
    if isinstance(region, MathRegion):
        data.update({"source": region.source} if region.draft is None else {"draft": region.draft_source()})
        if not region.enabled:
            data["enabled"] = False
        if region.structured_solvers:
            data["structured_solvers"] = list(region.structured_solvers)
        if region.display != _REGION_DISPLAY:
            data["display"] = {"result_unit": region.display.result_unit, "inherit": region.display.inherit}
            if region.display.formatting != _DISPLAY:
                data["display"]["formatting"] = asdict(region.display.formatting)
            if region.display.cell_units:
                data["display"]["cell_units"] = [
                    {"row": row, "col": col, "unit": unit} for row, col, unit in region.display.cell_units
                ]
            if region.display.vector_orientation != VectorOrientation.BY_SHAPE:
                data["display"]["vector_orientation"] = region.display.vector_orientation.value
    elif isinstance(region, TextRegion):
        if region.width_mm != 120:
            data["width_mm"] = region.width_mm
        if region.background is not None:
            data["background"] = region.background
        if region.style != _TEXT_STYLE:
            data["style"] = asdict(region.style)
        data["paragraphs"] = [
            _paragraph_fields(paragraph) for paragraph in region.paragraphs
        ]
    elif isinstance(region, PlotRegion):
        data.update(plot_fields(region))
    elif isinstance(region, ImageRegion):
        data.update(width_mm=region.width_mm, data=region.image.encode())
    else:
        raise ValueError("Неподдерживаемый тип области")
    return data


def _paragraph_fields(paragraph) -> dict:
    data = {}
    if paragraph.alignment != "left":
        data["alignment"] = paragraph.alignment
    if paragraph.list_kind is not None:
        data["list_kind"] = paragraph.list_kind
    if paragraph.list_id is not None:
        data["list_id"] = paragraph.list_id
    if paragraph.indent:
        data["indent"] = paragraph.indent
    runs = []
    for run in paragraph.runs:
        fields = {"text": run.text}
        style = {key: value for key, value in asdict(run.style).items() if value is not None}
        if style:
            fields["style"] = style
        runs.append(fields)
    data["runs"] = runs
    return data


def _persistent_fields(worksheet: Worksheet) -> dict:
    if not isinstance(worksheet, Worksheet):
        raise DocumentError(Code.INVALID_MODEL, "Ожидался Worksheet")
    if len(worksheet.regions) > MAX_REGIONS:
        raise DocumentError(Code.RESOURCE_LIMIT, "Превышено число областей", path="$.regions")
    calculation = asdict(worksheet.calculation)
    mode = calculation.pop("mode")
    for field in ("formula_budget_multiplier", "document_budget_multiplier"):
        if calculation[field] == 1:
            del calculation[field]
    settings = {
        "calculation": calculation,
        "row_height_mm": worksheet.row_height_mm,
        "display": asdict(worksheet.display),
        "text_defaults": asdict(worksheet.text_defaults),
        "grid": {"step_mm": worksheet.grid.step_mm},
        "pages": asdict(worksheet.pages),
    }
    def regions():
        for index, region in enumerate(worksheet.regions):
            try:
                yield _region_fields(region)
            except (ValueError, RecursionError, AttributeError) as error:
                raise DocumentError(Code.INVALID_MODEL, str(error), path=f"$.regions[{index}]") from error
    if mode != "exact":
        calculation["mode"] = mode.value
    version = 18
    for region in worksheet.math_regions:
        if not region.enabled:
            version = 20
            break
        if region.display.vector_orientation != VectorOrientation.BY_SHAPE:
            version = 19
    if any(isinstance(region, PlotRegion) and region.view_state != PlotViewState() for region in worksheet.regions):
        version = 21
    if any(isinstance(region, ImageRegion) for region in worksheet.regions):
        version = 22
    return {"version": version, "title": worksheet.title, "settings": settings, "regions": regions()}


def _checked_projection(worksheet: Worksheet) -> Node:
    remaining = MAX_YAML_NODES
    string_bytes = 0

    def as_node(value, path: str, depth: int) -> Node:
        nonlocal remaining, string_bytes
        remaining -= 1
        if remaining < 0:
            raise DocumentError(Code.RESOURCE_LIMIT, "Превышено число узлов YAML", path=path)
        if isinstance(value, (dict, list, Iterator)) and depth >= MAX_YAML_DEPTH:
            raise DocumentError(Code.RESOURCE_LIMIT, "Превышена глубина YAML", path=path)
        if isinstance(value, dict):
            remaining -= len(value)  # Mapping keys are YAML nodes too.
            value = {key: as_node(child, field_path(path, key), depth + 1) for key, child in value.items()}
        elif isinstance(value, (list, Iterator)):
            value = [as_node(child, f"{path}[{index}]", depth + 1) for index, child in enumerate(value)]
        elif isinstance(value, str):
            if len(value) > MAX_FILE_BYTES - string_bytes:
                raise _file_too_large()
            try:
                string_bytes += len(value.encode("utf-8"))
            except UnicodeEncodeError as error:
                raise DocumentError(Code.INVALID_ENCODING, "Строка не представима в UTF-8", path=path) from error
            if string_bytes > MAX_FILE_BYTES:
                raise _file_too_large()
        elif type(value) is float and not isfinite(value):
            raise DocumentError(Code.INVALID_MODEL, "Число должно быть конечным", path=path)
        return Node(value)

    projection = as_node(_persistent_fields(worksheet), "$", 0)
    restored = restore_worksheet(validate_schema(projection))
    def migrated(region):
        if not isinstance(region, PlotRegion):
            return region
        series = migrate_vector_series(region.series) if isinstance(region.series, VectorSeries) else region.series
        if isinstance(series, VariableSeries):
            series = named_curves(series, region.id)
        return replace(region, series=series)
    regions = tuple(map(migrated, worksheet.regions))
    if restored != replace(worksheet, grid=restored.grid, regions=regions):
        raise DocumentError(Code.INVALID_MODEL, "Постоянное содержимое не представимо в файловой схеме без потерь")
    _check_worker_request(restored)
    return projection


def _yaml_events(node: Node):
    """Feed the existing emitter directly from the validated projection."""
    value = node.value
    if isinstance(value, dict):
        yield MappingStartEvent(None, _TAGS["map"], True, flow_style=False)
        for key, child in value.items():
            # Projection keys are fixed names from the file schema.
            yield ScalarEvent(None, _TAGS["str"], (True, True, True), key)
            yield from _yaml_events(child)
        yield MappingEndEvent()
    elif isinstance(value, list):
        yield SequenceStartEvent(None, _TAGS["seq"], True, flow_style=False)
        for child in value:
            yield from _yaml_events(child)
        yield SequenceEndEvent()
    elif isinstance(value, str):
        yield ScalarEvent(None, _TAGS["str"], (False, True, True), value, style='"')
    else:
        if value is None:
            kind, text = "null", "null"
        elif type(value) is bool:
            kind, text = "bool", "true" if value else "false"
        elif type(value) is int:
            kind, text = "int", str(value)
        elif type(value) is float:
            kind, text = "float", repr(value)
        else:
            raise ValueError("Неподдерживаемое скалярное значение YAML")
        yield ScalarEvent(None, _TAGS[kind], (True, False, True), text)


def _yaml_document(projection: Node):
    yield StreamStartEvent(encoding="utf-8")
    yield DocumentStartEvent()
    yield from _yaml_events(projection)
    yield DocumentEndEvent()
    yield StreamEndEvent()


def dump_bytes(worksheet: Worksheet) -> bytes:
    """Encode the persistent fields to UTF-8 without a BOM."""
    projection = _checked_projection(worksheet)
    yaml = YAML(typ="safe", pure=True)
    yaml.allow_unicode = True
    yaml.line_break = "\n"
    # Folding a double-quoted value is unnecessary and makes formulas harder to read.
    yaml.width = MAX_FILE_BYTES + 1
    try:
        with _Output() as stream:
            yaml.encoding = "utf-8"
            yaml.emit(_yaml_document(projection), stream)
            return stream.getvalue()
    except DocumentError:
        raise
    except (ValueError, YAMLError, OverflowError, TypeError) as error:
        raise DocumentError(Code.SERIALIZATION, str(error)) from error


def dump_text(worksheet: Worksheet) -> str:
    return dump_bytes(worksheet).decode("utf-8")


def save_file(worksheet: Worksheet, path: str | Path) -> None:
    """Atomically publish a validated worksheet at an explicit destination."""
    atomic_write(dump_bytes(worksheet), Path(path))


def save_file_versioned(worksheet: Worksheet, path: Path, expected: FileRevision | None, *,
                        overwrite_unverified: bool = False) -> FileRevision:
    """Check the previous revision immediately before replacing the destination."""
    def guard() -> None:
        current = file_revision(path)
        if current is None:
            if expected is None:
                return
        elif current.same_content(expected) or (
            overwrite_unverified and current.digest is None and current == expected
        ):
            return
        raise DocumentError(Code.FILE_CHANGED, "Файл изменён, заменён или удалён другой программой")

    data = dump_bytes(worksheet)
    atomic_write(data, path, before_replace=guard)
    try:
        # Match the saved bytes against the file, including intervening writers.
        revision = file_revision(path)
        if revision is None:
            raise DocumentError(Code.FILE_CHANGED, "Записанный файл уже удалён или перемещён")
        if revision.digest != sha256(data).hexdigest():
            raise DocumentError(Code.FILE_CHANGED, "Записанный файл уже изменён другой программой")
        return revision
    except DocumentError as error:
        error.committed = True
        raise

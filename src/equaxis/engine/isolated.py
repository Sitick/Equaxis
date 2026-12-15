"""Optional fresh-process evaluation using an internal JSON protocol."""

import json
import math
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from fractions import Fraction
from pathlib import Path

from .ast import AttachUnit, MatrixLiteral, Name, Span
from .diagnostics import Diagnostic, EngineError
from equaxis.units.definitions import MAX_UNIT_SOURCE_LENGTH, UnitKind, check_kind_dimension, normalize_unit_name
from equaxis.units.dimensions import Dimension, MAX_DIMENSION_DENOMINATOR, MAX_DIMENSION_NUMERATOR
from equaxis.units.parser import MAX_UNIT_DEPTH

from .formatting import _quantity_number_text, matrix_text
from .limits import DEFAULT_LIMITS, EvaluationLimits, check_source, calculation_limits, check_matrix_size
from .matrix_display import CellPositions, MAX_CELL_COORDINATE
from .presentation import NumericPresentation, QuantityMatrixCellPresentation, QuantityMatrixPresentation, QuantityPresentation, decode_number, decode_unit
from .serializer import serialize
from .series import SERIES_NOTICE
from .settings import CalculationSettings, DisplaySettings
from .symbolic_presentation import FORMAL_EXPRESSION_NOTICE, SymbolicPresentation, parse_symbolic_presentation
from .symbolic_transformations import TRANSFORMATION_NOTICE
from .vector_presentation import VECTOR_PREVIEW_EDGE, VectorPreview, decode_preview


MAX_ISOLATED_REPLY_BYTES = 512 * 1024
PROTOCOL_VERSION = 1
_CELL_TEXT = re.compile(r"[0-9ei+*/ .,-]+")
_NUMERATOR = re.compile(r"-?[0-9]+")
_DENOMINATOR = re.compile(r"[1-9][0-9]*")


class IsolatedStatus(StrEnum):
    VALUE = "value"
    DEFINITION = "definition"
    ERROR = "error"
    TIMEOUT = "timeout"
    FORMAT_ERROR = "format_error"


class PresentationKind(StrEnum):
    SYMBOLIC = "symbolic"
    UNDEFINED = "undefined"
    REAL = "real"
    COMPLEX = "complex"
    BOOLEAN = "boolean"
    FRACTION = "fraction"
    MATRIX = "matrix"
    QUANTITY = "quantity"
    QUANTITY_MATRIX = "quantity_matrix"
    VECTOR_PREVIEW = "vector_preview"


@dataclass(frozen=True)
class DefinitionIssue:
    line: int
    diagnostic: Diagnostic


@dataclass(frozen=True)
class MatrixCellPresentation:
    text: str
    kind: PresentationKind
    fraction: tuple[str, str] | None = None


@dataclass(frozen=True)
class MatrixPresentation:
    rows: int
    cols: int
    cells: tuple[MatrixCellPresentation, ...]


@dataclass(frozen=True)
class CatalogUnit:
    name: str
    dimension: Dimension
    kind: UnitKind
    scale: float | None = None


@dataclass(frozen=True)
class IsolatedResult:
    text: str | None = None
    diagnostic: Diagnostic | None = None
    status: IsolatedStatus = IsolatedStatus.VALUE
    kind: PresentationKind | None = None
    fraction: tuple[str, str] | None = None
    definition_issue: DefinitionIssue | None = None
    matrix: MatrixPresentation | None = None
    quantity: QuantityPresentation | None = None
    quantity_matrix: QuantityMatrixPresentation | None = None
    dimension: Dimension | None = None
    custom_units: tuple[CatalogUnit, ...] = ()
    active_unit: str | None = None
    unit_issue: Diagnostic | None = None
    request_id: int | None = None
    vector_preview: VectorPreview | None = None
    approximate: bool = False
    constant_id: str | None = None
    symbolic: SymbolicPresentation | None = None
    matrix_default_unit: str | None = None
    discarded_cell_units: CellPositions = ()

    @property
    def vector_shape(self) -> tuple[int, int] | None:
        if self.vector_preview is not None:
            return self.vector_preview.rows, self.vector_preview.cols
        matrix = self.matrix or self.quantity_matrix
        if self.symbolic is not None:
            expression = self.symbolic.expression
            if isinstance(expression, AttachUnit):
                expression = expression.operand
            if isinstance(expression, MatrixLiteral):
                matrix = expression
        if matrix is not None and min(matrix.rows, matrix.cols) == 1 < max(matrix.rows, matrix.cols):
            return matrix.rows, matrix.cols
        return None

    def matrix_cell_at(self, index: int) -> tuple[tuple[int, int], str] | None:
        """Return the document position and displayed unit of a visible cell."""
        quantity = self.vector_preview.quantity_sample if self.vector_preview is not None else self.quantity_matrix
        if quantity is not None:
            matrix = quantity
            if not 0 <= index < len(matrix.cells):
                return None
            unit = matrix.common_unit or matrix.cells[index].unit
            source = unit.source if unit is not None else ""
        elif self.symbolic is not None:
            expression = self.symbolic.expression
            common = expression.unit.source if isinstance(expression, AttachUnit) else ""
            matrix = expression.operand if common else expression
            if not isinstance(matrix, MatrixLiteral) or not 0 <= index < len(matrix.elements):
                return None
            cell = matrix.elements[index]
            source = common or (cell.unit.source if isinstance(cell, AttachUnit) else "")
        else:
            return None
        cols = matrix.cols
        if (preview := self.vector_preview) is not None:
            cols = preview.cols
            if index >= VECTOR_PREVIEW_EDGE:
                index += preview.rows * cols - 2 * VECTOR_PREVIEW_EDGE
        return divmod(index, cols), source

    @property
    def symbolic_notice(self) -> str:
        if self.symbolic is not None and self.symbolic.has_dimensional_coordinates:
            return "Свободная размерная переменная показана как отношение к единице. Для переноса скопируйте исходную формулу."
        if self.symbolic is not None and self.symbolic.taylor:
            return SERIES_NOTICE
        if self.symbolic is not None and self.symbolic.transformed:
            return TRANSFORMATION_NOTICE
        return (FORMAL_EXPRESSION_NOTICE if self.symbolic is not None
                and (self.symbolic.has_free_symbols or self.symbolic.formal) else "")

    @property
    def missing_elements_text(self) -> str:
        if self.vector_preview is not None:
            count = self.vector_preview.undefined_count
            size = self.vector_preview.rows * self.vector_preview.cols
        elif self.matrix is not None:
            size = len(self.matrix.cells)
            count = sum(cell.kind == PresentationKind.UNDEFINED for cell in self.matrix.cells)
        elif self.quantity_matrix is not None:
            size = len(self.quantity_matrix.cells)
            count = sum(cell.number.undefined for cell in self.quantity_matrix.cells)
        elif self.symbolic is not None:
            expression = self.symbolic.expression
            if isinstance(expression, AttachUnit):
                expression = expression.operand
            if not isinstance(expression, MatrixLiteral):
                return ""
            cells = expression.elements
            size = len(cells)
            count = sum((cell.operand if isinstance(cell, AttachUnit) else cell) == Name("undefined") for cell in cells)
        else:
            return ""
        return f"Элементов: {size}\nНе определено: {count}" if count else ""


@dataclass(frozen=True)
class IsolatedRequest:
    source: str
    definitions: str = ""
    settings: CalculationSettings = CalculationSettings()
    limits: EvaluationLimits = DEFAULT_LIMITS
    catalog_only: bool = False

    def encode(
        self, display: DisplaySettings, *, unit: str | None = None, request_id: int | None = None,
    ) -> bytes:
        return _message({
            "operation": "evaluate", **asdict(self), "display": asdict(display), "unit": unit, "request_id": request_id,
        })


def _message(fields: dict) -> bytes:
    return (json.dumps({"version": PROTOCOL_VERSION, **fields}, separators=(",", ":")) + "\n").encode("utf-8")


def encode_isolated_result(result: IsolatedResult) -> bytes:
    return _message(_isolated_result_fields(result))


def _isolated_result_fields(result: IsolatedResult) -> dict:
    preview = result.vector_preview
    reply = asdict(replace(result, quantity=None, quantity_matrix=None, dimension=None, custom_units=(), symbolic=None,
                           vector_preview=replace(preview, quantity_sample=None) if preview is not None else None))
    del reply["symbolic"]
    if result.matrix_default_unit is None:
        del reply["matrix_default_unit"]
    if not result.discarded_cell_units or result.status != IsolatedStatus.VALUE:
        del reply["discarded_cell_units"]
    if result.symbolic is not None and result.symbolic.transformed:
        reply["transformed"] = True
    if result.symbolic is not None and result.symbolic.formal:
        reply["formal"] = True
    if result.symbolic is not None and result.symbolic.infinity:
        reply["infinity"] = result.symbolic.infinity
    if result.symbolic is not None and result.symbolic.taylor:
        reply["taylor"] = True
        if (remainder := result.symbolic.remainder) is not None:
            reply["series_remainder"] = [remainder.variable, serialize(remainder.center), remainder.order]
    if not result.approximate:
        del reply["approximate"]
    if result.constant_id is None:
        del reply["constant_id"]
    if result.dimension is not None:
        reply["dimension"] = _encode_dimension(result.dimension)
    if result.custom_units:
        reply["custom_units"] = [[entry.name, _encode_dimension(entry.dimension), entry.kind, entry.scale]
                                 if entry.scale is not None else [entry.name, _encode_dimension(entry.dimension), entry.kind]
                                 for entry in result.custom_units]
    if (quantity := result.quantity) is not None:
        reply["quantity"] = [
            quantity.number.encode(), quantity.unit.encode() if quantity.unit is not None else None, quantity.kind,
        ]
    if (matrix := result.quantity_matrix) is not None:
        reply["quantity_matrix"] = _encode_quantity_matrix(matrix)
    if preview is not None:
        encoded_preview = reply["vector_preview"]
        encoded_preview["unit"] = preview.unit.encode() if preview.unit else None
        if preview.matrix_sample is None:
            del encoded_preview["matrix_sample"]
        if not preview.undefined_count:
            del encoded_preview["undefined_count"]
        if preview.quantity_sample is not None:
            encoded_preview["quantity_sample"] = _encode_quantity_matrix(preview.quantity_sample)
        else:
            del encoded_preview["quantity_sample"]
    return reply


def _encode_quantity_matrix(matrix: QuantityMatrixPresentation) -> dict:
    return {
        "rows": matrix.rows, "cols": matrix.cols,
        "cells": [[cell.number.encode(), cell.unit.encode() if cell.unit is not None else None]
                  for cell in matrix.cells],
        "common_unit": matrix.common_unit.encode() if matrix.common_unit is not None else None,
    }


def format_request(
    display: DisplaySettings, *, unit: str | None = None, request_id: int | None = None,
) -> bytes:
    return _message({"operation": "format", "display": asdict(display), "unit": unit, "request_id": request_id})


def _encode_dimension(dimension: Dimension) -> list[tuple[int, int]]:
    return [(exponent.numerator, exponent.denominator) for exponent in dimension.exponents]


def _decode_dimension(data: object) -> Dimension:
    if not isinstance(data, list) or len(data) != 7:
        raise ValueError("Invalid display dimension")
    exponents = []
    for pair in data:
        if (
            not isinstance(pair, list) or len(pair) != 2 or any(type(number) is not int for number in pair)
            or abs(pair[0]) > MAX_DIMENSION_NUMERATOR or not 1 <= pair[1] <= MAX_DIMENSION_DENOMINATOR
        ):
            raise ValueError("Invalid display dimension exponent")
        exponents.append(Fraction(*pair))
    return Dimension(tuple(exponents))


def _decode_catalog(data: object) -> tuple[CatalogUnit, ...]:
    if not isinstance(data, list) or len(data) > 129:
        raise ValueError("Invalid custom unit catalog")
    known = set()
    result = []
    for entry in data:
        if not isinstance(entry, list) or len(entry) not in (3, 4):
            raise ValueError("Invalid catalog entry")
        name, dimension, kind = entry[:3]
        scale = entry[3] if len(entry) == 4 else None
        if scale is not None and (type(scale) is not float or not 0 < scale < float("inf")):
            raise ValueError("Invalid catalog unit scale")
        if not isinstance(name, str) or normalize_unit_name(name) != name or name in known:
            raise ValueError("Invalid catalog unit name")
        if kind != UnitKind.LINEAR:
            raise ValueError("User-defined catalog units must be linear")
        known.add(name)
        result.append(CatalogUnit(name, _decode_dimension(dimension), UnitKind(kind), scale))
    return tuple(result)


def worker_python() -> str:
    executable = Path(sys.executable)
    if sys.platform == "win32" and executable.name.lower() == "pythonw.exe":
        # The worker protocol needs binary stdin/stdout even when the GUI has no console.
        return str(executable.with_name("python.exe"))
    return sys.executable


def _worker_command() -> list[str]:
    return [worker_python(), "-I", "-B", "-m", "equaxis.engine._isolated_worker"]


def isolated_session_command() -> list[str]:
    return [*_worker_command(), "--session"]


def isolated_failure(diagnostic: Diagnostic) -> IsolatedResult:
    status = IsolatedStatus.TIMEOUT if diagnostic.code == "evaluation_timeout" else IsolatedStatus.ERROR
    return IsolatedResult(diagnostic=diagnostic, status=status)


def _matrix_fields(data: object, limits: EvaluationLimits, *extra: str) -> tuple[int, int, list]:
    if not isinstance(data, dict) or data.keys() != {"rows", "cols", "cells", *extra}:
        raise ValueError("Invalid matrix presentation")
    rows, cols, cells = data["rows"], data["cols"], data["cells"]
    if (
        type(rows) is not int or type(cols) is not int
        or not isinstance(cells, list) or len(cells) != rows * cols
    ):
        raise ValueError("Invalid matrix dimensions")
    try:
        check_matrix_size(rows, cols, limits)
    except EngineError as error:
        raise ValueError('Invalid matrix dimensions') from error
    return rows, cols, cells


def _decode_matrix(data: object, text: str | None, limits: EvaluationLimits) -> MatrixPresentation:
    rows, cols, cells = _matrix_fields(data, limits)
    remaining = limits.max_output_length
    presentation = []
    for cell in cells:
        if not isinstance(cell, dict) or cell.keys() != {"text", "kind", "fraction"}:
            raise ValueError("Invalid matrix cell")
        value, kind, pair = cell["text"], PresentationKind(cell["kind"]), cell["fraction"]
        if not isinstance(value, str) or len(value) > remaining or (
            value != "undefined" if kind == PresentationKind.UNDEFINED else not _CELL_TEXT.fullmatch(value)
        ):
            raise ValueError("Invalid matrix cell text")
        remaining -= len(value)
        if kind == PresentationKind.FRACTION:
            if (
                not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(p, str) for p in pair)
                or not _NUMERATOR.fullmatch(pair[0]) or not _DENOMINATOR.fullmatch(pair[1])
                or value != f"{pair[0]}/{pair[1]}"
            ):
                raise ValueError("Invalid matrix cell fraction")
        elif kind not in (PresentationKind.REAL, PresentationKind.COMPLEX, PresentationKind.UNDEFINED) or pair is not None:
            raise ValueError("Invalid matrix cell kind")
        presentation.append(MatrixCellPresentation(value, kind, tuple(pair) if pair is not None else None))
    if text is not None:
        values = [cell.text for cell in presentation]
        if text not in (matrix_text(cols, values, ", "), matrix_text(cols, values, "; ")):
            raise ValueError("Matrix text and cells disagree")
    return MatrixPresentation(rows, cols, tuple(presentation))


def _check_quantity_text(actual: str, *expected: str) -> None:
    if "".join(actual.split()) not in ("".join(text.split()) for text in expected):
        raise ValueError("Quantity text and presentation disagree")


def _decode_quantity(data: object, text: str, limits: EvaluationLimits) -> QuantityPresentation:
    if not isinstance(data, list) or len(data) != 3:
        raise ValueError("Invalid quantity presentation")
    number, unit, kind = decode_number(data[0], limits.max_output_length), decode_unit(data[1]), UnitKind(data[2])
    if unit is None and kind != UnitKind.LINEAR:
        raise ValueError("Quantity kind requires a unit")
    symbol = unit.source if unit is not None else ""
    _check_quantity_text(text, _quantity_number_text(number, symbol) + symbol)
    return QuantityPresentation(number, unit, kind)


def _decode_quantity_matrix(data: object, text: str | None, limits: EvaluationLimits) -> QuantityMatrixPresentation:
    rows, cols, cells = _matrix_fields(data, limits, "common_unit")
    common = decode_unit(data["common_unit"])
    suffix = common.source if common is not None else ""
    presentation, values = [], []
    remaining = limits.max_output_length - len(suffix)
    for cell in cells:
        if not isinstance(cell, list) or len(cell) != 2 or (common is not None and cell[1] is not None):
            raise ValueError("Invalid quantity matrix cell")
        number = NumericPresentation(None) if cell[0] == "undefined" else decode_number(cell[0], remaining)
        unit = decode_unit(cell[1])
        symbol = unit.source if unit is not None else suffix
        value = _quantity_number_text(number, symbol)
        if unit is not None:
            if "/" in value and not value.startswith("("):
                value = f"({value})"
            value = f"{value}{{{symbol}}}"
        remaining -= len(value)
        if remaining < 0:
            raise ValueError("Quantity matrix presentation is too long")
        values.append(value)
        presentation.append(QuantityMatrixCellPresentation(number, unit))
    if text is not None:
        if common is None and all(cell.unit is None for cell in presentation):
            raise ValueError("Quantity matrix has no units")
        _check_quantity_text(text, *(matrix_text(cols, values, delimiter) + suffix for delimiter in (", ", "; ")))
    return QuantityMatrixPresentation(rows, cols, tuple(presentation), common)


def _check_reply_depth(payload: str) -> None:
    depth = 0
    quoted = escaped = False
    for char in payload:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > MAX_UNIT_DEPTH + 12:
                raise ValueError("Isolated reply nesting exceeds limits")
        elif char in "]}":
            depth -= 1


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate fields in isolated reply")
    return result


def decode_isolated_result(payload: str | bytes, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> IsolatedResult:
    if len(payload) > MAX_ISOLATED_REPLY_BYTES or isinstance(payload, str) and len(payload.encode("utf-8")) > MAX_ISOLATED_REPLY_BYTES:
        raise ValueError("Isolated reply is too large")
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    _check_reply_depth(payload)
    def diagnostic(data: dict | None) -> Diagnostic | None:
        if data is None:
            return None
        if not isinstance(data["code"], str) or not isinstance(data["message"], str):
            raise ValueError("Invalid diagnostic")
        span = Span(**data["span"]) if data["span"] is not None else None
        if span is not None and (
            any(type(value) is not int for value in (span.start, span.end, span.line, span.column))
            or not 0 <= span.start <= span.end or min(span.line, span.column) < 1
        ):
            raise ValueError("Invalid diagnostic span")
        path = data.get("function_path", [])
        if not isinstance(path, list) or not all(isinstance(name, str) for name in path):
            raise ValueError("Invalid diagnostic function path")
        return Diagnostic(data["code"], data["message"], span, tuple(path))

    reply = json.loads(payload, object_pairs_hook=_unique_fields)
    if not isinstance(reply, dict) or ("version" in reply and (
        type(reply["version"]) is not int or reply["version"] != PROTOCOL_VERSION
    )):
        raise ValueError("Unsupported isolated protocol version")
    text = reply["text"]
    status = IsolatedStatus(reply["status"])
    kind = PresentationKind(reply["kind"]) if reply["kind"] is not None else None
    error = diagnostic(reply["diagnostic"])
    succeeded = status in (IsolatedStatus.VALUE, IsolatedStatus.DEFINITION)
    approximate = reply.get("approximate", False)
    if type(approximate) is not bool or approximate and status != IsolatedStatus.VALUE:
        raise ValueError("Invalid approximation marker")
    constant_id = reply.get("constant_id")
    if constant_id is not None:
        from equaxis.units.constants import BUILTIN_CONSTANTS
        if (not isinstance(constant_id, str) or constant_id not in BUILTIN_CONSTANTS
                or BUILTIN_CONSTANTS[constant_id].unit is not None
                or status != IsolatedStatus.VALUE or kind not in (PresentationKind.REAL, PresentationKind.COMPLEX)
                or approximate):
            raise ValueError("Invalid exact constant identifier")
    if (text is not None and (not isinstance(text, str) or len(text) > limits.max_output_length)) or (
        status == IsolatedStatus.VALUE and (text is None or kind is None)
    ) or succeeded != (error is None):
        raise ValueError("Invalid result")
    if kind == PresentationKind.UNDEFINED and (text != "undefined" or not succeeded):
        raise ValueError("Invalid undefined result")
    symbolic = None
    transformed = reply.get("transformed", False)
    formal = reply.get("formal", False)
    if type(formal) is not bool or formal and kind != PresentationKind.SYMBOLIC:
        raise ValueError("Invalid formal expression marker")
    if type(transformed) is not bool or transformed and kind != PresentationKind.SYMBOLIC:
        raise ValueError("Invalid transformation marker")
    infinity = reply.get("infinity", 0)
    if type(infinity) is not int or ("infinity" in reply and (
        infinity not in (-1, 1) or kind != PresentationKind.SYMBOLIC or transformed or formal
    )):
        raise ValueError("Invalid symbolic infinity marker")
    taylor = reply.get("taylor", False)
    remainder = reply.get("series_remainder")
    if type(taylor) is not bool or taylor and (kind != PresentationKind.SYMBOLIC or infinity):
        raise ValueError("Invalid Taylor marker")
    if "series_remainder" in reply and (
        not taylor or not isinstance(remainder, list) or len(remainder) != 3
        or not all(isinstance(item, str) and len(item) <= limits.max_output_length for item in remainder[:2])
        or type(remainder[2]) is not int
    ):
        raise ValueError("Invalid series remainder")
    if kind == PresentationKind.SYMBOLIC:
        if status != IsolatedStatus.VALUE:
            raise ValueError("Invalid symbolic result")
        try:
            symbolic = parse_symbolic_presentation(text, limits, transformed=transformed, infinity=infinity,
                                                    taylor=taylor, remainder=tuple(remainder) if remainder else None,
                                                    formal=formal)
        except EngineError as error:
            raise ValueError("Invalid symbolic expression") from error
    issue = reply["definition_issue"]
    definition_issue = None
    if issue is not None:
        detail = diagnostic(issue["diagnostic"])
        if detail is None or type(issue["line"]) is not int or issue["line"] <= 0:
            raise ValueError("Invalid definition diagnostic")
        definition_issue = DefinitionIssue(issue["line"], detail)
    pair = reply["fraction"]
    if (kind == PresentationKind.FRACTION) != (pair is not None) or (
        pair is not None and (not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(p, str) for p in pair))
    ):
        raise ValueError("Invalid fraction")
    matrix = reply.get("matrix")
    if (kind == PresentationKind.MATRIX) != (matrix is not None) or (
        matrix is not None and (text is None or not succeeded)
    ):
        raise ValueError("Invalid matrix result")
    quantity, quantity_matrix = reply.get("quantity"), reply.get("quantity_matrix")
    if (
        (kind == PresentationKind.QUANTITY) != (quantity is not None)
        or (kind == PresentationKind.QUANTITY_MATRIX) != (quantity_matrix is not None)
        or (quantity is not None or quantity_matrix is not None) and (
            "version" not in reply or text is None or not succeeded
        )
    ):
        raise ValueError("Invalid quantity result")
    preview_data = reply.get('vector_preview')
    if ((kind == PresentationKind.VECTOR_PREVIEW and preview_data is None)
            or preview_data is not None and kind not in (PresentationKind.VECTOR_PREVIEW, PresentationKind.SYMBOLIC)
            or preview_data is not None and (text is None or not succeeded)):
        raise ValueError('Invalid vector preview result')
    sample_data = preview_data.pop("quantity_sample", None) if isinstance(preview_data, dict) else None
    matrix_sample_data = preview_data.pop("matrix_sample", None) if isinstance(preview_data, dict) else None
    preview = decode_preview(preview_data, limits) if preview_data is not None else None
    sample_shape = ((1, 2 * VECTOR_PREVIEW_EDGE) if preview.rows == 1
                    else (2 * VECTOR_PREVIEW_EDGE, 1)) if preview else None
    if preview is not None and symbolic is not None:
        expression = symbolic.expression
        if isinstance(expression, AttachUnit):
            expression = expression.operand
        if (not isinstance(expression, MatrixLiteral) or (expression.rows, expression.cols) != sample_shape
                or preview.unit is not None or preview.number_text is not None
                or expression.elements.count(Name("undefined")) > preview.undefined_count):
            raise ValueError("Invalid symbolic vector preview")
    if sample_data is not None:
        if kind != PresentationKind.VECTOR_PREVIEW:
            raise ValueError("Unexpected quantity vector sample")
        sample = _decode_quantity_matrix(sample_data, None, limits)
        if (sample.rows, sample.cols) != sample_shape or sample.common_unit != preview.unit:
            raise ValueError("Invalid quantity vector sample")
        preview = replace(preview, quantity_sample=sample)
    if matrix_sample_data is not None:
        if kind != PresentationKind.VECTOR_PREVIEW or sample_data is not None or preview.unit is not None:
            raise ValueError("Unexpected numeric vector sample")
        sample = _decode_matrix(matrix_sample_data, None, limits)
        if ((sample.rows, sample.cols) != sample_shape
                or sum(cell.kind == PresentationKind.UNDEFINED for cell in sample.cells) > preview.undefined_count):
            raise ValueError("Invalid numeric vector sample")
        preview = replace(preview, matrix_sample=sample)
    if kind == PresentationKind.VECTOR_PREVIEW and sample_data is None and matrix_sample_data is None:
        raise ValueError("Missing vector sample")
    dimension = reply.get("dimension")
    active_unit = reply.get("active_unit")
    request_id = reply.get("request_id")
    if (
        dimension is not None and kind not in (PresentationKind.QUANTITY, PresentationKind.QUANTITY_MATRIX, PresentationKind.VECTOR_PREVIEW, PresentationKind.SYMBOLIC)
        or active_unit is not None and (
            not isinstance(active_unit, str) or not 0 < len(active_unit) <= MAX_UNIT_SOURCE_LENGTH
            or kind not in (PresentationKind.QUANTITY, PresentationKind.QUANTITY_MATRIX, PresentationKind.VECTOR_PREVIEW, PresentationKind.SYMBOLIC)
        )
        or request_id is not None and (type(request_id) is not int or not 1 <= request_id <= 2**63 - 1)
    ):
        raise ValueError("Invalid display unit metadata")
    scalar_presentation = _decode_quantity(quantity, text, limits) if quantity is not None else None
    matrix_presentation = _decode_quantity_matrix(quantity_matrix, text, limits) if quantity_matrix is not None else None
    display_dimension = _decode_dimension(dimension) if dimension is not None else None
    display_unit = scalar_presentation.unit if scalar_presentation is not None else (
        matrix_presentation.common_unit if matrix_presentation is not None else preview.unit if preview else None
    )
    from equaxis.units.parser import parse_unit, parse_unit_syntax
    from .presentation import UnitPresentation
    matrix_default_unit = reply.get("matrix_default_unit")
    if matrix_default_unit is not None:
        if display_dimension is None or not (
            matrix_presentation is not None or preview is not None and preview.quantity_sample is not None
            or symbolic is not None and isinstance(
                symbolic.expression.operand if isinstance(symbolic.expression, AttachUnit) else symbolic.expression,
                MatrixLiteral,
            )
        ):
            raise ValueError("Invalid default matrix display unit")
        if not isinstance(matrix_default_unit, str):
            raise ValueError("Invalid default matrix display unit")
        try:
            if display_dimension.is_dimensionless and parse_unit(matrix_default_unit).kind is not UnitKind.ANGLE:
                raise ValueError("Invalid default angular matrix display unit")
            display_unit = UnitPresentation.from_syntax(parse_unit_syntax(matrix_default_unit))
        except EngineError as error:
            raise ValueError("Invalid default matrix display unit") from error
    elif symbolic is not None and display_dimension is not None:
        if not isinstance(symbolic.expression, AttachUnit):
            raise ValueError("Missing symbolic display unit")
        display_unit = UnitPresentation.from_syntax(parse_unit_syntax(symbolic.expression.unit.source))
    if display_dimension is not None:
        if matrix_presentation is not None and (
            display_unit is None or display_dimension.is_dimensionless and matrix_default_unit is None
        ):
            raise ValueError("Missing common matrix unit or angular matrix metadata")
        if scalar_presentation is not None:
            try:
                check_kind_dimension(display_dimension, scalar_presentation.kind)
            except EngineError as error:
                raise ValueError("Display dimension does not match quantity kind") from error
    if active_unit is not None and (
        display_unit is None or "".join(active_unit.split()) != display_unit.source
    ):
        raise ValueError("Active unit does not match the result presentation")
    discarded = reply.get("discarded_cell_units", [])
    if (not isinstance(discarded, list) or len(discarded) > MAX_CELL_COORDINATE or discarded and not succeeded
            or any(not isinstance(item, list) or len(item) != 2 or any(
                type(index) is not int or not 0 <= index < MAX_CELL_COORDINATE for index in item
            ) for item in discarded)):
        raise ValueError("Invalid discarded matrix cell settings")
    discarded = tuple(map(tuple, discarded))
    if discarded != tuple(sorted(set(discarded))):
        raise ValueError("Duplicate or unordered discarded matrix cell settings")
    return IsolatedResult(
        text, error, status, kind, (pair[0], pair[1]) if pair is not None else None, definition_issue,
        _decode_matrix(matrix, text, limits) if matrix is not None else None,
        scalar_presentation, matrix_presentation, display_dimension,
        _decode_catalog(reply.get("custom_units", [])), active_unit, diagnostic(reply.get("unit_issue")), request_id,
        preview, approximate, constant_id, symbolic, matrix_default_unit, discarded,
    )


def evaluate_isolated(
    source: str,
    *,
    timeout: float = 5.0,
    settings: CalculationSettings = CalculationSettings(),
    display: DisplaySettings = DisplaySettings(),
    limits: EvaluationLimits = DEFAULT_LIMITS,
    definitions: str = "",
) -> IsolatedResult:
    """Evaluate one source line in a fresh interpreter, with optional preceding definitions."""
    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout должен быть конечным положительным числом")
    limits = calculation_limits(settings, limits)
    try:
        check_source(source, limits)
    except EngineError as error:
        return isolated_failure(error.diagnostic)
    request = IsolatedRequest(source, definitions, settings, limits).encode(display)
    try:
        # run kills and waits for the child on timeout, including on Windows.
        completed = subprocess.run(
            _worker_command(), input=request, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return isolated_failure(Diagnostic("evaluation_timeout", "Истекло время ожидания вычисления"))
    except OSError as error:
        return isolated_failure(Diagnostic("worker_failed", str(error)))
    if completed.returncode:
        detail = completed.stderr[-4096:].decode("utf-8", errors="replace").strip()[-1000:] or (
            f"Код завершения: {completed.returncode}"
        )
        return isolated_failure(Diagnostic("worker_failed", detail))
    try:
        return decode_isolated_result(completed.stdout, limits=limits)
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        return isolated_failure(Diagnostic("worker_failed", "Некорректный ответ процесса"))

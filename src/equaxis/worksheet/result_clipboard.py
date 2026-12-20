"""Qt-free result-copy policy, preserving calculation order and source ownership."""

from enum import StrEnum

from equaxis.engine import EngineError
from equaxis.engine.presentation import IsolatedStatus
from equaxis.engine.presentation_text import readable_formula, result_text
from equaxis.math_editor.clipboard import ClipboardError, plain_expression
from .calculation import ResultPhase
from .clipboard import MAX_BYTES
from .order import ordered_regions
from .plot import PlotRegion
from .text import TextRegion
from .image import ImageRegion


class ResultCopyMode(StrEnum):
    RESULT = 'result'
    FORMULA_RESULT = 'formula_result'
    NUMBER = 'number'
    POLYNOMIAL = 'polynomial'


def has_current_result(record) -> bool:
    return (record is not None and record.phase == ResultPhase.SUCCESS and record.presentation is not None
            and record.presentation.status == IsolatedStatus.VALUE and record.presentation.text is not None
            and record.presentation.diagnostic is None)


def copyable_symbolic_expression(identifiers, records, *, polynomial: bool):
    if len(identifiers) == 1 and has_current_result(record := records.get(identifiers[0])):
        symbolic = record.presentation.symbolic
        if symbolic is not None and not symbolic.infinity and not symbolic.has_dimensional_coordinates:
            if (preview := record.presentation.vector_preview) is not None:
                if polynomial or preview.copy_text is None:
                    return None
                from equaxis.engine.diagnostics import EngineError
                from equaxis.engine.limits import DEFAULT_LIMITS
                from equaxis.engine.symbolic_presentation import parse_symbolic_presentation
                try:
                    return parse_symbolic_presentation(preview.copy_text, DEFAULT_LIMITS).expression
                except EngineError:
                    return None
            if polynomial and symbolic.taylor and symbolic.remainder is not None:
                return symbolic.expression
            if not polynomial and symbolic.remainder is None:
                return symbolic.expression
    return None


def _missing(record):
    if record is not None and record.phase == ResultPhase.STALE:
        return '[результат устарел]'
    if record is not None and record.phase in (ResultPhase.ERROR, ResultPhase.INCOMPLETE):
        return '[результат недоступен: ошибка или незавершённая формула]'
    return '[нет актуального результата]'


def copy_results_text(document, identifiers, records, mode: ResultCopyMode) -> str:
    mode = ResultCopyMode(mode)
    if mode != ResultCopyMode.FORMULA_RESULT and any(
        has_current_result(record := records.get(identifier))
        and (symbolic := record.presentation.symbolic) is not None and symbolic.has_dimensional_coordinates
        for identifier in identifiers
    ):
        raise ClipboardError("Результат содержит локальную размерную переменную. Скопируйте исходную формулу.")
    if mode == ResultCopyMode.POLYNOMIAL:
        if copyable_symbolic_expression(identifiers, records, polynomial=True) is None:
            raise ClipboardError('Выберите один актуальный ряд с остаточным членом')
        return records[identifiers[0]].presentation.text
    regions = ordered_regions(document, identifiers)
    if not any(isinstance(r,TextRegion) or has_current_result(records.get(r.id)) for r in regions):
        raise ClipboardError('Нет актуального результата для копирования')
    lines, size = [], 0
    for region in regions:
        if isinstance(region, ImageRegion):
            continue
        if isinstance(region, PlotRegion) and mode != ResultCopyMode.FORMULA_RESULT:
            continue
        if isinstance(region, (TextRegion, PlotRegion)):
            text = region.clipboard_text
            size += len(text.encode('utf-8'))+1
            if size > MAX_BYTES:
                raise ClipboardError('Слишком большой объём результатов в буфере обмена')
            lines.append(text)
            continue
        record = records.get(region.id)
        text = (result_text(record.presentation, numbers_only=mode == ResultCopyMode.NUMBER)
                if has_current_result(record) else _missing(record))
        if mode == ResultCopyMode.FORMULA_RESULT:
            source = plain_expression(region.tree) if region.draft is not None else region.source
            try:
                formula = readable_formula(source)
            except EngineError:
                formula = source  # Invalid draft unit text remains a preview, never reparsed as a document.
            marker = source.rstrip().endswith(('=', '->')) or region.symbolic_result is not None
            text = formula + ' ' + text if marker else formula
        size += len(text.encode('utf-8')) + 1
        if size > MAX_BYTES:
            raise ClipboardError('Слишком большой объём результатов в буфере обмена')
        lines.append(text)
    return '\n'.join(lines)

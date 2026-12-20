"""Decode the bounded presentation of a long vector."""

import json

from .diagnostics import EngineError
from .limits import EvaluationLimits, check_matrix_size
from .presentation import MAX_VECTOR_COPY_BYTES, VECTOR_PREVIEW_THRESHOLD, VectorPreview, decode_unit


def vector_copy_fits(complete: str | None, numbers: str | None) -> bool:
    return len(json.dumps([complete, numbers], ensure_ascii=True)) <= MAX_VECTOR_COPY_BYTES


def decode_preview(data: object, limits: EvaluationLimits) -> VectorPreview:
    if not isinstance(data, dict) or data.keys() - {'undefined_count'} != {'rows', 'cols', 'unit', 'copy_text', 'number_text'}:
        raise ValueError('Invalid vector preview fields')
    rows, cols = data['rows'], data['cols']
    if (type(rows) is not int or type(cols) is not int or min(rows, cols) != 1
            or max(rows, cols) <= VECTOR_PREVIEW_THRESHOLD):
        raise ValueError('Invalid vector preview shape')
    try:
        check_matrix_size(rows, cols, limits)
    except EngineError as error:
        raise ValueError('Vector preview exceeds resource policy') from error
    complete, numbers = data['copy_text'], data['number_text']
    if (any(item is not None and (not isinstance(item, str) or not item or '…' in item) for item in (complete, numbers))
            or complete is None and numbers is not None
            or not vector_copy_fits(complete, numbers)):
        raise ValueError('Invalid complete vector clipboard text')
    count = data.get('undefined_count', 0)
    if type(count) is not int or not 0 <= count <= rows * cols:
        raise ValueError('Invalid undefined count')
    return VectorPreview(rows, cols, decode_unit(data['unit']), complete, numbers, count)

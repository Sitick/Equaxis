"""Readable clipboard text from typed presentations; never evaluates mathematics."""

import re

from .ast import AttachUnit
from equaxis.units.parser import UnitSyntaxKind, parse_unit_syntax
from equaxis.units.registry import SI_REGISTRY
from .presentation import IsolatedResult, PresentationKind, UnitPresentation, quantity_number_text
from .serializer import serialize


_SUPERSCRIPT = str.maketrans('0123456789+-', '⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻')


def unit_text(unit: UnitPresentation | None) -> str:
    if unit is None:
        return ''
    if unit.kind == UnitSyntaxKind.SYMBOL:
        return SI_REGISTRY.symbol_for(unit.token)
    if unit.token is not None:
        return unit.token
    if unit.kind == UnitSyntaxKind.GROUP:
        return '(' + unit_text(unit.children[0]) + ')'
    left, right = map(unit_text, unit.children)
    if unit.kind == UnitSyntaxKind.POWER:
        return left + (right.translate(_SUPERSCRIPT) if re.fullmatch(r'[+-]?\d+', right) else '^' + right)
    return left + ('·' if unit.kind == UnitSyntaxKind.PRODUCT else '/') + right


def readable_formula(source: str) -> str:
    """An external preview, deliberately separate from the parseable source/MIME."""
    def unit(match):
        return ' ' + unit_text(UnitPresentation.from_syntax(parse_unit_syntax(match[1])))
    text = re.sub(r'\{([^{}]*)\}', unit, source)
    return re.sub(r'\s*\*\s*', ' · ', text)


def clipboard_matrix_text(rows, cols, cells):
    separator = ';' if any(',' in cell for cell in cells) else ','
    lines = ['[' + (separator + ' ').join(cells[start:start + cols]) + ']' for start in range(0, rows * cols, cols)]
    return lines[0] if rows == 1 else '[' + (separator + '\n ').join(lines) + ']'


def _number_source(text: str) -> str:
    if not text.endswith('i'):
        return text
    coefficient = text[:-1].replace(',', '.')
    times = '*' if coefficient and coefficient[-1].isdigit() else ''
    return coefficient + times + 'const(i)'


def result_text(result: IsolatedResult, *, numbers_only: bool = False) -> str:
    if result.kind == PresentationKind.SYMBOLIC and result.vector_preview is None:
        if result.symbolic is not None and result.symbolic.remainder is not None:
            remainder = result.symbolic.remainder.as_text()
            if isinstance(expression := result.symbolic.expression, AttachUnit):
                return f"({serialize(expression.operand)} + {remainder}){{{expression.unit.source}}}"
            return remainder if result.text == "0" else f"{result.text} + {remainder}"
        return result.text or ''
    if numbers_only and result.constant_id is not None:
        return f'const({result.constant_id})'
    if result.vector_preview is not None:
        preview = result.vector_preview
        if preview.copy_text is None:
            raise ValueError('Полный результат превышает предел буфера представления или бюджет форматирования; данные не скопированы')
        return (preview.number_text or preview.copy_text) if numbers_only else preview.copy_text
    if result.quantity is not None:
        quantity = result.quantity
        if numbers_only:
            return _number_source(quantity.number.text)
        symbol = unit_text(quantity.unit)
        text = quantity_number_text(quantity.number, symbol)
        return text + ' ' + symbol if quantity.unit is not None else text
    if result.quantity_matrix is not None:
        matrix = result.quantity_matrix
        cells = []
        for cell in matrix.cells:
            if not numbers_only and cell.unit is not None:
                symbol = unit_text(cell.unit)
                cells.append(quantity_number_text(cell.number, symbol) + ' ' + symbol)
            else:
                text = cell.number.text
                cells.append(_number_source(text) if numbers_only else text)
        text = clipboard_matrix_text(matrix.rows, matrix.cols, cells)
        return text + (' ' + unit_text(matrix.common_unit) if not numbers_only and matrix.common_unit else '')
    if result.matrix is not None:
        matrix = result.matrix
        return clipboard_matrix_text(matrix.rows, matrix.cols, [
            _number_source(cell.text) if numbers_only else cell.text for cell in matrix.cells
        ])
    text = result.text or ''
    return _number_source(text) if numbers_only else text

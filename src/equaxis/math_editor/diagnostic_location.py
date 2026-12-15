"""Relate a worker diagnostic to an exact node of the submitted formula."""

from equaxis.engine import EngineError, EvaluationLimits, parse
from dataclasses import replace

from equaxis.engine import Diagnostic
from equaxis.engine.ast import AttachUnit, ConvertUnit, Group, Span, Statement
from equaxis.engine.limits import _children
from equaxis.units.parser import UnitSyntax, offset_unit_span, parse_unit_syntax

from .model import Address, ConversionResult


def diagnostic_text(diagnostic: Diagnostic, source: str = "") -> str:
    parts = [diagnostic.message]
    span = diagnostic.span
    if span is not None and 0 <= span.start < span.end <= len(source):
        fragment = " ".join(source[span.start:min(span.end, span.start + 100)].split())
        if fragment and fragment not in diagnostic.message:
            suffix = "…" if span.end - span.start > 100 else ""
            parts.append(f"Фрагмент «{fragment}{suffix}»")
    hint = {
        "undefined_name": "Проверьте написание имени и его определение выше по порядку вычисления.",
        "missing_element": "Заполните отмеченное поле.",
        "incomplete_text": "Завершите ввод в отмеченной позиции.",
    }.get(diagnostic.code)
    if hint:
        parts.append(hint)
    return "\n".join(parts)


def unit_syntax_diagnostic(statement: Statement) -> Diagnostic | None:
    pending = [statement]
    while pending:
        node = pending.pop()
        if isinstance(node, (AttachUnit, ConvertUnit)):
            try:
                parse_unit_syntax(node.unit.source)
            except EngineError as error:
                diagnostic = error.diagnostic
                if diagnostic.span is not None and node.unit.span is not None:
                    diagnostic = replace(diagnostic, span=offset_unit_span(diagnostic.span, node.unit.span))
                return diagnostic
        pending.extend(reversed(_children(node)))
    return None


def _unit_address(node: AttachUnit | ConvertUnit, span: Span, address: Address) -> Address | None:
    unit = node.unit
    if unit.span is None or not unit.span.start <= span.start <= span.end <= unit.span.end:
        return None
    if span == unit.span:
        return address
    try:
        tree = parse_unit_syntax(unit.source)
    except EngineError:
        return address
    start, end = span.start - unit.span.start, span.end - unit.span.start

    def find(part: UnitSyntax, path: Address) -> Address:
        for index, child in enumerate(part.children):
            if child.span.start <= start < child.span.end and end <= child.span.end:
                return find(child, (*path, index))
        return path

    return find(tree, (*address, 0)) if tree.span.start <= start < tree.span.end and end <= tree.span.end else address


def diagnostic_address(
    converted: ConversionResult, source: str, span: Span, limits: EvaluationLimits,
) -> Address | None:
    if converted.statement is None:
        return None
    try:
        parsed = parse(source, limits=limits)
    except EngineError:
        return None
    return address_for_parsed(converted, parsed, span)


def address_for_parsed(converted: ConversionResult, parsed: Statement, span: Span) -> Address | None:
    if converted.statement is None:
        return None
    pending = [(converted.statement, parsed)]
    matches = []
    units = []
    while pending:
        original, node = pending.pop()
        # Serialization can insert a group around an operand to preserve precedence.
        while isinstance(node, Group) and not isinstance(original, Group):
            node = node.expression
        if type(node) is not type(original) or getattr(node, "operator", None) != getattr(original, "operator", None):
            return None
        children, parsed_children = _children(original), _children(node)
        if len(children) != len(parsed_children) or not children and original != node:
            return None
        if node.span == span and (address := converted.addresses.get(id(original))) is not None:
            matches.append(address)
        if isinstance(node, (AttachUnit, ConvertUnit)) and (
            (unit := converted.addresses.get(id(original.unit))) is not None
            and (address := _unit_address(node, span, unit)) is not None
        ):
            units.append(address)
        pending.extend(zip(children, parsed_children))
    if len(units) == 1:
        return units[0]
    return matches[0] if len(matches) == 1 else None

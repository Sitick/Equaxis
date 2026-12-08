"""Entry point for the private JSON protocol of evaluate_isolated."""

import json
import sys
from dataclasses import replace

from equaxis.units.registry import SI_REGISTRY, UnitRegistry

from .ast import Assignment, IndexAssignment
from .context import EvaluationContext
from .diagnostics import Diagnostic, EngineError
from .isolated import (
    MAX_ISOLATED_REPLY_BYTES, PROTOCOL_VERSION, CatalogUnit, DefinitionIssue,
    IsolatedResult, IsolatedStatus, encode_isolated_result, isolated_failure,
)
from .limits import EvaluationBudget, EvaluationLimits, check_source
from .parser import parse
from .result_formatting import _format_unit_choice, _presentation
from .sequence import ResultValue, _evaluate_row
from .settings import CalculationSettings, DisplaySettings


_BUILTIN_UNITS = frozenset(unit.name for unit in SI_REGISTRY.units)


def _evaluate(request: dict, budget: EvaluationBudget) -> tuple[ResultValue | None, IsolatedResult, UnitRegistry]:
    limits = budget.limits
    settings = CalculationSettings(**request["settings"])
    definitions = request["definitions"]
    try:
        check_source(definitions, limits)
    except EngineError as error:
        diagnostic = error.diagnostic
        return None, isolated_failure(Diagnostic(
            diagnostic.code, f"Предварительные определения: {diagnostic.message}",
        )), SI_REGISTRY
    lines = [(i, line) for i, line in enumerate(definitions.splitlines(), 1) if line.strip()]
    if len(lines) > 128:
        return None, isolated_failure(Diagnostic(
            "definition_limit_exceeded", "Допускается до 128 предварительных строк",
        )), SI_REGISTRY
    source = request["source"]
    context = EvaluationContext()
    preceding = [_evaluate_row(line, context, settings, EvaluationBudget(limits, prepared=budget.prepared))
                 for _, line in lines]
    row = None if request.get("catalog_only") else _evaluate_row(source, context, settings, budget)
    first_issue = next((
        DefinitionIssue(i, result.diagnostic) for (i, _), result in zip(lines, preceding)
        if result.diagnostic is not None
    ), None)
    registry = context.unit_registry
    catalog = tuple(CatalogUnit(unit.name, unit.dimension, unit.kind) for unit in registry.units
                    if unit.name not in _BUILTIN_UNITS)
    if row is not None and row.diagnostic is not None:
        return None, replace(isolated_failure(row.diagnostic), definition_issue=first_issue, custom_units=catalog), registry
    is_definition = row is None or row.value is None or isinstance(parse(source, limits=limits), (Assignment, IndexAssignment))
    status = IsolatedStatus.DEFINITION if is_definition else IsolatedStatus.VALUE
    return (None if row is None else row.value), IsolatedResult(
        status=status, definition_issue=first_issue, custom_units=catalog,
    ), registry


def _reply(result: IsolatedResult) -> None:
    message = encode_isolated_result(result)
    if len(message) > MAX_ISOLATED_REPLY_BYTES:
        message = encode_isolated_result(IsolatedResult(
            diagnostic=Diagnostic("output_limit_exceeded", "Превышен размер ответа вычислителя"),
            status=IsolatedStatus.FORMAT_ERROR,
            request_id=result.request_id,
        ))
    sys.stdout.buffer.write(message)
    sys.stdout.buffer.flush()


def main() -> None:
    session = "--session" in sys.argv
    request = json.loads(sys.stdin.readline()) if session else json.load(sys.stdin)
    if type(request.get("version")) is not int or request["version"] != PROTOCOL_VERSION:
        _reply(isolated_failure(Diagnostic("worker_failed", "Несовместимая версия протокола вычислителя")))
        return
    limits = EvaluationLimits(**request["limits"])
    budget = EvaluationBudget(limits)
    value, result, registry = _evaluate(request, budget)
    cached = value is not None and result.status == IsolatedStatus.VALUE
    active = None
    presented = value
    reply = result
    if value is not None and (not session or cached):
        reply, presented, active = _format_unit_choice(
            value, value, None, request.get("unit"), registry, DisplaySettings(**request["display"]), result, budget,
        )
    _reply(replace(reply, request_id=request.get("request_id"), active_unit=active if reply.text is not None else None))
    del budget
    if not session or not cached:
        return

    # Subsequent messages format the already computed immutable value.
    assert value is not None
    for line in sys.stdin:
        request = json.loads(line)
        if request.get("operation") != "format" or type(request.get("version")) is not int or request["version"] != PROTOCOL_VERSION:
            return
        reply, presented, active = _format_unit_choice(
            value, presented, active, request.get("unit"), registry, DisplaySettings(**request["display"]),
            result, EvaluationBudget(limits),
        )
        _reply(replace(reply, request_id=request.get("request_id"), active_unit=active if reply.text is not None else None))


if __name__ == "__main__":
    main()

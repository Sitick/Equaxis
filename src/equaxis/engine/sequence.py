from collections.abc import Iterable
from dataclasses import dataclass

from equaxis.units import UnitDefinition

from .ast import Assignment, FunctionDefinition, IndexAssignment, Name, NumericResult, Statement, UnitDefinitionStatement
from .context import EvaluationContext, UserFunction, Value
from .diagnostics import Diagnostic, EngineError
from .evaluator import evaluate
from .limits import DEFAULT_LIMITS, EvaluationBudget, EvaluationLimits, calculation_limits
from .parser import assignment_target, parse
from .prepared import PreparedExpressions
from .settings import CalculationSettings
from .symbolic import SymbolicUndefined, SymbolicValue
from .symbolic_matrix import SymbolicMatrix


ResultValue = Value | SymbolicValue | SymbolicMatrix | SymbolicUndefined


@dataclass(frozen=True)
class EvaluationResult:
    source: str
    value: ResultValue | None = None
    diagnostic: Diagnostic | None = None


def evaluate_lines(
    sources: Iterable[str], *, settings: CalculationSettings = CalculationSettings(),
    limits: EvaluationLimits = DEFAULT_LIMITS, _prepared: PreparedExpressions | None = None,
) -> list[EvaluationResult]:
    """A fresh context per pass; failures cannot leak old assigned values."""
    context = EvaluationContext()
    limits = calculation_limits(settings, limits)
    prepared = PreparedExpressions() if _prepared is None else _prepared
    return [_evaluate_row(source, context, settings, EvaluationBudget(limits, prepared=prepared)) for source in sources]


def _evaluate_row(
    source: str, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
) -> EvaluationResult:
    try:
        node = parse(source, limits=budget.limits)
        return EvaluationResult(source, value=_evaluate_statement(node, context, settings, budget))
    except EngineError as error:
        target = assignment_target(source, budget.limits)
        if target is not None:
            context.invalidate(target)
        return EvaluationResult(source, diagnostic=error.diagnostic)


def _evaluate_statement(node: Statement, context: EvaluationContext, settings: CalculationSettings, budget: EvaluationBudget,
                        *, assignment_result: bool = False) -> ResultValue | None:
    """One parsed statement; shared binding semantics for lines and document passes."""
    assigned = []
    value = evaluate(node, context, settings=settings, limits=budget.limits, _budget=budget, _assigned_values=assigned)
    if isinstance(value, (SymbolicValue, SymbolicMatrix, SymbolicUndefined)):
        return value
    output = isinstance(node, NumericResult)
    if output:
        node = node.expression
    if isinstance(node, (Assignment, FunctionDefinition)):
        context.bind(node.target.identifier, value)
    elif isinstance(node, IndexAssignment):
        assert isinstance(node.target.base, Name)
        context.bind(node.target.base.identifier, value)
    elif isinstance(node, UnitDefinitionStatement):
        assert isinstance(value, UnitDefinition)
        context.bind_unit(value)
    if assigned and (output or assignment_result):
        return assigned[0]
    return None if isinstance(value, (UserFunction, UnitDefinition)) else value

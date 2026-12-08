"""Prepare and accept calculations for one editable tree, independently of Qt."""

from dataclasses import dataclass
from enum import StrEnum

from equaxis.engine import (
    CalculationSettings, Diagnostic, EngineError, EvaluationLimits, IsolatedResult, IsolatedStatus, serialize,
)
from equaxis.engine.isolated import IsolatedRequest
from equaxis.engine.limits import DEFAULT_LIMITS, calculation_limits

from .diagnostic_location import diagnostic_address
from .model import EMPTY, Address, ConversionResult, Editable, EditIssue, EditNode, Kind, to_ast


class EvaluationPhase(StrEnum):
    IDLE = "idle"
    DRAFT = "draft"
    WAITING = "waiting"
    RUNNING = "running"
    VALUE = "value"
    DEFINITION = "definition"
    ERROR = "error"
    TIMEOUT = "timeout"


@dataclass(frozen=True)
class EvaluationView:
    revision: int = 0
    phase: EvaluationPhase = EvaluationPhase.IDLE
    result: IsolatedResult | None = None
    issue: EditIssue | None = None
    address: Address | None = None


class EvaluationController:
    def __init__(self, limits: EvaluationLimits = DEFAULT_LIMITS):
        self.limits = limits
        self.tree: Editable = EMPTY
        self.definitions = ""
        self.calculation = CalculationSettings()
        self.view = EvaluationView()
        self._request: IsolatedRequest | None = None
        self._conversion: ConversionResult | None = None

    def update(
        self, *, tree: Editable | None = None, definitions: str | None = None,
        calculation: CalculationSettings | None = None,
    ) -> bool:
        tree = self.tree if tree is None else tree
        definitions = self.definitions if definitions is None else definitions
        calculation = self.calculation if calculation is None else calculation
        if tree == self.tree and definitions == self.definitions and calculation == self.calculation:
            return False
        self.tree, self.definitions, self.calculation = tree, definitions, calculation
        revision = self.view.revision + 1
        self._request = None
        self._conversion = None
        if not isinstance(tree, EditNode) or tree.kind not in (
            Kind.RESULT, Kind.SYMBOLIC_RESULT, Kind.ASSIGNMENT, Kind.DEFINITION, Kind.UNIT_DEFINITION,
        ):
            self.view = EvaluationView(revision)
            return True
        converted = to_ast(tree, limits=self.limits)
        if (issue := converted.issue) is not None:
            phase = EvaluationPhase.DRAFT if issue.code in ("missing_element", "incomplete_text") else EvaluationPhase.ERROR
            address = (issue.address or None) if phase == EvaluationPhase.ERROR else None
            self.view = EvaluationView(revision, phase, issue=issue, address=address)
            return True
        assert converted.statement is not None
        try:
            source = serialize(converted.statement, limits=self.limits)
        except EngineError as error:
            diagnostic = error.diagnostic
            self.view = EvaluationView(revision, EvaluationPhase.ERROR, issue=EditIssue(
                diagnostic.code, diagnostic.message, (),
            ))
        else:
            self._request = IsolatedRequest(source, definitions, calculation, calculation_limits(calculation, self.limits))
            self._conversion = converted
            self.view = EvaluationView(revision, EvaluationPhase.WAITING)
        return True

    def start(self, revision: int) -> IsolatedRequest | None:
        if self.view.revision != revision or self.view.phase != EvaluationPhase.WAITING:
            return None
        self.view = EvaluationView(revision, EvaluationPhase.RUNNING, result=self.view.result)
        return self._request

    def retry_missing_value(self) -> bool:
        if self.view.phase != EvaluationPhase.RUNNING or self._request is None:
            return False
        self.view = EvaluationView(self.view.revision + 1, EvaluationPhase.WAITING, result=self.view.result)
        return True

    def start_format(self, *, preserve_value: bool = False) -> None:
        previous = self.view.result if preserve_value else None
        self.view = EvaluationView(self.view.revision, EvaluationPhase.RUNNING, result=previous)

    def accept(self, revision: int, result: IsolatedResult) -> bool:
        if self.view.revision != revision or self.view.phase != EvaluationPhase.RUNNING:
            return False
        phase = {
            IsolatedStatus.VALUE: EvaluationPhase.VALUE,
            IsolatedStatus.DEFINITION: EvaluationPhase.DEFINITION,
            IsolatedStatus.ERROR: EvaluationPhase.ERROR,
            IsolatedStatus.FORMAT_ERROR: EvaluationPhase.ERROR,
            IsolatedStatus.TIMEOUT: EvaluationPhase.TIMEOUT,
        }[result.status]
        address = None
        if result.status == IsolatedStatus.ERROR and result.diagnostic is not None and (
            (span := result.diagnostic.span) is not None and self._request is not None and self._conversion is not None
        ):
            address = diagnostic_address(self._conversion, self._request.source, span, self.limits)
        self.view = EvaluationView(revision, phase, result, address=address)
        return True

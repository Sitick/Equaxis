"""Public engine API. Numerical primitives are also used by equaxis.units."""

from importlib import import_module

from .diagnostics import Diagnostic, EngineError
from .limits import EvaluationLimits
from .settings import CalculationSettings, ComputationMode, DisplaySettings


# Keep package initialization independent of units importing the numerical primitives.
_EXPORTS = {
    "ScalarValue": "scalar_value",
    "BooleanValue": "context", "EvaluationContext": "context", "MatrixValue": "context",
    "UserFunction": "context", "Value": "context", "QuantityValue": "context",
    "QuantityMatrixValue": "context",
    "UndefinedValue": "undefined", "UNDEFINED": "undefined",
    "DefinitionIssue": "presentation", "IsolatedResult": "presentation", "IsolatedStatus": "presentation",
    "MatrixCellPresentation": "presentation", "MatrixPresentation": "presentation", "PresentationKind": "presentation",
    "EvaluationResult": "sequence", "evaluate_lines": "sequence", "evaluate_isolated": "isolated",
    "SymbolicValue": "symbolic",
    "evaluate": "evaluator", "format_value": "formatting", "parse": "parser",
    "serialize": "serializer", "validate_ast": "validation",
}

__all__ = [
    "CalculationSettings", "ComputationMode", "Diagnostic", "DisplaySettings", "EngineError", "EvaluationLimits", *_EXPORTS,
]


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | _EXPORTS.keys())

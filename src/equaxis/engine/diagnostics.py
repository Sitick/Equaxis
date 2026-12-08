from dataclasses import dataclass

from .ast import Span


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    span: Span | None = None
    function_path: tuple[str, ...] = ()


class EngineError(Exception):
    def __init__(self, diagnostic: Diagnostic):
        self.diagnostic = diagnostic
        super().__init__(diagnostic.message)


class LocalMathError(EngineError):
    """A classified scalar domain failure eligible for element-local recovery."""

    def __init__(self, diagnostic: Diagnostic, undefined=None):
        super().__init__(diagnostic)
        self.undefined = undefined

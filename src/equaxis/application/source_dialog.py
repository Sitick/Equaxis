"""Fallback editor for a source string that cannot open in the structural editor."""

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QVBoxLayout

from equaxis.engine import EngineError, parse
from equaxis.engine.limits import DEFAULT_LIMITS

_ESCAPES = {"\\": r"\\", "\r": r"\r", "\u2028": r"\u2028", "\u2029": r"\u2029"}
_UNESCAPE = {value: char for char, value in _ESCAPES.items()}
_ESCAPED = re.compile(r"\\\\|\\r|\\u202[89]")


class SourceEditor(QPlainTextEdit):
    """Keep mathematical source strings intact through Qt's paragraph handling."""

    def __init__(self, source: str, name: str):
        super().__init__()
        self.escaped = any(char in source for char in ("\r", "\u2028", "\u2029"))
        self.setAccessibleName(name)
        self.setPlainText(source.translate(str.maketrans(_ESCAPES)) if self.escaped else source)

    def source(self) -> str:
        text = self.document().toRawText().replace("\u2029", "\n")
        return _ESCAPED.sub(lambda match: _UNESCAPE[match[0]], text) if self.escaped else text


class SourceDialog(QDialog):
    def __init__(self, parent, source: str):
        super().__init__(parent)
        self.setWindowTitle("Исходная строка формулы")
        self.resize(520, 230)
        layout = QVBoxLayout(self)
        self.editor = SourceEditor(source, "Исходная строка формулы")
        layout.addWidget(self.editor)
        if self.editor.escaped:
            layout.addWidget(QLabel(r"Специальные символы показаны как \r, \u2028, \u2029 и \\."))
        self.diagnostic = QLabel()
        self.diagnostic.setTextFormat(Qt.TextFormat.PlainText)
        self.diagnostic.setWordWrap(True)
        layout.addWidget(self.diagnostic)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Apply | QDialogButtonBox.StandardButton.Cancel)
        self.apply = self.buttons.button(QDialogButtonBox.StandardButton.Apply)
        self.apply.clicked.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.editor.textChanged.connect(self._validate)
        self._validate()
        self.editor.setFocus()

    def source(self) -> str:
        return self.editor.source()

    def _validate(self) -> None:
        source = self.source()
        within_limit = len(source) <= DEFAULT_LIMITS.max_expression_length
        self.apply.setEnabled(within_limit)
        if not within_limit:
            self.diagnostic.setText("Исходная строка превышает допустимую длину.")
            return
        try:
            parse(source)
        except EngineError as error:
            span = error.diagnostic.span
            detail = f" (строка {span.line}, столбец {span.column})" if span is not None else ""
            self.diagnostic.setText(f"{error.diagnostic.message}{detail}. Строку можно применить с ошибкой.")
        else:
            self.diagnostic.setText("Синтаксис корректен.")

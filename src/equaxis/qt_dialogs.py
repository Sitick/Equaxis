"""Russian captions for standard Qt dialog actions."""

from PySide6.QtCore import QLibraryInfo, QTranslator
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QColorDialog, QDialog, QDialogButtonBox, QWidget


APPLY_TEXT = "Применить"
_BUTTONS = {
    "OK": "Закрыть",
    "Cancel": "Отмена",
    "Apply": APPLY_TEXT,
    "Close": "Закрыть",
    "Open": "Открыть",
    "&Open": "&Открыть",
    "Save": "Сохранить",
    "&Save": "&Сохранить",
    "&Yes": "&Да",
    "&No": "&Нет",
    "Yes": "Да",
    "No": "Нет",
}


class _RussianDialogTranslator(QTranslator):
    def translate(self, context, source_text, disambiguation=None, n=-1):
        if context in ("QPlatformTheme", "QFileDialog") and source_text in _BUTTONS:
            return _BUTTONS[source_text]
        # PySide converts Qt's null QString to an empty Python string. Returning
        # that string would make Qt treat a missing translation as a blank label.
        return super().translate(context, source_text, disambiguation, n) or None


def install_dialog_translations(application: QApplication) -> None:
    translator = _RussianDialogTranslator(application)
    translator.load("qtbase_ru", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))
    application.installTranslator(translator)


def parameter_buttons(confirm_text: str = APPLY_TEXT) -> QDialogButtonBox:
    # Keep Ok's AcceptRole and default Enter behavior while changing its caption.
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText(confirm_text)
    return buttons


def select_color(initial: QColor, parent: QWidget, title: str) -> QColor:
    dialog = QColorDialog(initial, parent)
    dialog.setWindowTitle(title)
    buttons = dialog.findChild(QDialogButtonBox)
    if buttons is not None:
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(APPLY_TEXT)
    try:
        return dialog.selectedColor() if dialog.exec() == QDialog.DialogCode.Accepted else QColor()
    finally:
        dialog.deleteLater()

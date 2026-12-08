"""Native search and selection for formula and result units."""

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
)

from .unit_catalog import CatalogEntry, KIND_LABELS, normalized_query, unit_catalog


class CatalogDialog(QDialog):
    chosen = Signal(str)
    reset_requested = Signal()
    restore_requested = Signal()
    base_requested = Signal()
    favorite_requested = Signal(str)

    def __init__(
        self, parent, title: str, entries: tuple[CatalogEntry, ...], *,
        result_source: str | None = None, can_restore: bool = False, base_source: str | None = None,
        cell_override: bool = False,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(565, 450)
        self._entries = entries
        self.search = QLineEdit()
        self.search.setPlaceholderText("Символ, имя или алиас")
        self.category = QComboBox()
        self.prefixes = QCheckBox("Показывать приставки")
        self.prefixes.setVisible(any(entry.prefixed for entry in entries))
        self.prefixes.setChecked(result_source is not None)
        self.items = QListWidget()
        self.description = QLabel()
        self.description.setTextFormat(Qt.TextFormat.PlainText)
        self.description.setWordWrap(True)
        self.manual = QLineEdit() if result_source is not None else None
        form = QFormLayout(self)
        form.addRow("Поиск", self.search)
        form.addRow("Категория", self.category)
        form.addRow(self.prefixes)
        form.addRow(self.items)
        form.addRow(self.description)
        if self.manual is not None:
            self.manual.setText(result_source)
            self.manual.setPlaceholderText("Например, kg*m/s^2")
            form.addRow("Целевая единица", self.manual)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.apply = buttons.addButton("Выбрать", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self._choose)
        self.favorite = buttons.addButton('В избранное', QDialogButtonBox.ButtonRole.ActionRole)
        self.favorite.clicked.connect(self._favorite)
        self.favorite.setVisible(any(entry.kind is not None for entry in entries))
        if self.manual is not None:
            reset = buttons.addButton("Сбросить единицу элемента" if cell_override else "Автоматически",
                                      QDialogButtonBox.ButtonRole.ResetRole)
            reset.clicked.connect(self._reset)
            reset.setToolTip("Использовать общую или автоматическую единицу" if cell_override else
                             "Убрать явно выбранную единицу и использовать настройки представления")
            self.base_button = buttons.addButton('Базовые единицы СИ', QDialogButtonBox.ButtonRole.ActionRole)
            self.base_button.setEnabled(bool(base_source))
            self.base_button.setToolTip(base_source or 'Базовое представление недоступно')
            self.base_button.clicked.connect(lambda: (self.accept(), self.base_requested.emit()))
            restore = buttons.addButton("Предыдущая единица", QDialogButtonBox.ButtonRole.ActionRole)
            restore.setEnabled(can_restore)
            restore.clicked.connect(self._restore)
            self.manual.textChanged.connect(self._update_apply)
            self.manual.returnPressed.connect(self._choose)
        form.addRow(buttons)
        self.search.textChanged.connect(self._filter)
        self.category.currentTextChanged.connect(self._filter)
        self.prefixes.toggled.connect(self._filter)
        self.items.currentItemChanged.connect(self._selected)
        self.items.itemDoubleClicked.connect(self._choose)
        self.search.returnPressed.connect(self._choose)
        self.set_entries(entries)
        self.search.setFocus()

    def set_entries(self, entries: tuple[CatalogEntry, ...]) -> None:
        self._entries = entries
        selected = self.category.currentText()
        self.category.blockSignals(True)
        self.category.clear()
        self.category.addItems(("Все", *sorted({entry.category for entry in entries})))
        self.category.setCurrentIndex(max(0, self.category.findText(selected)))
        self.category.blockSignals(False)
        self._filter()

    @Slot(object)
    def update_unit_catalog(self, custom: tuple) -> None:
        self.set_entries(unit_catalog(custom))

    def _filter(self, *_: object) -> None:
        query = normalized_query(self.search.text().strip())
        category = self.category.currentText()
        self.items.clear()
        entries = [
            entry for entry in self._entries if category in ("Все", entry.category)
            and (entry.current or not entry.prefixed or query or self.prefixes.isChecked()) and entry.matches(query)
        ]
        groups = {entry.base_identifier or entry.identifier: i for i,entry in reversed(tuple(enumerate(self._entries)))}
        exact = {entry.base_identifier or entry.identifier for entry in entries if query in (entry.symbol,entry.identifier,*entry.aliases)} if query else set()
        entries.sort(key=lambda entry: (bool(query) and (entry.base_identifier or entry.identifier) not in exact,
            groups[entry.base_identifier or entry.identifier], entry.prefixed, entry.prefix_rank, entry.identifier))
        for entry in entries:
            item = QListWidgetItem(f"{entry.symbol}    {entry.title}    [{entry.identifier}]")
            item.setData(Qt.ItemDataRole.UserRole, entry)
            self.items.addItem(item)
        if self.items.count() and self.manual is None:
            self.items.setCurrentRow(0)
        self._update_apply()

    def _selected(self, item: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        if item is None:
            self.description.clear()
        else:
            entry = item.data(Qt.ItemDataRole.UserRole)
            kind = KIND_LABELS.get(entry.kind, "")
            self.description.setText(entry.description or f"{entry.category} · {kind}")
            if self.manual is not None:
                self.manual.setText(entry.identifier)
        self._update_apply()

    def _update_apply(self, *_: object) -> None:
        available = bool(self.manual.text().strip()) if self.manual is not None else self.items.currentItem() is not None
        self.apply.setEnabled(available)
        self.favorite.setEnabled(available)

    def _favorite(self):
        source = self.manual.text().strip() if self.manual is not None else (
            self.items.currentItem().data(Qt.ItemDataRole.UserRole).identifier if self.items.currentItem() else '')
        if source:
            self.favorite_requested.emit(source)

    def _choose(self, *_: object) -> None:
        if not self.isVisible():
            return
        if self.manual is not None:
            source = self.manual.text().strip()
        elif (item := self.items.currentItem()) is not None:
            source = item.data(Qt.ItemDataRole.UserRole).identifier
        else:
            return
        if source:
            self.accept()
            self.chosen.emit(source)

    def _reset(self) -> None:
        self.accept()
        self.reset_requested.emit()

    def _restore(self) -> None:
        self.accept()
        self.restore_requested.emit()

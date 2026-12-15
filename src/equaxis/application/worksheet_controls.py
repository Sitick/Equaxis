"""Shared navigation actions; document settings and transient view state stay separate."""

from dataclasses import replace
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QSignalBlocker, QTimer
from PySide6.QtWidgets import QAbstractSpinBox, QDialog, QDoubleSpinBox, QInputDialog

from equaxis.qt_dialogs import APPLY_TEXT
from equaxis.worksheet.settings import GridSettings

from .grid_dialog import GridDialog

if TYPE_CHECKING:
    from .main_window import MainWindow


class WorksheetControls(QObject):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__(window)
        view = window.view
        self.grid_action = window._action("grid", "Сетка", self._toggle_grid)
        self.snap_action = window._action("snap", "Привязка", self._toggle_snap)
        self.grid_action.setCheckable(True)
        self.snap_action.setCheckable(True)
        self.settings_action = window._action("grid_settings", "Настройки сетки…", self.show_grid_settings)
        self.zoom_in = window._action("zoom_in", "+", lambda: self._zoom_by(1.2), "Ctrl+Alt++")
        self.zoom_out = window._action("zoom_out", "−", lambda: self._zoom_by(1 / 1.2), "Ctrl+Alt+-")
        self.zoom_reset = window._action("zoom_reset", "100%", self._reset_zoom, "Ctrl+Alt+0")
        self.zoom_input = window._action("zoom_input", "Масштаб…", self._input_zoom)
        self.fit_action = window._action("show_all", "Показать всё", self._show_all, "Ctrl+Alt+A")
        self.active_action = window._action("center_active", "К выбранной формуле", self._center_active)
        self.active_action.setEnabled(False)
        window.home_action.setShortcut("Ctrl+Alt+Home")
        # Keep keyboard navigation distinct from the editor's Ctrl+Home, Ctrl+M, Ctrl+U.
        self.grid_action.setShortcut("Ctrl+Alt+G")
        self.snap_action.setShortcut("Ctrl+Alt+S")
        self.actions = [window.home_action, self.grid_action, self.snap_action, self.settings_action,
                        self.zoom_out, self.zoom_in, self.zoom_reset, self.fit_action, self.active_action]
        window.menus["Вид"].addActions([*self.actions[1:], self.zoom_input])
        self.percent = QDoubleSpinBox()
        self.percent.setObjectName("worksheet.zoom_percent")
        self.percent.setAccessibleName("Масштаб расчётного листа")
        self.percent.setRange(10, 800)
        self.percent.setDecimals(1)
        self.percent.setSuffix(" %")
        self.percent.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.percent.setKeyboardTracking(False)
        self.percent.setValue(100)
        self.percent.setFixedWidth(90)
        self.percent.valueChanged.connect(lambda value: self._set_zoom(value / 100))
        self.percent.editingFinished.connect(window._focus_editor)
        view.zoom_changed.connect(self._zoom_changed)
        view.navigation_issue.connect(window.statusBar().showMessage)
        view.pointer_changed.connect(self._pointer_changed)
        self.sync_grid()

    @property
    def window(self) -> "MainWindow":
        return self.parent()

    def set_grid(self, grid: GridSettings) -> None:
        if grid.step_mm != self.window.document.grid.step_mm:
            self.window.session.set_settings("Изменить шаг сетки", grid_step_mm=grid.step_mm)
        self.window.document = replace(self.window.document, grid=grid)
        self.window.view.set_grid(grid)
        self.sync_grid()
        self.window._sync_context()
        self.window._notify_change()

    def sync_grid(self) -> None:
        self.grid_action.setChecked(self.window.document.grid.visible)
        self.snap_action.setChecked(self.window.document.grid.snap)

    def _toggle_grid(self, checked: bool) -> None:
        self.set_grid(replace(self.window.document.grid, visible=checked))
        self.window._focus_editor()

    def _toggle_snap(self, checked: bool) -> None:
        self.set_grid(replace(self.window.document.grid, snap=checked))
        self.window._focus_editor()

    def show_grid_settings(self) -> None:
        original = self.window.document.grid
        dialog = GridDialog(original, self.window)
        dialog.preview.connect(self.window.view.set_grid)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.set_grid(dialog.grid)
        else:
            self.window.view.set_grid(original)
        dialog.deleteLater()
        self.window.activateWindow()
        self.window._focus_editor()
        QTimer.singleShot(0, self, self.window._focus_editor)

    def _set_zoom(self, zoom: float) -> None:
        self.window.view.set_zoom(zoom)

    def _zoom_by(self, factor: float) -> None:
        self.window.view.zoom_by(factor)
        self.window._focus_editor()

    def _reset_zoom(self) -> None:
        self._set_zoom(1.0)
        self.window._focus_editor()

    def _zoom_changed(self, zoom: float) -> None:
        with QSignalBlocker(self.percent):
            self.percent.setValue(zoom * 100)
        self.zoom_in.setEnabled(zoom < 8)
        self.zoom_out.setEnabled(zoom > 0.1)

    def _input_zoom(self) -> None:
        dialog = QInputDialog(self.window)
        dialog.setWindowTitle("Масштаб листа")
        dialog.setLabelText("Масштаб, %")
        dialog.setInputMode(QInputDialog.InputMode.DoubleInput)
        dialog.setDoubleRange(10, 800)
        dialog.setDoubleDecimals(1)
        dialog.setDoubleValue(self.window.view.zoom * 100)
        dialog.setOkButtonText(APPLY_TEXT)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._set_zoom(dialog.doubleValue() / 100)
        dialog.deleteLater()
        self.window._focus_editor()

    def _show_all(self) -> None:
        self.window.view.show_all()
        self.window._focus_editor()

    def _center_active(self) -> None:
        if self.window.session.selected_id is not None:
            self.window.view.center_region(self.window.session.selected_id)
            self.window._focus_editor()

    def _pointer_changed(self, position, snapped) -> None:
        self.window.statusBar().showMessage(
            f"Курсор: {position.x_mm:.3f}; {position.y_mm:.3f} мм · "
            f"Опорная точка: {snapped.x_mm:.3f}; {snapped.y_mm:.3f} мм")

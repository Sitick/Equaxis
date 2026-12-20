"""Clipboard and file commands for the plot under the context menu."""

from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QLabel, QMessageBox, QSpinBox,
)

from equaxis.qt_dialogs import parameter_buttons
from equaxis.worksheet.image_item import copy_image_to_clipboard
from equaxis.worksheet.plot_export import DEFAULT_IMAGE_SIDE, MAX_IMAGE_SIDE, PlotImage
from equaxis.worksheet.plot_item import VectorPlotItem


def add_plot_output_actions(menu, window, item: VectorPlotItem) -> None:
    key = item.region.id
    available = item.displayed_calculation() is not None
    menu.addAction("Копировать график как изображение", lambda: _copy(window, key)).setEnabled(available)
    menu.addAction("Экспортировать график…", lambda: _export(window, key)).setEnabled(available)


def _capture(window, key: str) -> PlotImage | None:
    item = window.view.items_by_id.get(key)
    plot = PlotImage.capture(item) if isinstance(item, VectorPlotItem) else None
    if plot is None:
        window.statusBar().showMessage("Нет отображаемого графика.", 8000)
    return plot


def _copy(window, key: str) -> None:
    if (plot := _capture(window, key)) is None:
        return
    try:
        image = plot.raster(plot.width_for_long_side(DEFAULT_IMAGE_SIDE))
        copy_image_to_clipboard(image)
    except (OSError, RuntimeError, ValueError) as error:
        window.statusBar().showMessage(str(error), 8000)
    else:
        window.statusBar().showMessage("Изображение графика скопировано.", 4000)


def _options(window, plot: PlotImage):
    dialog = QDialog(window)
    dialog.setWindowTitle("Экспорт графика")
    dialog.setObjectName("plotExportOptions")
    layout = QFormLayout(dialog)
    format_box = QComboBox()
    format_box.addItems(("PNG", "SVG"))
    width = QSpinBox()
    width.setRange(1, plot.width_for_long_side(MAX_IMAGE_SIDE))
    width.setValue(plot.width_for_long_side(DEFAULT_IMAGE_SIDE))
    width.setSuffix(" пикс.")
    height = QLabel()

    def update_height(value):
        height.setText(f"{plot.height_for_width(value)} пикс.")

    update_height(width.value())
    width.valueChanged.connect(update_height)
    layout.addRow("Формат", format_box)
    layout.addRow("Ширина", width)
    layout.addRow("Высота", height)

    def update_format(index):
        layout.setRowVisible(width, index == 0)
        layout.setRowVisible(height, index == 0)

    format_box.currentIndexChanged.connect(update_format)
    buttons = parameter_buttons("Продолжить…")
    layout.addRow(buttons)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    try:
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return ("svg" if format_box.currentIndex() else "png", width.value())
        return None
    finally:
        dialog.deleteLater()


def _destination(window, format: str) -> Path | None:
    dialog = QFileDialog(window, "Сохранить график", "", f"{format.upper()} (*.{format})")
    dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
    dialog.setDefaultSuffix(format)
    dialog.selectFile(f"График.{format}")
    try:
        return Path(dialog.selectedFiles()[0]) if dialog.exec() == QDialog.DialogCode.Accepted else None
    finally:
        dialog.deleteLater()


def _export(window, key: str) -> None:
    if (plot := _capture(window, key)) is None or (options := _options(window, plot)) is None:
        return
    format, width = options
    if (destination := _destination(window, format)) is None:
        return
    try:
        if destination.suffix.lower() != f".{format}":
            raise ValueError(f"Имя файла должно заканчиваться на .{format}.")
        plot.write(destination, format, width=width)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        QMessageBox.warning(window, "Не удалось экспортировать график", str(error))
    else:
        window.statusBar().showMessage(f"График сохранён · {destination.name}", 4000)

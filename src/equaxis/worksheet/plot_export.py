"""Render a displayed plot in a private scene without changing worksheet state."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QIODevice, QRectF, QSaveFile, QSize
from PySide6.QtGui import QFont, QImage, QPainter, QPalette

from .calculation import RegionResult
from .geometry import DISPLAY_UNITS_PER_MM
from .plot import PlotRegion, PlotViewState
from .plot_item import VectorPlotItem
from .printing import paper_view
from .regions import Position


PlotFormat = Literal["png", "svg"]
DEFAULT_IMAGE_SIDE = 1200
MAX_IMAGE_SIDE = 4096


def _paint(plot: VectorPlotItem, device, target: QRectF) -> None:
    bounds = plot.boundingRect()
    scale = min(target.width() / bounds.width(), target.height() / bounds.height()) / DISPLAY_UNITS_PER_MM
    plot.set_paper_resolution(scale, scale)
    painter = QPainter()
    if not painter.begin(device):
        raise OSError("Не удалось начать формирование изображения графика.")
    try:
        plot.scene().render(painter, target, bounds)
    finally:
        finished = painter.end()
    if not finished:
        raise OSError("Не удалось завершить формирование изображения графика.")


def _paint_svg(plot: VectorPlotItem, output: QSaveFile) -> None:
    from PySide6.QtSvg import QSvgGenerator

    # SVG 1.1 preserves Qt's clipping of curves to the plot's ViewBox.
    generator = QSvgGenerator(QSvgGenerator.SvgVersion.Svg11)
    generator.setOutputDevice(output)
    generator.setResolution(96)
    bounds = plot.boundingRect()
    target = QRectF(0, 0, bounds.width() * DISPLAY_UNITS_PER_MM, bounds.height() * DISPLAY_UNITS_PER_MM)
    generator.setSize(target.size().toSize())
    generator.setViewBox(target)
    for _, curve, _ in plot.visible_curves():
        # A continuous vector path keeps large curves compact and preserves dash cadence.
        curve.curve.setSegmentedLineMode("off")
    _paint(plot, generator, target)


@dataclass(frozen=True)
class PlotImage:
    region: PlotRegion
    result: RegionResult
    ranges: tuple[tuple[float, float], tuple[float, float]]
    font: QFont

    @classmethod
    def capture(cls, item: VectorPlotItem) -> "PlotImage | None":
        if (result := item.displayed_calculation()) is None:
            return None
        region = item.region
        appearance = region.appearance
        if appearance.antialias is None:
            appearance = replace(appearance, antialias=item.view.plot_antialias)
        region = replace(region, position=Position(), appearance=appearance, view_state=PlotViewState())
        # Ranges are already in the displayed units and, where applicable, log coordinates.
        (left, right), (bottom, top) = item.view_box.viewRange()
        return cls(region, result, ((left, right), (bottom, top)), item.view.font())

    def height_for_width(self, width: int) -> int:
        return max(1, round(width * self.region.height_mm / self.region.width_mm))

    def width_for_long_side(self, length: int) -> int:
        return max(1, int(length * self.region.width_mm / max(self.region.width_mm, self.region.height_mm)))

    @contextmanager
    def _render_plot(self):
        view = paper_view(font=self.font)
        scene = view.scene()
        plot = VectorPlotItem(self.region, view, paper=True, paper_contrast=False)
        scene.addItem(plot)
        scene.setSceneRect(plot.boundingRect())
        try:
            plot.set_calculation(self.result)
            if not plot.plot.isVisible():
                raise ValueError("Не удалось подготовить график для экспорта.")
            x_range, y_range = self.ranges
            plot.view_box.setRange(xRange=x_range, yRange=y_range, padding=0)
            plot.view_box.prepareForPaint()
            yield plot
        finally:
            plot.dispose()
            scene.removeItem(plot)

    def raster(self, width: int) -> QImage:
        size = QSize(width, self.height_for_width(width))
        if not (1 <= size.width() <= MAX_IMAGE_SIDE and 1 <= size.height() <= MAX_IMAGE_SIDE):
            raise ValueError("Размер изображения графика вне допустимых границ.")
        image = QImage(size, QImage.Format.Format_RGB32)
        if image.isNull():
            raise OSError("Не удалось создать изображение графика.")
        with self._render_plot() as plot:
            image.fill(plot.view.palette().color(QPalette.ColorRole.Base))
            _paint(plot, image, QRectF(image.rect()))
        return image

    def write(self, path: Path, format: PlotFormat, *, width: int) -> None:
        output = QSaveFile(str(path))
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            raise OSError(output.errorString())
        try:
            if format == "png":
                if not self.raster(width).save(output, "PNG"):
                    raise OSError("Не удалось записать изображение графика.")
            elif format == "svg":
                with self._render_plot() as plot:
                    _paint_svg(plot, output)
            else:
                raise ValueError("Неизвестный формат экспорта графика.")
            if not output.commit():
                raise OSError(output.errorString())
        finally:
            if output.isOpen():
                output.cancelWriting()
                output.commit()

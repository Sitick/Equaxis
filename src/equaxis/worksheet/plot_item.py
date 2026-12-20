"""PyQtGraph representation in the worksheet's existing graphics scene."""

import logging
from dataclasses import replace
from hashlib import blake2b
from math import isfinite, log10

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPalette, QPen, QPicture
from PySide6.QtWidgets import QGraphicsGridLayout, QGraphicsItem

from .calculation import RegionResult, ResultPhase
from .geometry import DISPLAY_UNITS_PER_MM
from equaxis.engine.presentation import UnitPresentation
from equaxis.engine.presentation_text import unit_text
from equaxis.units.display import base_unit_source
from equaxis.units.parser import parse_unit, parse_unit_syntax
from equaxis.math_editor.unit_catalog import catalog_registry

from .paper_colors import paper_foreground
from .plot import CurveSeries, CurveStyle, NamedSeries, PlotPin, PlotViewRange, VectorSeries, curve_labels, series_key
from .plot_inspection import PlotSample, nearest_sample, paint_inspection


_LOGGER = logging.getLogger(__name__)
_PENDING = (ResultPhase.RUNNING, ResultPhase.STALE)
_PICK_RADIUS = 12  # Logical viewport pixels, independent of worksheet zoom.
_STATUS = {
    ResultPhase.NOT_CALCULATED: "Ожидает вычисления",
    ResultPhase.RUNNING: "Вычисляется…",
    ResultPhase.STALE: "График устарел · F9",
    ResultPhase.ERROR: "Ошибка графика",
    ResultPhase.STOPPED: "Вычисление остановлено",
}
_LIGHT_COLORS = ("#1e59a7", "#b43127", "#197643", "#7942a1", "#945015", "#007a86",
                 "#9e356d", "#464b9d", "#598014", "#1a6975", "#a54814", "#604670")
_DARK_COLORS = ("#74afff", "#ff8c7c", "#62d594", "#c5a0ff", "#ffb976", "#54d2df",
                "#fc8fbc", "#a7adff", "#c2cf72", "#6dbdc8", "#ffc457", "#d9a8d7")
_PEN_STYLES = {"solid": Qt.PenStyle.SolidLine, "dash": Qt.PenStyle.DashLine,
               "dot": Qt.PenStyle.DotLine, "dash_dot": Qt.PenStyle.DashDotLine}
_SYMBOLS = {"circle": "o", "square": "s", "triangle": "t1", "cross": "+"}
_NO_LOG_POINTS = "Нет точек с положительными координатами на логарифмических осях"
_KEY_HINT = "Enter · настройки, Esc · снять фиксацию\n+/− · масштаб, стрелки · сдвиг, Ctrl+Shift+R · восстановить диапазоны"


class _PaperPinItem(QGraphicsItem):
    def __init__(self, plot):
        super().__init__(plot)
        self.plot = plot
        self.setZValue(1)

    def boundingRect(self):
        return self.plot.boundingRect()

    def begin_geometry_change(self):
        self.prepareGeometryChange()

    def paint(self, painter, option, widget=None):
        plot = self.plot
        sample = plot.pinned_sample
        if sample is None or not plot.plot.isVisible():
            return
        point = plot._sample_point(sample)
        if point is None:
            return
        palette = plot.view.palette()
        color = plot._curve_color(sample.curve_id) if isinstance(plot.region.series, CurveSeries) else palette.color(
            QPalette.ColorRole.Highlight)
        scene = plot.view_box.sceneBoundingRect()
        bounds = QRectF(self.mapFromScene(scene.topLeft()) * DISPLAY_UNITS_PER_MM,
                        self.mapFromScene(scene.bottomRight()) * DISPLAY_UNITS_PER_MM)
        marker = self.mapFromScene(plot.view_box.mapViewToScene(point)) * DISPLAY_UNITS_PER_MM
        painter.save()
        painter.scale(1 / DISPLAY_UNITS_PER_MM, 1 / DISPLAY_UNITS_PER_MM)
        paint_inspection(painter, bounds, palette, plot.view.font(), marker=marker, pinned=True,
                         color=color, lines=plot.inspection_lines())
        painter.restore()


class VectorPlotItem(QGraphicsItem):
    def __init__(self, region, view, *, paper=False, paper_contrast=True):
        super().__init__()
        # Load the optional GUI renderer only when the document needs a plot.
        import pyqtgraph as pg
        from .plot_grid import PlotAxisItem, PlotGrid

        self.view = view
        self.paper = paper
        self._paper_contrast = paper and paper_contrast
        self._paper_resolution = None
        self.region = region
        self.calculation = RegionResult(region.id)
        self.sample_summary = ""
        self.status = ""
        self.previewing = False
        self.hover_position: QPointF | None = None
        self.hover_sample: PlotSample | None = None
        self.pinned_sample: PlotSample | None = None
        self.missing_pin = False
        self._display_axes = None
        self._axis_units = (("", 1.0), ("", 1.0))
        self._pan_axes: set[int] = set()
        self._display_record = None
        self._render_failed = False
        self._rendered_points = None
        self._curve_items = {}
        self._curve_points = {}
        self._styles = {}
        self._physical = {}
        self._fallback_symbols = {}
        self._log_axes = (False, False)
        self._display_units = "", ""
        self._plot_type = pg.PlotDataItem
        self.setFlag(self.GraphicsItemFlag.ItemClipsChildrenToShape)
        self.plot = pg.GraphicsWidget(parent=self)
        self.plot.hide()
        self.plot.setScale(1 / DISPLAY_UNITS_PER_MM)
        layout = QGraphicsGridLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.plot.setLayout(layout)
        self.view_box = pg.ViewBox(enableMenu=False, enableMouse=False)
        layout.addItem(self.view_box, 0, 1)
        self.axes = (PlotAxisItem("left", paper=paper), PlotAxisItem("bottom", paper=paper))
        for axis, row, column in zip(self.axes, (0, 1), (0, 1), strict=True):
            axis.linkToView(self.view_box)
            axis.enableAutoSIPrefix(False)
            axis.setStyle(hideOverlappingLabels=False)
            layout.addItem(axis, row, column)
        self.grid = PlotGrid(self)
        # Axis labels can resize the plot after the first paint in the worksheet scene.
        self.view_box.sigResized.connect(self.view_box.prepareForPaint)
        self._single_curve = pg.PlotDataItem()
        self.curve = self._single_curve
        self._paper_pin = _PaperPinItem(self) if self.paper else None
        self._attach_curve(self._single_curve)
        self.set_region(region)
        self.set_calculation(self.calculation)
        self.apply_palette()
        self._restore_view()

    def boundingRect(self):
        return QRectF(0, 0, self.region.width_mm, self.region.height_mm)

    def plot_bounds(self) -> QRectF:
        return self.view.viewportTransform().mapRect(self.view_box.sceneBoundingRect())

    def plot_contains(self, position: QPointF) -> bool:
        return self.plot.isVisible() and self.plot_bounds().contains(position)

    def visible_curves(self):
        if isinstance(self.region.series, CurveSeries):
            for model in self.region.series.curves:
                curve = self._curve_items[model.id]
                if curve.isVisible():
                    yield model.id, curve, self._physical.get(model.id)
        elif self._single_curve.isVisible():
            yield self.region.id, self._single_curve, self._physical.get(self.region.id)

    def _view_point(self, position):
        return self.view_box.mapSceneToView(self.view.document_point(position))

    def _pick_sample(self, position: QPointF) -> PlotSample | None:
        if not self.plot_contains(position):
            return None
        return nearest_sample(self.visible_curves(), self._view_point(position), self.view_box.viewRange(),
                              self.plot_bounds().size(), radius=_PICK_RADIUS)

    def set_hover(self, position: QPointF | None) -> None:
        sample = self._pick_sample(position) if position is not None and self.pinned_sample is None else None
        if (position, sample) != (self.hover_position, self.hover_sample):
            self.hover_position, self.hover_sample = position, sample
            if self.pinned_sample is None:
                self.update()

    def clear_pin(self) -> bool:
        if self.region.view_state.pin is None:
            return False
        self.pinned_sample = None
        self.set_hover(self.hover_position)
        self.update()
        self._persist_view(replace(self.region.view_state, pin=None))
        return True

    def toggle_pin(self, position: QPointF) -> None:
        if not self.clear_pin() and not self.previewing and (
            sample := self._pick_sample(position)
        ) is not None:
            self.pinned_sample = sample
            unit, scale = self._axis_units[0]
            canonical_x = sample.x * scale
            if not isfinite(canonical_x):
                self.pinned_sample = None
                return
            self._persist_view(replace(self.region.view_state, pin=PlotPin(sample.curve_id, canonical_x, unit)))
            self.update()

    def _refresh_inspection(self, phase):
        pin = self.region.view_state.pin
        self.missing_pin = False
        if pin is None:
            self.pinned_sample = None
        elif pin.curve_id not in (self._curve_items if isinstance(self.region.series, CurveSeries) else (self.region.id,)):
            self.pinned_sample = None
            self.missing_pin = True
        elif phase in (ResultPhase.SUCCESS, ResultPhase.ERROR):
            sample = None
            unit, scale = self._axis_units[0]
            if phase == ResultPhase.SUCCESS and pin.unit == unit:
                curves = (entry for entry in self.visible_curves() if entry[0] == pin.curve_id)
                sample = nearest_sample(curves, QPointF(pin.x / scale, 0), self.view_box.viewRange(),
                                        self.plot_bounds().size(), x_only=True)
            if sample != self.pinned_sample:
                self.pinned_sample = sample
            self.missing_pin = sample is None
        self.set_hover(self.hover_position)
        if self._paper_pin is not None:
            self._paper_pin.update()

    def _sample_point(self, sample):
        x, y = sample.x, sample.y
        if (self._log_axes[0] and x <= 0) or (self._log_axes[1] and y <= 0):
            return None
        return QPointF(log10(x) if self._log_axes[0] else x, log10(y) if self._log_axes[1] else y)

    def _persist_view(self, state):
        if not self.paper and state != self.region.view_state:
            self.view.plot_view_changed.emit(self.region.id, state)

    def _set_view_ranges(self, ranges, *, persist=True):
        if all(isfinite(lo) and isfinite(hi) and 0 < hi - lo < float("inf") for lo, hi in ranges):
            changed = {index for index, (before, after) in enumerate(zip(self.view_box.viewRange(), ranges, strict=True))
                       if tuple(before) != tuple(after)}
            if changed:
                self.view_box.setRange(**{("xRange", "yRange")[i]: ranges[i] for i in changed}, padding=0)
                self._pan_axes.update(changed)
                self.view_box.prepareForPaint()
                self.set_hover(self.hover_position)
                self.update()
        if persist:
            self.commit_view_ranges()

    def commit_view_ranges(self):
        indices = self._pan_axes
        self._pan_axes = set()
        try:
            state = self._capture_ranges(indices)
        except (ValueError, OverflowError):
            self._restore_view()
        else:
            self._persist_view(state)

    def _capture_ranges(self, indices):
        fields = {}
        visible = self.view_box.viewRange()
        for index in indices:
            unit, scale = self._axis_units[index]
            bounds = visible[index]
            if self._log_axes[index]:
                bounds = tuple(10**value for value in bounds)
            fields["xy"[index]] = PlotViewRange(*(value * scale for value in bounds), unit)
        return replace(self.region.view_state, **fields)

    def print_region(self):
        if self.calculation.phase == ResultPhase.SUCCESS and self.plot.isVisible():
            try:
                return replace(self.region, view_state=self._capture_ranges((0, 1)))
            except (ValueError, OverflowError):
                pass
        return self.region

    def displayed_calculation(self) -> RegionResult | None:
        return self._display_record if self.plot.isVisible() else None

    def zoom_at(self, position: QPointF, steps: float) -> None:
        center = self._view_point(position)
        factor = 1.2 ** -max(-4, min(4, steps))
        self._set_view_ranges(tuple(tuple(value + (offset - value) * factor for offset in axis)
                                    for axis, value in zip(self.view_box.viewRange(), (center.x(), center.y()), strict=True)))

    def pan_between(self, before: QPointF, after: QPointF) -> None:
        delta = self._view_point(before) - self._view_point(after)
        self._set_view_ranges(tuple((lo + step, hi + step)
                                    for (lo, hi), step in zip(self.view_box.viewRange(), (delta.x(), delta.y()), strict=True)),
                              persist=False)

    def pan_by_fraction(self, x, y) -> None:
        self._set_view_ranges(tuple((lo + (hi - lo) * step, hi + (hi - lo) * step)
                                    for (lo, hi), step in zip(self.view_box.viewRange(), (x, y), strict=True)))

    def reset_view(self, *, show_all=False) -> None:
        state = replace(self.region.view_state,
                        x="auto" if show_all and self.region.x_axis.minimum is not None else None,
                        y="auto" if show_all and self.region.y_axis.minimum is not None else None)
        self._restore_view(state)
        self._persist_view(state)

    def _restore_view(self, state=None) -> None:
        state = self.region.view_state if state is None else state
        for index, (axis, override) in enumerate(zip((self.region.x_axis, self.region.y_axis), (state.x, state.y), strict=True)):
            bounds = axis.view_range() if override != "auto" else None
            unit, scale = self._axis_units[index]
            if isinstance(override, PlotViewRange) and override.unit == unit:
                try:
                    bounds = type(axis)(axis.scale, override.minimum / scale, override.maximum / scale).view_range()
                except ValueError:
                    pass
            if bounds is None:
                self.view_box.enableAutoRange(axis=index)
            else:
                key = "xRange" if index == 0 else "yRange"
                self.view_box.setRange(**{key: bounds}, padding=0)
        self.view_box.prepareForPaint()
        self.set_hover(self.hover_position)
        self.update()

    def dispose(self):
        for axis in self.axes:
            axis.unlinkFromView()
        self.view_box.close()
        self._single_curve.clear()
        for curve in self._curve_items.values():
            curve.clear()
        self._curve_items.clear()
        self._curve_points.clear()
        self._physical.clear()
        self._fallback_symbols.clear()
        self._display_record = None
        self._rendered_points = None
        self.calculation = RegionResult(self.region.id)

    def set_region(self, region, box=None):
        before = self.region
        self.prepareGeometryChange()
        if self._paper_pin is not None:
            self._paper_pin.begin_geometry_change()
        self.region = region
        self.setPos(region.position.x_mm, region.position.y_mm)
        axes_changed = (before.x_axis, before.y_axis) != (region.x_axis, region.y_axis)
        scales = region.x_axis.scale == "log", region.y_axis.scale == "log"
        if scales != self._log_axes:
            self._log_axes = scales
            self._curve_points.clear()
            self._rendered_points = None
            for axis, logarithmic in zip(reversed(self.axes), scales, strict=True):
                axis.setLogMode(logarithmic)
                axis.setStyle(maxTextLevel=0 if logarithmic else 2)
        if series_key(before.series) != series_key(region.series):
            self._display_record = None
            self.set_calculation(RegionResult(region.id, phase=ResultPhase.STALE))
        elif self._render_failed or axes_changed or before.appearance != region.appearance or before.series != region.series:
            if self.previewing and self._display_record is not None:
                try:
                    self._apply_calculation(self._display_record)
                    self.setToolTip("Предыдущие данные · идёт пересчёт")
                except Exception:
                    self._show_render_error()
            else:
                self.set_calculation(self.calculation)
        else:
            try:
                self._layout_plot()
            except Exception:
                self._show_render_error()
            self.update()
        self.grid.update()
        if axes_changed or before.view_state != region.view_state:
            self._restore_view()
            self._refresh_inspection(self.calculation.phase)

    def _layout_plot(self):
        top = 7 if self.region.title else 2
        if self._legend_entries():
            top += 5
        left = 7 if self._axis_label(1) else 2
        bottom = (7 if self._axis_label(0) else 2) + (5 if self.sample_summary and not self.paper else 0)
        rect = self.boundingRect().adjusted(left, top, -3, -bottom)
        self.plot.setPos(rect.topLeft())
        self.plot.resize(rect.width() * DISPLAY_UNITS_PER_MM, rect.height() * DISPLAY_UNITS_PER_MM)
        if self.plot.isVisible():
            if self.paper:
                self._prepare_paper_axes()
            self.view_box.prepareForPaint()

    def _prepare_paper_axes(self):
        left, bottom = self.axes
        # While an uncalculated plot is hidden PyQtGraph reserves zero space
        # for its axes. Restore it and measure ticks before the first page paint.
        left.setWidth()
        bottom.setHeight()
        layout = self.plot.layout()
        layout.activate()
        self.view_box.prepareForPaint()
        surface = QPicture()
        with QPainter(surface) as painter:
            for axis in self.axes:
                axis.generateDrawSpecs(painter)
        layout.activate()

    def apply_palette(self):
        palette = self.view.palette()
        color = palette.color(QPalette.ColorRole.Text)
        for axis in self.axes:
            axis.setPen(QPen(color, 1) if self.paper else color)
            axis.setTextPen(color)
            font = QFont(self.view.font())
            font.setPixelSize(11)
            axis.setTickFont(font)
        self._apply_style(self.region.id, self._single_curve, CurveStyle(), palette.color(QPalette.ColorRole.Highlight))
        if isinstance(self.region.series, CurveSeries):
            for model in self.region.series.curves:
                if (curve := self._curve_items.get(model.id)) is not None:
                    self._apply_style(model.id, curve, model.style, self._curve_color(model.id))
        self.grid.update()
        self.update()

    def _curve_pen(self, color, style, *, cosmetic=True):
        pen = QPen(color)
        pen.setCosmetic(cosmetic)
        pen.setWidthF(style.width)
        pen.setStyle(_PEN_STYLES[style.line])
        return pen

    def _style_key(self, style, color):
        antialias = self.region.appearance.antialias
        if antialias is None:
            antialias = self.paper or self.view.plot_antialias
        return style, color.name(), antialias

    def set_paper_resolution(self, pen_scale: float, symbol_scale: float) -> None:
        resolution = pen_scale, symbol_scale
        if self._paper_resolution == resolution:
            return
        self._paper_resolution = resolution
        for _, curve, _ in self.visible_curves():
            # Cosmetic pens live in device pixels. PyQtGraph paints symbols
            # after resetting the world transform, so their scale is separate.
            pen = QPen(curve.opts["pen"])
            pen.setWidthF(pen.widthF() * pen_scale)
            curve.curve.setPen(pen)
            curve.scatter.setExportMode(True, {
                "resolutionScale": symbol_scale,
                "antialias": curve.opts["antialias"],
            })

    def _curve_options(self, identifier, style, color, antialias):
        return dict(pen=self._curve_pen(color, style), symbolPen=color, symbolBrush=color,
                    symbolSize=style.marker_size, antialias=antialias, useCache=False,
                    symbol=_SYMBOLS.get(style.marker, self._fallback_symbols.get(identifier)))

    def _apply_style(self, identifier, curve, style, color):
        appearance = self._style_key(style, color)
        if self._styles.get(curve) != appearance:
            curve.opts.update(self._curve_options(identifier, style, color, appearance[-1]))
            curve.updateItems()
            self._styles[curve] = appearance

    def _attach_curve(self, curve):
        # addItem can insert a top-level item into the live scene before parenting it.
        # Parent first so scene-change callbacks on the line and scatter also see this ViewBox.
        try:
            curve.setParentItem(self.view_box.innerSceneItem())
            self.view_box.addItem(curve)
            if any(item.getViewBox() is not self.view_box for item in (curve, curve.curve, curve.scatter)):
                raise RuntimeError("Plot curve did not attach to its ViewBox")
        except Exception:
            if curve.parentItem() is not None or curve.scene() is not None or curve in self.view_box.addedItems:
                self.view_box.removeItem(curve)
            raise

    def _sync_curves(self):
        series = self.region.series
        identifiers = tuple(curve.id for curve in series.curves) if isinstance(series, CurveSeries) else ()
        for identifier in self._curve_items.keys() - set(identifiers):
            curve = self._curve_items[identifier]
            self.view_box.removeItem(curve)
            del self._curve_items[identifier]
            self._curve_points.pop(identifier, None)
            self._physical.pop(identifier, None)
            self._fallback_symbols.pop(identifier, None)
            self._styles.pop(curve, None)
            curve.clear()
        for identifier in identifiers:
            if identifier not in self._curve_items:
                curve = self._plot_type()
                curve.hide()
                self._attach_curve(curve)
                self._curve_items[identifier] = curve
        if identifiers and self._single_curve.getOriginalDataset()[0] is not None:
            self._single_curve.clear()
            self._rendered_points = None
        self._single_curve.setVisible(not identifiers)
        self.curve = self._curve_items[identifiers[0]] if identifiers else self._single_curve

    def _curve_color(self, identifier):
        if isinstance(self.region.series, CurveSeries):
            style = next((model.style for model in self.region.series.curves if model.id == identifier), CurveStyle())
            if style.color:
                if self._paper_contrast:
                    return paper_foreground(style.color, QColor("white"), minimum=3)
                return QColor(style.color)
        dark = self.view.palette().color(QPalette.ColorRole.Base).lightness() < 128
        colors = _DARK_COLORS if dark else _LIGHT_COLORS
        slot = int.from_bytes(blake2b(identifier.encode(), digest_size=4).digest(), "big")
        variant, index = divmod(slot % (8 * len(colors)), len(colors))
        color = QColor(colors[index])
        if variant:
            hue, saturation, lightness, _ = color.getHsl()
            color.setHsl((hue + variant * 11) % 360, max(75, saturation - 12 * variant),
                         min(210, lightness + 6 * variant) if dark else max(70, lightness - 6 * variant))
        return color

    def _set_curve_data(self, identifier, curve, points, style, color):
        import numpy as np

        xy = np.frombuffer(points.data, dtype="<f8").reshape(-1, 2)
        connect = "all"
        validity = np.frombuffer(points.validity, dtype=bool) if points.validity is not None else None
        for index, logarithmic in enumerate(self._log_axes):
            if logarithmic:
                positive = xy[:, index] > 0
                validity = positive if validity is None else validity & positive
        if validity is not None and not validity.all():
            indices = np.flatnonzero(validity)
            xy = xy[indices]
            connect = np.zeros(len(xy), dtype=bool)
            connect[:-1] = np.diff(indices) == 1
        symbol = "o" if len(xy) == 1 else None
        if isinstance(connect, np.ndarray) and len(xy) > 1:
            isolated = ~(connect | np.roll(connect, 1))
            if isolated.any():
                symbol = np.where(isolated, "o", None)
        self._fallback_symbols[identifier] = symbol
        x, y = xy.T
        if any(self._log_axes):
            self._physical[identifier] = xy
            if self._log_axes[0]:
                x = np.log10(x)
            if self._log_axes[1]:
                y = np.log10(y)
        else:
            self._physical.pop(identifier, None)
        appearance = self._style_key(style, color)
        curve.setData(x, y, connect=connect, skipFiniteCheck=True,
                      **self._curve_options(identifier, style, color, appearance[-1]))
        self._styles[curve] = appearance
        return bool(len(xy))

    @staticmethod
    def _sample_text(points):
        valid = points.valid_count
        return f"Точек {valid:,} из {len(points):,} · пропущено {len(points) - valid:,}".replace(",", " ")

    def _set_curves(self, record):
        plot = record.plot_data
        results = {curve.id: curve for curve in plot.curves} if plot is not None else {}
        details, summary = [], []
        labels = curve_labels(self.region.series.curves)
        for index, (model, label) in enumerate(zip(self.region.series.curves, labels, strict=True), 1):
            curve = self._curve_items[model.id]
            result = results.get(model.id)
            points = result.points if result is not None else None
            if points is None:
                curve.hide()
                if record.phase not in (ResultPhase.RUNNING, ResultPhase.STALE) and model.id in self._curve_points:
                    curve.clear()
                    del self._curve_points[model.id]
                    self._physical.pop(model.id, None)
                    self._fallback_symbols.pop(model.id, None)
                if result is not None and result.diagnostic is not None:
                    summary.append(f"№{index}: {result.diagnostic.message}")
                    details.append(f"№{index} {label} · {result.diagnostic.message}")
                continue
            color = self._curve_color(model.id)
            if self._curve_points.get(model.id) != points:
                visible = self._set_curve_data(model.id, curve, points, model.style, color)
                self._curve_points[model.id] = points
            else:
                xy = self._physical.get(model.id)
                visible = xy is None or bool(len(xy))
                self._apply_style(model.id, curve, model.style, color)
            curve.setVisible(visible)
            if not visible:
                summary.append(f"№{index}: {_NO_LOG_POINTS}")
                details.append(f"№{index} {label} · {_NO_LOG_POINTS}")
                continue
            if points.validity is not None:
                description = self._sample_text(points)
                details.append(f"№{index} {label} · {description}")
                if len(labels) == 1:
                    summary.append(description)
        if plot is not None and plot.axes is not None:
            self._display_axes = plot.axes
            self._display_units = tuple(unit_text(UnitPresentation.from_syntax(parse_unit_syntax(axis.unit)))
                                        if axis.unit else "" for axis in plot.axes)
        else:
            self._display_axes = None
            self._display_units = "", ""
        return (summary[0] + (f" · ещё {len(summary) - 1}" if len(summary) > 1 else "") if summary else "",
                details)

    def _axis_label(self, index):
        label = self.region.y_label if index else self.region.x_label
        return ", ".join(filter(None, (label, self._display_units[index])))

    def _legend_entries(self):
        series = self.region.series
        if not self._render_failed and isinstance(series, CurveSeries) and series.legend and len(series.curves) > 1:
            return tuple(zip((curve.id for curve in series.curves), curve_labels(series.curves), strict=True))
        return ()

    def set_calculation(self, record, *, keep_previous=False):
        self.calculation = record
        if keep_previous and record.phase in _PENDING and self.plot.isVisible():
            if not self.previewing:
                self.previewing = True
                self.status = ""
                self.setToolTip("Предыдущие данные · идёт пересчёт")
                self.update()
            return
        self.previewing = False
        self._render_failed = False
        try:
            self._sync_curves()
            self._apply_calculation(record)
            self._refresh_inspection(record.phase)
        except Exception:
            self._show_render_error()
            self.update()

    def _show_render_error(self):
        _LOGGER.exception("Failed to update the plot graphics for region %s", self.region.id)
        self._render_failed = True
        self.previewing = False
        self.plot.hide()
        # A failed setData may have changed the item before raising. Reapply coordinates on recovery.
        self._rendered_points = None
        self._display_record = None
        self._curve_points.clear()
        self._physical.clear()
        self._fallback_symbols.clear()
        self._display_axes = self.pinned_sample = self.hover_sample = None
        self._axis_units = (("", 1.0), ("", 1.0))
        self._display_units = "", ""
        self.sample_summary = ""
        self.status = "Ошибка отображения графика"
        self.setToolTip(self.status + " · Подробности в журнале · F9 для повтора")

    def _apply_calculation(self, record):
        self._display_record = record
        if isinstance(self.region.series, CurveSeries):
            self.sample_summary, details = self._set_curves(record)
            if self._display_axes is not None:
                registry = catalog_registry(record.catalog, for_range=True)
                self._axis_units = tuple(
                    (base_unit_source(axis.dimension, axis.kind), float(parse_unit(axis.unit, registry=registry).scale))
                    if axis.unit else ("", 1.0) for axis in self._display_axes
                )
            visible = any(curve.isVisibleTo(self.plot) for curve in self._curve_items.values())
            self.plot.setVisible(visible)
            diagnostic = record.presentation.diagnostic if record.presentation is not None else None
            self.status = diagnostic.message if diagnostic is not None else _STATUS.get(record.phase, "")
            if details and not visible:
                self.status = self.sample_summary
            self.setToolTip("\n".join((*details, _KEY_HINT)) if details else self.status or _KEY_HINT)
            self._layout_plot()
            if record.phase == ResultPhase.SUCCESS:
                self._restore_view()
            self.update()
            return

        before = self._rendered_points
        self._display_axes = None
        self._axis_units = (("", 1.0), ("", 1.0))
        self._display_units = "", ""
        points = record.points
        style = CurveStyle()
        accent = self.view.palette().color(QPalette.ColorRole.Highlight)
        visible = points is not None
        if points is None:
            if before is not None and record.phase not in (ResultPhase.RUNNING, ResultPhase.STALE):
                self.curve.clear()
                self._rendered_points = None
        elif points != before:
            visible = self._set_curve_data(self.region.id, self.curve, points, style, accent)
            self._rendered_points = points
        else:
            xy = self._physical.get(self.region.id)
            visible = xy is None or bool(len(xy))
            self._apply_style(self.region.id, self.curve, style, accent)
        self.plot.setVisible(visible)
        summary = ""
        if points is not None and (points.validity is not None or not isinstance(self.region.series, NamedSeries | VectorSeries)):
            summary = self._sample_text(points)
        if summary != self.sample_summary:
            self.sample_summary = summary
            self._layout_plot()
        elif points is not None and points != before:
            # The worksheet uses QGraphicsScene, without PyQtGraph's paint signal.
            self.view_box.prepareForPaint()
        diagnostic = record.presentation.diagnostic if record.presentation is not None else None
        self.status = diagnostic.message if diagnostic is not None else _STATUS.get(record.phase, "")
        if points is not None and not visible:
            self.status = _NO_LOG_POINTS
        legacy = "" if isinstance(self.region.series, NamedSeries) else "Старый формат графика"
        self.setToolTip("\n".join(filter(None, (self.status or self.sample_summary, legacy, _KEY_HINT))))
        if record.phase == ResultPhase.SUCCESS:
            self._restore_view()
        self.update()

    def inspection_lines(self) -> list[str]:
        lines = ["Предыдущие данные"] if self.previewing else []
        if (sample := self.pinned_sample or self.hover_sample) is None:
            return lines
        series = self.region.series
        if isinstance(series, CurveSeries):
            labels = zip((curve.id for curve in series.curves), curve_labels(series.curves), strict=True)
            label = dict(labels).get(sample.curve_id, "Кривая")
        else:
            label = self.region.y_label or getattr(series, "y_variable", "") or self.region.title or "Кривая"
        lines.append(label + (" · закреплено" if self.pinned_sample is not None else ""))
        for axis, value, unit in zip("XY", (sample.x, sample.y), self._display_units, strict=True):
            value = format(value, ".8g")
            lines.append(f"{axis} = {value} {unit}".rstrip())
        return lines

    def draw_inspection(self, painter, viewport):
        if not self.plot.isVisible() or not (self.previewing or self.pinned_sample or self.hover_position is not None):
            return
        palette = self.view.palette()
        color = palette.color(QPalette.ColorRole.Highlight)
        marker = self.hover_position
        if (sample := self.pinned_sample or self.hover_sample) is not None and (point := self._sample_point(sample)) is not None:
            scene_point = self.view_box.mapViewToScene(point)
            marker = self.view.viewportTransform().map(scene_point)
            if isinstance(self.region.series, CurveSeries):
                color = self._curve_color(sample.curve_id)
        bounds = self.plot_bounds().intersected(QRectF(viewport))
        paint_inspection(painter, bounds, palette, self.view.font(), marker=marker,
                         pinned=self.pinned_sample is not None, color=color, lines=self.inspection_lines())

    def paint(self, painter, option, widget=None):
        palette = self.view.palette()
        bounds = self.boundingRect()
        painter.fillRect(bounds, palette.brush(QPalette.ColorRole.Base))
        if not self.paper:
            border = QPen(palette.color(QPalette.ColorRole.Mid))
            border.setCosmetic(True)
            painter.setPen(border)
            painter.drawRect(bounds)
        painter.setPen(palette.color(QPalette.ColorRole.Text))
        painter.save()
        painter.scale(1 / DISPLAY_UNITS_PER_MM, 1 / DISPLAY_UNITS_PER_MM)
        width, height = bounds.width() * DISPLAY_UNITS_PER_MM, bounds.height() * DISPLAY_UNITS_PER_MM
        font = QFont(self.view.font())
        font.setPixelSize(13)
        painter.setFont(font)
        center = Qt.AlignmentFlag.AlignCenter
        elide = Qt.TextElideMode.ElideRight
        painter.drawText(QRectF(8, 3, width - 16, 20), center,
                         painter.fontMetrics().elidedText(self.region.title, elide, round(width - 16)))
        sample_summary = "" if self.paper else self.sample_summary
        label_bottom = height - (19 if sample_summary else 0)
        painter.drawText(QRectF(22, label_bottom - 23, width - 30, 20), center,
                         painter.fontMetrics().elidedText(self._axis_label(0), elide, round(width - 30)))
        if self._axis_label(1):
            painter.save()
            painter.translate(0, height)
            painter.rotate(-90)
            painter.drawText(QRectF(8, 2, height - 16, 20), center,
                             painter.fontMetrics().elidedText(self._axis_label(1), elide, round(height - 16)))
            painter.restore()
        if self.status and not self.paper:
            status_rect = QRectF(30, 26, width - 60, height - 52)
            painter.drawText(status_rect, int(center) | int(Qt.TextFlag.TextWordWrap), self.status)
        elif sample_summary:
            font.setPixelSize(11)
            painter.setFont(font)
            painter.drawText(QRectF(8, height - 18, width - 16, 16), center,
                             painter.fontMetrics().elidedText(sample_summary, elide, round(width - 16)))
        if entries := self._legend_entries():
            self._paint_legend(painter, entries, width, palette)
        painter.restore()

    def _paint_legend(self, painter, entries, width, palette):
        y = 31 if self.region.title else 14
        x = 25
        metrics = painter.fontMetrics()
        for index, (identifier, label) in enumerate(entries):
            if x + 65 >= width:
                break
            span = min(130, round(width - x - 48))
            text = metrics.elidedText(label, Qt.TextElideMode.ElideRight, max(0, span - 18))
            style = self.region.series.curves[index].style
            painter.setPen(self._curve_pen(self._curve_color(identifier), style, cosmetic=not self.paper))
            painter.drawLine(round(x), y - 4, round(x + 12), y - 4)
            painter.setPen(palette.color(QPalette.ColorRole.Text))
            painter.drawText(round(x + 16), y, text)
            x += metrics.horizontalAdvance(text) + 32
        else:
            return
        painter.drawText(round(x), y, f"+{len(entries) - index}")

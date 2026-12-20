"""Lightweight formula items; one shared editor is owned by the application."""

from collections import deque
from dataclasses import fields, replace
from math import isclose
from time import monotonic, sleep

from PySide6.QtCore import QEvent, QLineF, QPoint, QPointF, QRect, QRectF, Qt, Signal, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPalette, QPen, QRegion, QTransform, QKeySequence
from PySide6.QtWidgets import QApplication, QGraphicsItem, QGraphicsRectItem, QGraphicsScene, QGraphicsView, QToolTip, QWidget, QGraphicsProxyWidget

from equaxis.engine import Diagnostic, EngineError
from equaxis.math_editor.cursor_layout import CursorGeometry
from equaxis.math_editor.diagnostic_location import diagnostic_text
from equaxis.math_editor.layout import (
    LayoutBox, layout_editable, layout_result, region_at, result_matrix_cell_at, source_layout_builder,
)
from equaxis.math_editor.model import solver_address
from equaxis.math_editor.renderer import paint_layout, paint_diagnostic

from .model import Worksheet
from .regions import MathRegion
from .plot import PlotRegion
from .plot_item import VectorPlotItem
from .image import ImageRegion
from .image_item import ImageItem
from .regions import Position
from .settings import GridSettings, MAX_COORDINATE_MM
from .geometry import DISPLAY_UNITS_PER_MM, MIN_ZOOM, MAX_ZOOM, snap_position, validate_zoom, visible_grid
from .calculation import RegionResult, ResultPhase
from .order import takes_part_in_calculation
from .text import TextRegion
from .text_item import TextItem
from .page_overlay import PageOverlay

MM_PER_UNIT = 1 / DISPLAY_UNITS_PER_MM
GUI_BATCH_SECONDS = 0.006
DISABLED_CALCULATION = "Вычисление отключено"


def formula_font() -> QFont:
    font = QFont("Cambria Math")
    font.setPixelSize(22)
    return font


def _layout_formula(node) -> LayoutBox:
    return layout_editable(node, formula_font())


SourceLayout = tuple[LayoutBox | None, Diagnostic | None]


def _formula_layout_key(region: MathRegion):
    return (region.source, region.structured_solvers) if region.draft is None else region.id


def _formula_source_layout(region: MathRegion, build, *, opening=False) -> SourceLayout:
    try:
        tree = region.tree_for_source_layout() if opening else region.tree
        return build(tree), None
    except EngineError as error:
        return None, error.diagnostic


def prepare_formula_layouts(document: Worksheet) -> dict[tuple[str, tuple[int, ...]] | str, SourceLayout]:
    """Prepare value-only source layouts without a widget or paint device."""
    layouts = {}
    seen_sources = set()
    build = source_layout_builder(formula_font())
    next_yield = monotonic() + GUI_BATCH_SECONDS
    for region in document.math_regions:
        if monotonic() >= next_yield:
            # Give the GUI thread a chance to acquire the GIL during a long
            # sequence of layouts, even when the shared metrics stay warm.
            sleep(0.001)
            next_yield = monotonic() + GUI_BATCH_SECONDS
        key = _formula_layout_key(region)
        if key not in layouts:
            layouts[key] = _formula_source_layout(region, build, opening=True)
        if region.enabled and region.draft is None and region.source not in seen_sources:
            seen_sources.add(region.source)
            # The controller will use this cached normalized source after the handoff.
            _ = region.mathematical_source
    return layouts


class FormulaItem(QGraphicsItem):
    def __init__(self, region: MathRegion, view: QGraphicsView, box: LayoutBox | None = None, *,
                 paper: bool = False, source_layout: SourceLayout | None = None) -> None:
        super().__init__()
        self.view = view
        self.paper = paper
        self.region = region
        self.box = None
        self.source_diagnostic = None
        self.calculation = RegionResult(region.id)
        self.result_box = None
        self.result_origin = QPointF()
        self._disabled_hint: QGraphicsRectItem | None = None
        self.set_region(region, box, source_layout=source_layout)

    def set_region(self, region: MathRegion, box: LayoutBox | None = None, *,
                   source_layout: SourceLayout | None = None) -> None:
        self.prepareGeometryChange()
        source_changed = (region.source, region.draft) != (self.region.source, self.region.draft)
        orientation_changed = region.display.vector_orientation != self.region.display.vector_orientation
        enabled_changed = region.enabled != self.region.enabled
        if source_changed and self.calculation.phase in (ResultPhase.SUCCESS, ResultPhase.ERROR, ResultPhase.INCOMPLETE):
            self.calculation = replace(self.calculation, phase=ResultPhase.STALE, address=None)
        if source_layout is not None:
            self.box, self.source_diagnostic = source_layout
        elif box is not None:
            self.box = box
            self.source_diagnostic = None
        elif self.box is None or source_changed or region.structured_solvers != self.region.structured_solvers:
            self.box, self.source_diagnostic = _formula_source_layout(region, _layout_formula)
        self.region = region
        if not region.enabled and not self.paper and self._disabled_hint is None:
            self._disabled_hint = QGraphicsRectItem(self)
            self._disabled_hint.setPen(QPen(Qt.PenStyle.NoPen))
            self._disabled_hint.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self._disabled_hint.setToolTip(DISABLED_CALCULATION)
        if self._disabled_hint is not None:
            self._disabled_hint.setRect(self._disabled_icon_rect())
            self._disabled_hint.setVisible(not region.enabled)
        if enabled_changed:
            self.set_calculation(RegionResult(region.id))
        elif source_changed or orientation_changed:
            self.set_calculation(self.calculation, relayout=orientation_changed)
        else:
            self.result_origin = self._result_origin()
        self.setPos(region.position.x_mm, region.position.y_mm)
        self._update_tooltip()
        self.update()

    @property
    def issue(self) -> str:
        if not self.region.enabled and self.source_diagnostic:
            return self.region.source
        return self.source_diagnostic.message if self.source_diagnostic else ""

    def _issue_font(self) -> QFont:
        font = self.view.font()
        font.setPixelSize(14)
        return font

    def _source_rect(self) -> QRectF:
        if self.box is None:
            if self.paper:
                metrics = QFontMetricsF(self._issue_font())
                return QRectF(0, 0, (metrics.horizontalAdvance(self.issue) + 4) * MM_PER_UNIT,
                              metrics.height() * MM_PER_UNIT)
            return QRectF(0, 0, 80, 10)
        return QRectF(0, 0, self.box.width * MM_PER_UNIT, self.box.height * MM_PER_UNIT)

    def _disabled_icon_rect(self) -> QRectF:
        source = self._source_rect()
        size = 10 * MM_PER_UNIT
        return QRectF(source.right() + 4 * MM_PER_UNIT, source.center().y() - size / 2, size, size)

    def boundingRect(self) -> QRectF:
        source = self._source_rect()
        if self.region.enabled:
            return source.united(self.result_rect())
        return source.united(self._disabled_icon_rect())

    def result_rect(self) -> QRectF:
        if self.result_box is None:
            return QRectF()
        return QRectF(self.result_origin * MM_PER_UNIT,
                      QPointF(self.result_origin.x() + self.result_box.width,
                              self.result_origin.y() + self.result_box.height) * MM_PER_UNIT)

    def result_cell_at(self, scene_position: QPointF) -> int | None:
        if self.result_box is None or self.calculation.phase != ResultPhase.SUCCESS:
            return None
        point = self.mapFromScene(scene_position) / MM_PER_UNIT - self.result_origin
        return result_matrix_cell_at(self.result_box, point)

    def solver_at(self, scene_position: QPointF):
        if self.box is None:
            return None
        point = self.mapFromScene(scene_position) / MM_PER_UNIT
        if not self.box.rect.contains(point):
            return None
        tree = self.region.tree
        geometry = CursorGeometry(tree, self.box)
        address = solver_address(tree, geometry.hit_test(point).address)
        if address is not None and geometry.region(address).contains(point):
            return address
        return None

    def _result_origin(self) -> QPointF:
        if self.box is not None and self.result_box is not None:
            return QPointF(self.box.width + 8, self.box.baseline - self.result_box.baseline)
        return QPointF()

    def set_calculation(self, record: RegionResult, *, relayout: bool = False) -> None:
        if not self.region.enabled:
            record = RegionResult(self.region.id)
        previous = self.calculation
        symbolic = self.region.symbolic_result
        if self.region.draft is None:
            symbolic_output = symbolic is not None
            source_output = symbolic_output or self.region.source.rstrip().endswith("=")
        else:
            kind = getattr(self.region.draft, "kind", None)
            symbolic_output = kind == "symbolic_result"
            source_output = kind in ("result", "symbolic_result")
        visible_result = (source_output and record.show_result and record.presentation is not None
                          and record.presentation.text is not None
                          and symbolic_output == (record.presentation.symbolic is not None))
        if visible_result and symbolic is not None and record.phase in (ResultPhase.STALE, ResultPhase.RUNNING):
            visible_result = symbolic.transformation is None and not record.presentation.symbolic.transformed
        origin = self._result_origin()
        visibility_changed = (self.result_box is not None) != visible_result
        if not relayout and record == previous and self.result_origin == origin and not visibility_changed:
            return
        layout_changed = relayout or visibility_changed or visible_result and record.presentation != previous.presentation
        if layout_changed or self.result_origin != origin:
            self.prepareGeometryChange()
        self.calculation = record
        if layout_changed:
            self.result_box = (
                layout_result(record.presentation, formula_font(), None if self.paper else self.view,
                              orientation=self.region.display.vector_orientation)
                if visible_result else None
            )
        self.result_origin = self._result_origin()
        self._update_tooltip()
        self.update()

    def _update_tooltip(self) -> None:
        record = self.calculation
        source = self.region.source
        parts = [source or "Незавершённая формула"]
        diagnostic = self.source_diagnostic or record.current_diagnostic
        if self.region.enabled and diagnostic is not None:
            parts.append(diagnostic_text(diagnostic, source))
        elif self.region.enabled:
            parts.append({
                ResultPhase.NOT_CALCULATED: "Двойной щелчок: редактировать",
                ResultPhase.RUNNING: "Вычисляется",
                ResultPhase.SUCCESS: "Вычислено",
                ResultPhase.ERROR: "Ошибка",
                ResultPhase.INCOMPLETE: "Незавершённое выражение",
                ResultPhase.STALE: "Устаревший результат — F9 для пересчёта",
                ResultPhase.STOPPED: "Вычисление остановлено",
            }[record.phase])
        if record.phase == ResultPhase.SUCCESS and record.presentation is not None:
            parts.append(record.presentation.missing_elements_text)
            if self.result_box is not None:
                parts.append(record.presentation.symbolic_notice)
                if record.presentation.approximate:
                    parts.append("Результат содержит приближённые значения, в том числе из предыдущих формул.")
        tip = "\n".join(filter(None, parts))
        if self.toolTip() != tip and QToolTip.isVisible() and QToolTip.text() == self.toolTip():
            QToolTip.hideText()
        self.setToolTip(tip)

    def paint(self, painter: QPainter, option, widget: QWidget | None = None) -> None:
        color = self.view.palette().color(QPalette.ColorRole.Text)
        if not self.region.enabled:
            color = self.view.palette().color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text)
            icon = self._disabled_icon_rect()
            for offset in (2, 6):
                painter.fillRect(QRectF(icon.left() + offset * MM_PER_UNIT, icon.top() + MM_PER_UNIT,
                                        2 * MM_PER_UNIT, 8 * MM_PER_UNIT), color)
        if self.box is None:
            painter.save()
            painter.scale(MM_PER_UNIT, MM_PER_UNIT)
            painter.setFont(self._issue_font())
            painter.setPen(color)
            bounds = self._source_rect()
            rect = QRectF(2, 0, bounds.width() / MM_PER_UNIT - 4, bounds.height() / MM_PER_UNIT)
            message = (self.issue if self.paper else
                       painter.fontMetrics().elidedText(self.issue, Qt.TextElideMode.ElideRight, int(rect.width())))
            painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, message)
            painter.restore()
            return
        painter.save()
        painter.scale(MM_PER_UNIT, MM_PER_UNIT)
        source_visible = self.paper or self.view.active_id != self.region.id
        if source_visible:
            paint_layout(painter, self.box, QPointF(), color, placeholders=not self.paper)
        record = self.calculation
        if self.result_box is not None:
            result_color = (self.view.palette().color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text)
                            if record.phase in (ResultPhase.STALE, ResultPhase.RUNNING) else color)
            paint_layout(painter, self.result_box, self.result_origin, result_color)
        if not self.paper and source_visible and record.phase == ResultPhase.ERROR and record.address is not None:
            if (rect := region_at(self.box, record.address)) is not None:
                paint_diagnostic(painter, QLineF(rect.left(), rect.bottom() - 0.8, rect.right(), rect.bottom() - 0.8), self.view.palette())
        painter.restore()

class WorksheetView(QGraphicsView):
    resize_started = Signal(str)
    plot_view_changed = Signal(str, object)
    resize_previewed = Signal(float, float, bool)
    resize_finished = Signal()
    results_applied = Signal()
    region_chosen = Signal(str)
    region_toggled = Signal(str)
    prepare_gesture = Signal()
    move_started = Signal()
    move_previewed = Signal(float, float, bool)
    move_finished = Signal()
    gesture_cancelled = Signal()
    marquee_started = Signal(bool)
    marquee_previewed = Signal(object)
    marquee_finished = Signal()
    edit_requested = Signal(str, object)
    result_unit_requested = Signal(str)
    result_cell_unit_requested = Signal(str, int)
    insertion_requested = Signal(object, bool)
    first_key = Signal(object)
    text_committed = Signal(str)
    escape_requested = Signal()
    viewport_changed = Signal()
    zoom_changed = Signal(float)
    pointer_changed = Signal(object, object)
    navigation_issue = Signal(str)

    def __init__(self, document: Worksheet, parent: QWidget | None = None, *, plot_antialias=True,
                 formula_layouts=None) -> None:
        super().__init__(parent)
        self._ready = False
        self._navigating = False
        self._zoom = 1.0
        self._pan_point: QPointF | None = None
        self._plot_pan: tuple[VectorPlotItem, QPointF] | None = None
        self._hovered_plot: VectorPlotItem | None = None
        self.plot_antialias = plot_antialias
        self._scroll_remainder = QPointF()
        self.active_id: str | None = None
        self.selected_id: str | None = None
        self.selected_ids: tuple[str, ...] = ()
        self._outlined_ids: set[str] = set()
        self.insertion: Position | None = None
        self.insertion_bypass = False
        self._press_point: QPointF | None = None
        self._press_scene: QPointF | None = None
        self._drag_point: QPointF | None = None
        self._press_region: str | None = None
        self._press_modifiers = Qt.KeyboardModifier.NoModifier
        self._gesture: str | None = None
        self._collapse_on_release = False
        self.rubber_band: QRectF | None = None
        self.show_calculation_order = False
        self.order_numbers = {}
        self.applying_results = False
        self._result_timer = QTimer(self)
        self._result_timer.setSingleShot(True)
        self._result_timer.timeout.connect(self._apply_result_batch)
        self._pending_results = None
        self._keep_plot_preview = False
        self._retired_scenes = deque()
        self._retire_timer = QTimer(self)
        self._retire_timer.setSingleShot(True)
        self._retire_timer.timeout.connect(self._retire_scene_items)
        self._document = replace(document, regions=())
        self._preview_ids: set[str] = set()
        self.page_overlay = PageOverlay(document.pages)
        self.grid = document.grid
        self.setAccessibleName("Расчётный лист")
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(self.palette().brush(QPalette.ColorRole.Base))
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setTransformationAnchor(self.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(self.ViewportAnchor.NoAnchor)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
        self.setTransform(QTransform.fromScale(DISPLAY_UNITS_PER_MM, DISPLAY_UNITS_PER_MM))
        self.items_by_id: dict[str, FormulaItem | TextItem | VectorPlotItem | ImageItem] = {}
        self.setSceneRect(-100, -100, 410, 497)
        self.set_document(document, formula_layouts=formula_layouts)
        self._ready = True
        self.home()

    @property
    def zoom(self) -> float:
        return self._zoom

    def document_point(self, viewport_point: QPointF) -> QPointF:
        return self.viewportTransform().inverted()[0].map(viewport_point)

    def _center(self) -> QPointF:
        return self.document_point(QPointF(self.viewport().width() / 2, self.viewport().height() / 2))

    def _set_working_rect(self, rect: QRectF) -> None:
        limit = QRectF(-MAX_COORDINATE_MM, -MAX_COORDINATE_MM, 2 * MAX_COORDINATE_MM, 2 * MAX_COORDINATE_MM)
        bounded = rect.intersected(limit)
        if bounded == self.sceneRect():
            return
        center = self._center()
        guard = self._navigating
        self._navigating = True
        try:
            self.setSceneRect(bounded)
            self.centerOn(center)
        finally:
            self._navigating = guard

    def ensure_working_area(self) -> None:
        if not self._ready or self._navigating:
            return
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        margin = max(100.0, visible.width(), visible.height())
        inner = self.sceneRect().adjusted(margin, margin, -margin, -margin)
        if not inner.contains(visible):
            self._set_working_rect(self.sceneRect().united(visible.adjusted(-3 * margin, -3 * margin,
                                                                          3 * margin, 3 * margin)))

    def set_grid(self, settings: GridSettings) -> None:
        if self.grid != settings:
            self.grid = settings
            self.viewport().update()

    def set_document(self, document: Worksheet, *, formula_layouts=None) -> None:
        previous, self._document = self._document, document
        if document.pages != previous.pages:
            self.page_overlay.set_pages(document.pages)
            self.viewport().update()
        self.set_grid(document.grid)
        order_changed = document.row_height_mm != previous.row_height_mm
        if document.regions is not previous.regions or self._preview_ids:
            changes = None
            if len(document.regions) == len(previous.regions) == len(self.items_by_id):
                changes = []
                for before, after in zip(previous.regions, document.regions, strict=True):
                    if before is after:
                        if after.id in self._preview_ids:
                            changes.append((before, after))
                    elif before.id != after.id or type(before) is not type(after):
                        changes = None
                        break
                    else:
                        changes.append((before, after))
            if changes is None:
                self._replace_items(document, formula_layouts=formula_layouts)
                order_changed = True
            else:
                for before, after in changes:
                    self.update_region(after)
                    if self.show_calculation_order and not order_changed and before is not after:
                        included = takes_part_in_calculation(after)
                        order_changed = (takes_part_in_calculation(before) != included
                                         or included and before.position != after.position)
            self._preview_ids.clear()
        if self.show_calculation_order and order_changed:
            self._update_order()

    def _replace_items(self, document, *, formula_layouts=None):
        identifiers = {r.id for r in document.regions}
        bulk = not self.items_by_id or not identifiers
        formula_layouts = {} if formula_layouts is None else formula_layouts
        for identifier in self.items_by_id.keys() - identifiers:
            self._remove_region_item(identifier, paint=not bulk)
        bounds = self.sceneRect()
        for index, region in enumerate(document.regions):
            item = self.items_by_id.get(region.id)
            if item is not None and type(item.region) is not type(region):
                self._remove_region_item(region.id, paint=not bulk)
                item = None
            if item is None:
                item = self._new_item(region, formula_layouts)
                self.items_by_id[region.id] = item
                self.scene().addItem(item)
                bounds = bounds.united(item.sceneBoundingRect().adjusted(-100, -100, 100, 100))
                if not bulk:
                    self.viewport().update(self._region_damage(item))
            else:
                self.update_region(region)
            if item.zValue() != index:
                item.setZValue(index)
        self._set_working_rect(self.sceneRect().united(bounds))
        self.ensure_working_area()
        if bulk:
            self.viewport().update()

    def _new_item(self, region, formula_layouts):
        if isinstance(region, MathRegion):
            key = _formula_layout_key(region)
            if key not in formula_layouts:
                formula_layouts[key] = _formula_source_layout(region, _layout_formula)
            return FormulaItem(region, self, source_layout=formula_layouts[key])
        if isinstance(region, PlotRegion):
            return VectorPlotItem(region, self)
        if isinstance(region, ImageRegion):
            return ImageItem(region, self)
        return TextItem(region, self)

    def prepare_scene(self, document, formula_layouts, *, batched=True):
        """Build a detached scene, yielding on the GUI thread between batches."""
        scene = QGraphicsScene()
        bounds = self.sceneRect()
        items = {}
        plots = []
        started = monotonic()
        for index, region in enumerate(document.regions):
            if isinstance(region, PlotRegion):
                # Defer the renderer until the user accepts replacement.
                plots.append((index, region))
                items[region.id] = None
                continue
            item = self._new_item(region, formula_layouts)
            item.setZValue(index)
            scene.addItem(item)
            items[region.id] = item
            bounds = bounds.united(item.sceneBoundingRect().adjusted(-100, -100, 100, 100))
            if batched and monotonic() - started >= GUI_BATCH_SECONDS:
                yield
                started = monotonic()
        yield scene, items, bounds, plots

    def replace_scene(self, document, formula_layouts, *, prepared=None):
        """Publish the new document and detach every item of the previous one."""
        if prepared is None:
            prepared = next(self.prepare_scene(document, formula_layouts, batched=False))
        scene, items, bounds, plots = prepared
        for index, region in plots:
            item = VectorPlotItem(region, self)
            item.setZValue(index)
            scene.addItem(item)
            items[region.id] = item
            bounds = bounds.united(item.sceneBoundingRect().adjusted(-100, -100, 100, 100))
        # Disconnect the interactive graph objects before the new sheet is
        # published. Detached formula, text and image items can retire later.
        self.release_plot_items(paint=False)
        old_scene, old_items = self.scene(), self.items_by_id
        self._document = document
        self.items_by_id = items
        self._preview_ids.clear()
        self.page_overlay.reset(document.pages)
        self.set_grid(document.grid)
        scene.setParent(self)
        self.setScene(scene)
        self._set_working_rect(self.sceneRect().united(bounds))
        if self.show_calculation_order:
            self.order_numbers = {region.id: index for index, region in
                                  enumerate(document.ordered_calculation_regions, 1)}
        if old_items:
            self._retired_scenes.append((old_scene, old_items))
            self._retire_timer.start(0)
        else:
            old_scene.deleteLater()

    def _retire_scene_items(self, *, closing=False):
        started = monotonic()
        while self._retired_scenes:
            scene, items = self._retired_scenes[0]
            while items:
                _, item = items.popitem()
                scene.removeItem(item)
                del item
                if not closing and monotonic() - started >= GUI_BATCH_SECONDS:
                    self._retire_timer.start(0)
                    return
            self._retired_scenes.popleft()
            scene.deleteLater()

    def _region_damage(self, item):
        bounds = self.mapFromScene(item.sceneBoundingRect()).boundingRect()
        # Foreground status, order numbers and selection handles exceed the item bounds.
        return bounds.adjusted(-24, -16, 16, 12)

    def _remove_region_item(self, identifier, *, paint=True):
        item = self.items_by_id.pop(identifier)
        damage = self._region_damage(item) if paint else None
        if isinstance(item, VectorPlotItem):
            if self._hovered_plot is item:
                self._hovered_plot = None
            if self._plot_pan is not None and self._plot_pan[0] is item:
                self._plot_pan = None
                self.viewport().unsetCursor()
            item.dispose()
        self.scene().removeItem(item)
        self.page_overlay.forget(identifier)
        if damage is not None:
            self.viewport().update(damage)

    def cancel_result_batch(self) -> None:
        self._result_timer.stop()
        self._pending_results = None
        self.applying_results = False

    def release_plot_items(self, *, paint=True):
        self.cancel_result_batch()
        identifiers = tuple(key for key, item in self.items_by_id.items() if isinstance(item, VectorPlotItem))
        for identifier in identifiers:
            self._remove_region_item(identifier, paint=paint)

    def release_document(self) -> None:
        self._retire_timer.stop()
        self._retire_scene_items(closing=True)
        self.release_plot_items()
        self.items_by_id.clear()
        self.scene().clear()
        self._document = Worksheet()

    def set_calculations(self, records: dict[str, RegionResult], *, keep_plot_preview=False) -> None:
        self.cancel_result_batch()
        pending = []
        for key, record in records.items():
            item = self.items_by_id.get(key)
            if item is not None and (item.calculation != record or
                                     isinstance(item, VectorPlotItem) and item.previewing and not keep_plot_preview):
                pending.append((key, record))
        self.applying_results = bool(pending)
        self._pending_results = iter(pending)
        self._keep_plot_preview = keep_plot_preview
        self._apply_result_batch()

    def _apply_result_batch(self) -> None:
        pending = self._pending_results
        if pending is None:
            return
        started = monotonic()
        changed = QRegion()
        for key, record in pending:
            item = self.items_by_id.get(key)
            if item is not None:
                damage = self._region_damage(item)
                if self._keep_plot_preview and isinstance(item, VectorPlotItem):
                    item.set_calculation(record, keep_previous=True)
                else:
                    item.set_calculation(record)
                if pending is not self._pending_results:
                    self.viewport().update(changed)
                    return
                changed += damage.united(self._region_damage(item))
            if monotonic() - started >= GUI_BATCH_SECONDS:
                self.viewport().update(changed)
                self._result_timer.start(0)
                return
        self.viewport().update(changed)
        self._pending_results = None
        self.applying_results = False
        self.results_applied.emit()

    def set_order_visible(self, visible: bool) -> None:
        self.show_calculation_order = visible
        if visible:
            self._update_order()
        self.viewport().update()

    def _update_order(self) -> None:
        previous = self.order_numbers
        self.order_numbers = {r.id: i for i, r in enumerate(self._document.ordered_calculation_regions, 1)}
        for identifier in previous.keys() | self.order_numbers.keys():
            if previous.get(identifier) != self.order_numbers.get(identifier) and identifier in self.items_by_id:
                self.viewport().update(self._region_damage(self.items_by_id[identifier]))

    def set_context(self, selected: str | None, active: str | None, insertion: Position | None,
                    bypass: bool = False, *, selected_ids: tuple[str, ...] | None = None) -> None:
        selected_ids = selected_ids if selected_ids is not None else ((selected,) if selected else ())
        if (selected, active, insertion, selected_ids, bypass) == (
            self.selected_id, self.active_id, self.insertion, self.selected_ids, self.insertion_bypass,
        ):
            return
        new_outline = {active} if active is not None else set(selected_ids)
        dirty = self._outlined_ids ^ new_outline
        if self.active_id != active:
            dirty.update((self.active_id, active))
            previous = self.items_by_id.get(self.active_id)
            if isinstance(previous, FormulaItem) and previous.box is not None and previous.box.unit_aliases == "source":
                self.update_region(previous.region, layout_editable(previous.region.tree, formula_font()))
        damage = QRegion()
        for identifier in dirty:
            if (item := self.items_by_id.get(identifier)) is not None:
                damage += self._region_damage(item)
        if (self.insertion, self.insertion_bypass) != (insertion, bypass):
            damage += self._insertion_damage(self.insertion, self.insertion_bypass)
            damage += self._insertion_damage(insertion, bypass)
        self.selected_id, self.active_id, self.insertion = selected, active, insertion
        self.selected_ids = selected_ids
        self._outlined_ids = new_outline
        self.insertion_bypass = bypass
        self.viewport().update(damage)

    def _insertion_damage(self, insertion, bypass):
        if insertion is None:
            return QRect()
        point = snap_position(insertion, self.grid, bypass=bypass)
        center = self.mapFromScene(QPointF(point.x_mm, point.y_mm))
        return QRect(center - QPoint(7, 7), center + QPoint(7, 7))

    def preview_positions(self, positions: dict[str, Position]) -> None:
        damage = QRegion()
        for identifier, position in positions.items():
            item = self.items_by_id[identifier]
            target = QPointF(position.x_mm, position.y_mm)
            if item.pos() != target:
                damage += self._region_damage(item)
                item.setPos(target)
                damage += self._region_damage(item)
                self._preview_ids.add(identifier)
        self.ensure_working_area()
        self.viewport().update(damage)

    def reset_gesture(self) -> None:
        self._press_point = self._press_scene = None
        self._drag_point = None
        self._press_region = None
        self._gesture = None
        pan, self._plot_pan = self._plot_pan, None
        if pan is not None:
            pan[0].commit_view_ranges()
        self._set_rubber_band(None)
        self._collapse_on_release = False
        self.viewport().unsetCursor()

    def _set_rubber_band(self, rect):
        if self.rubber_band == rect:
            return
        damage = QRegion()
        for band in (self.rubber_band, rect):
            if band is not None:
                pixels = self.viewportTransform().mapRect(band).toAlignedRect()
                damage += QRegion(pixels.adjusted(-2, -2, 2, 2)) - QRegion(pixels.adjusted(2, 2, -2, -2))
        self.rubber_band = rect
        self.viewport().update(damage)

    def update_region(self, region, box: LayoutBox | None = None, *, text_document=None, preview=False) -> None:
        item = self.items_by_id[region.id]
        position = QPointF(region.position.x_mm, region.position.y_mm)
        if item.region == region and box is None and text_document is None and item.pos() == position:
            return
        damage = self._region_damage(item)
        if preview:
            self._preview_ids.add(region.id)
        if text_document is not None:
            if not item.adopt_document(region, text_document):
                # The visible text proxy already schedules painting of the edited lines.
                return
        elif box is None and all(getattr(item.region, field.name) == getattr(region, field.name)
                                 for field in fields(region) if field.name != "position"):
            # A position-only edit preserves formula layout, text and plot presentation.
            item.region = region
            item.setPos(position)
        else:
            item.set_region(region, box)
        self._set_working_rect(self.sceneRect().united(item.sceneBoundingRect().adjusted(-100, -100, 100, 100)))
        self.viewport().update(QRegion(damage) + self._region_damage(item))

    def print_snapshot(self, document: Worksheet) -> Worksheet:
        plots = {key: item.print_region() for key, item in self.items_by_id.items() if isinstance(item, VectorPlotItem)}
        return replace(document, regions=tuple(plots.get(region.id, region) for region in document.regions))

    def home(self) -> None:
        self.center_document(QPointF(self.viewport().width() / self.transform().m11() / 2 - 10,
                                    self.viewport().height() / self.transform().m22() / 2 - 10))

    def center_document(self, point: QPointF) -> None:
        # Grow before centering, otherwise QGraphicsView clamps the requested target.
        radius = max(100.0, self.viewport().width() / self.transform().m11(),
                     self.viewport().height() / self.transform().m22())
        self._set_working_rect(self.sceneRect().united(QRectF(point.x() - radius, point.y() - radius,
                                                            2 * radius, 2 * radius)))
        self._navigating = True
        try:
            self.centerOn(point)
        finally:
            self._navigating = False
        self.ensure_working_area()

    def set_zoom(self, zoom: float, anchor: QPointF | None = None) -> None:
        validate_zoom(zoom)
        if isclose(zoom, self._zoom, rel_tol=0, abs_tol=1e-14):
            return
        center_pixel = QPointF(self.viewport().width() / 2, self.viewport().height() / 2)
        anchor = center_pixel if anchor is None else anchor
        before = self.document_point(anchor)
        scale = DISPLAY_UNITS_PER_MM * zoom
        center = before + (center_pixel - anchor) / scale
        half_width, half_height = center_pixel.x() / scale, center_pixel.y() / scale
        target = QRectF(center.x() - half_width, center.y() - half_height, 2 * half_width, 2 * half_height)
        self._set_working_rect(self.sceneRect().united(target.adjusted(-100, -100, 100, 100)))
        self._navigating = True
        try:
            self._zoom = zoom
            self.setTransform(QTransform.fromScale(scale, scale))
            self.centerOn(center)
        finally:
            self._navigating = False
        self.ensure_working_area()
        self.zoom_changed.emit(zoom)
        self.viewport_changed.emit()
        self.viewport().update()

    def zoom_by(self, factor: float) -> None:
        self.set_zoom(max(MIN_ZOOM, min(MAX_ZOOM, self.zoom * factor)))

    def show_all(self) -> None:
        if not self.items_by_id:
            self.set_zoom(1.0)
            self.home()
            return
        bounds = self.scene().itemsBoundingRect()
        scale = min(max(1, self.viewport().width() - 40) / max(1e-6, bounds.width()),
                    max(1, self.viewport().height() - 40) / max(1e-6, bounds.height()))
        requested = scale / DISPLAY_UNITS_PER_MM
        self.set_zoom(max(MIN_ZOOM, min(MAX_ZOOM, requested)))
        self.center_document(bounds.center())
        if requested < MIN_ZOOM:
            self.navigation_issue.emit("Все области не помещаются при минимальном масштабе 10%.")

    def center_region(self, identifier: str) -> None:
        self.center_document(self.items_by_id[identifier].sceneBoundingRect().center())

    def reveal_history_regions(self, identifiers, previous) -> None:
        """Scroll to an affected region, or its former position if it was removed."""
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        targets = []
        for identifier in identifiers:
            bounds = self.items_by_id[identifier].sceneBoundingRect()
            if visible.intersects(bounds):
                return
            targets.append(bounds)
        if not targets:
            for region in previous:
                if region.id not in self.items_by_id:
                    point = QPointF(region.position.x_mm, region.position.y_mm)
                    if visible.contains(point):
                        return
                    targets.append(QRectF(point.x(), point.y(), 1, 1))
        if targets:
            center = visible.center()
            target = min(targets, key=lambda bounds: (bounds.center() - center).manhattanLength())
            self.ensureVisible(target, 1, 1)

    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:
        super().drawBackground(painter, rect)
        rect = rect.intersected(self.mapToScene(self.viewport().rect()).boundingRect())
        self._paint_grid(painter, rect)
        self.page_overlay.paint_guides(painter, rect, self.palette(), self.transform().m11())

    def _paint_grid(self, painter: QPainter, rect: QRectF) -> None:
        plan = visible_grid(rect.left(), rect.top(), rect.right(), rect.bottom(), self.grid, self.zoom)
        if (not plan.x and not plan.y) or self.grid.opacity == 0:
            return
        color = QColor(self.grid.color) if self.grid.color else self.palette().color(QPalette.ColorRole.Text)
        base = self.palette().color(QPalette.ColorRole.Base)
        opacity = self.grid.opacity
        # The sheet has a solid background. Preblend once instead of alpha-blending every stroke.
        color = QColor.fromRgbF(opacity * color.redF() + (1 - opacity) * base.redF(),
                                opacity * color.greenF() + (1 - opacity) * base.greenF(),
                                opacity * color.blueF() + (1 - opacity) * base.blueF())
        pen = QPen(color)
        pen.setCosmetic(True)
        pen.setWidthF(0.0 if self.grid.style == "lines" else 2.0)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setPen(pen)
        if self.grid.style == "lines":
            lines = [QLineF(x, rect.top(), x, rect.bottom()) for x in plan.x]
            lines.extend(QLineF(rect.left(), y, rect.right(), y) for y in plan.y)
            painter.drawLines(lines)
        else:
            painter.drawPoints([QPointF(x, y) for x in plan.x for y in plan.y])
        painter.restore()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        self.ensure_working_area()
        if self._ready:
            self.viewport_changed.emit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.ensure_working_area()
        if self._ready:
            self.viewport_changed.emit()

    def _scroll_pixels(self, x: float, y: float) -> None:
        delta = self._scroll_remainder + QPointF(x, y)
        ix, iy = int(delta.x()), int(delta.y())
        self._scroll_remainder = delta - QPointF(ix, iy)
        self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() + ix)
        self.verticalScrollBar().setValue(self.verticalScrollBar().value() + iy)

    def wheelEvent(self, event) -> None:
        pixels, angle = event.pixelDelta(), event.angleDelta()
        amount = angle.y() / 120 if angle.y() else pixels.y() / 240
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.set_zoom(max(MIN_ZOOM, min(MAX_ZOOM, self.zoom * 1.2 ** amount)), event.position())
        elif (amount and event.modifiers() == Qt.KeyboardModifier.NoModifier and self._gesture is None
              and (plot := self._selected_plot_at(event.position())) is not None):
            plot.zoom_at(event.position(), amount)
        else:
            factor = QApplication.wheelScrollLines() * 20 / 120
            dx, dy = (pixels.x(), pixels.y()) if not pixels.isNull() else (angle.x() * factor, angle.y() * factor)
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                dx, dy = dx if dx else dy, 0
            self._scroll_pixels(-dx, -dy)
        self._hover_plot_at(event.position())
        event.accept()

    def region_item_at(self, point):
        item = self.itemAt(point)
        while item is not None:
            if isinstance(item, (FormulaItem, TextItem, VectorPlotItem, ImageItem)):
                return item
            item = item.parentItem()
        return None

    def _selected_plot_at(self, position: QPointF) -> VectorPlotItem | None:
        if self.active_id is not None or len(self.selected_ids) != 1:
            return None
        item = self.region_item_at(position.toPoint())
        if (isinstance(item, VectorPlotItem) and item.region.id == self.selected_ids[0]
                and item.plot_contains(position)):
            return item
        return None

    def set_plot_antialias(self, enabled):
        self.plot_antialias = enabled
        for item in self.items_by_id.values():
            if isinstance(item, VectorPlotItem) and item.region.appearance.antialias is None:
                item.apply_palette()

    def _keyboard_plot(self):
        if self.active_id is None and self._gesture is None and len(self.selected_ids) == 1:
            item = self.items_by_id.get(self.selected_ids[0])
            if isinstance(item, VectorPlotItem):
                return item
        return None

    def _plot_key(self, event, plot):
        key, modifiers = event.key(), event.modifiers()
        if key == Qt.Key.Key_R and modifiers == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            plot.reset_view()
            return True
        if modifiers & ~(Qt.KeyboardModifier.KeypadModifier | Qt.KeyboardModifier.ShiftModifier):
            return False
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.edit_requested.emit(plot.region.id, None)
        elif key in (Qt.Key.Key_Plus, Qt.Key.Key_Minus):
            plot.zoom_at(plot.plot_bounds().center(), 1 if key == Qt.Key.Key_Plus else -1)
        elif key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Down, Qt.Key.Key_Up):
            x, y = {Qt.Key.Key_Left: (-0.1, 0), Qt.Key.Key_Right: (0.1, 0),
                    Qt.Key.Key_Down: (0, -0.1), Qt.Key.Key_Up: (0, 0.1)}[key]
            plot.pan_by_fraction(x, y)
        else:
            return False
        return True

    def _hover_plot_at(self, position: QPointF | None) -> None:
        item = self.region_item_at(position.toPoint()) if position is not None else None
        plot = item if isinstance(item, VectorPlotItem) and item.plot_contains(position) else None
        if self._hovered_plot is not None and self._hovered_plot is not plot:
            self._hovered_plot.set_hover(None)
        self._hovered_plot = plot
        if plot is not None:
            plot.set_hover(position)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            if self._gesture is not None:
                self.gesture_cancelled.emit()
            position = event.position()
            if (plot := self._selected_plot_at(position)) is not None:
                self._plot_pan = plot, position
            else:
                self._pan_point = position
            self._hover_plot_at(None)
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            for identifier in ((self.active_id,) if self.active_id else self.selected_ids):
                selected = self.items_by_id.get(identifier)
                if isinstance(selected, (TextItem, VectorPlotItem, ImageItem)) and self.resize_handle(selected).contains(self.document_point(event.position())):
                    self.prepare_gesture.emit()
                    self._hover_plot_at(None)
                    self._press_scene = selected.scenePos()
                    self._press_point = event.position()
                    self._drag_point = event.position()
                    self._resize_moved = False
                    self.setFocus(Qt.FocusReason.MouseFocusReason)
                    self._gesture = 'resize'
                    self.resize_started.emit(identifier)
                    event.accept()
                    return
            if isinstance(self.itemAt(event.position().toPoint()),QGraphicsProxyWidget):
                super().mousePressEvent(event)
                return
            self.prepare_gesture.emit()
            item = self.region_item_at(event.position().toPoint())
            self._press_point = event.position()
            self._press_scene = self.document_point(event.position())
            self._press_modifiers = event.modifiers()
            self._press_region = item.region.id if item is not None else None
            self._gesture = None
            self._collapse_on_release = False
            if item is not None:
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    self.region_toggled.emit(item.region.id)
                elif item.region.id in self.selected_ids and len(self.selected_ids) > 1:
                    self._collapse_on_release = True
                else:
                    self.region_chosen.emit(item.region.id)
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        self.reset_gesture()
        item = self.region_item_at(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and item is not None:
            scene_position = self.document_point(event.position())
            if isinstance(item, FormulaItem) and item.result_rect().contains(item.mapFromScene(scene_position)):
                index = item.result_cell_at(scene_position)
                if index is None:
                    self.result_unit_requested.emit(item.region.id)
                else:
                    self.result_cell_unit_requested.emit(item.region.id, index)
                event.accept()
                return
            self.edit_requested.emit(item.region.id, scene_position)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key()==Qt.Key.Key_Alt and self._gesture=='resize':
            self._resize_at(self._drag_point,event.modifiers()|Qt.KeyboardModifier.AltModifier)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Alt and self._gesture == "move":
            self._update_gesture(self._drag_point, event.modifiers() | Qt.KeyboardModifier.AltModifier)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            if (plot := self._keyboard_plot()) is not None:
                plot.clear_pin()
            else:
                self.escape_requested.emit()
            event.accept()
            return
        if isinstance(self.scene().focusItem(),QGraphicsProxyWidget):
            super().keyPressEvent(event)
            return
        if (plot := self._keyboard_plot()) is not None and self._plot_key(event, plot):
            event.accept()
            return
        if self.insertion is not None and (event.matches(QKeySequence.StandardKey.Paste)
                or event.modifiers() == Qt.KeyboardModifier.ControlModifier and event.key() in (Qt.Key.Key_M, Qt.Key.Key_U, Qt.Key.Key_Backslash)
                or event.key() == Qt.Key.Key_V
                    and event.modifiers() & ~Qt.KeyboardModifier.ShiftModifier
                    == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
                or event.text() and all(c.isprintable() for c in event.text())
                    and not event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier | Qt.KeyboardModifier.AltModifier)):
            self.first_key.emit(event)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:
        if event.key()==Qt.Key.Key_Alt and self._gesture=='resize':
            self._resize_at(self._drag_point,event.modifiers() & ~Qt.KeyboardModifier.AltModifier)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Alt and self._gesture == "move":
            self._update_gesture(self._drag_point, event.modifiers() & ~Qt.KeyboardModifier.AltModifier)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def inputMethodEvent(self, event) -> None:
        if self.insertion is not None and event.commitString():
            self.text_committed.emit(event.commitString())
            event.accept()
            return
        super().inputMethodEvent(event)

    def drawForeground(self, painter: QPainter, rect: QRectF) -> None:
        super().drawForeground(painter, rect)
        scale = self.transform().m11()
        color = self.palette().color(QPalette.ColorRole.Highlight)
        pen = QPen(color)
        pen.setCosmetic(True)
        pen.setWidthF(1)
        painter.setPen(pen)
        if self.insertion is not None:
            point = snap_position(self.insertion, self.grid, bypass=self.insertion_bypass)
            radius = 5 / scale
            painter.drawLine(QLineF(point.x_mm - radius, point.y_mm, point.x_mm + radius, point.y_mm))
            painter.drawLine(QLineF(point.x_mm, point.y_mm - radius, point.x_mm, point.y_mm + radius))
        # A marker just outside an item can intersect the exposed area on its own.
        exposed = self.viewportTransform().mapRect(rect).toAlignedRect().adjusted(-16, -12, 24, 16)
        visible = self.items(exposed)
        if self._outlined_ids:
            if self.active_id is None:
                pen.setStyle(Qt.PenStyle.DashLine)
                painter.setPen(pen)
            for item in visible:
                if isinstance(item, (FormulaItem, TextItem, VectorPlotItem, ImageItem)) and item.region.id in self._outlined_ids:
                    painter.drawRect(item.sceneBoundingRect().adjusted(-3 / scale, -3 / scale, 3 / scale, 3 / scale))
                    if not isinstance(item, FormulaItem):
                        painter.fillRect(self.resize_handle(item), color)
        if self.rubber_band is not None:
            pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawRect(self.rubber_band)
        pen.setColor(QColor("#c88a25"))
        pen.setWidthF(3)
        painter.setPen(pen)
        self.page_overlay.paint_warnings(painter, (item for item in visible if isinstance(item, (FormulaItem, TextItem, VectorPlotItem, ImageItem))),
                                         self.palette(), scale)
        for item in visible:
            if isinstance(item, FormulaItem) and item.region.draft is not None:
                painter.drawPoint(self._draft_marker(item))
        painter.save()
        painter.resetTransform()
        font = QFont()
        font.setPixelSize(11)
        painter.setFont(font)
        for item in visible:
            if not isinstance(item, (FormulaItem, VectorPlotItem)):
                continue
            if isinstance(item, VectorPlotItem):
                item.draw_inspection(painter, self.viewport().rect())
            point = self.mapFromScene(item.scenePos())
            phase = item.calculation.phase
            if isinstance(item, FormulaItem) and phase in (ResultPhase.ERROR, ResultPhase.STALE, ResultPhase.RUNNING):
                painter.setPen(QColor("#cf6a45") if phase == ResultPhase.ERROR else self.palette().color(QPalette.ColorRole.PlaceholderText))
                painter.drawText(self._status_marker(item),
                                 "!" if phase == ResultPhase.ERROR else "↻" if phase == ResultPhase.STALE else "…")
            if self.show_calculation_order:
                painter.setPen(self.palette().color(QPalette.ColorRole.Highlight))
                painter.drawText(point.x() - 18, point.y() - 4, str(self.order_numbers.get(item.region.id, "")))
        painter.restore()

    def _status_marker(self, item: FormulaItem) -> QPoint:
        return self.mapFromScene(item.scenePos()) + QPoint(-10, 8)

    def _draft_marker(self, item: FormulaItem) -> QPointF:
        scale = self.transform().m11()
        return item.sceneBoundingRect().topRight() + QPointF(3 / scale, -3 / scale)

    def _diagnostic_marker_at(self, point: QPoint) -> FormulaItem | None:
        neighborhood = QRect(point - QPoint(14, 14), point + QPoint(14, 14))
        for item in self.items(neighborhood):
            if not isinstance(item, FormulaItem) or item.calculation.current_diagnostic is None:
                continue
            if item.calculation.phase == ResultPhase.ERROR:
                pos = self._status_marker(item)
                if QRect(pos.x() - 2, pos.y() - 11, 9, 14).contains(point):
                    return item
            if item.region.draft is not None:
                pos = self.mapFromScene(self._draft_marker(item))
                if (pos - point).manhattanLength() <= 5:
                    return item
        return None

    def mouseMoveEvent(self, event) -> None:
        if self._gesture == 'resize':
            self._resize_at(event.position(),event.modifiers())
            event.accept()
            return
        if self._plot_pan is not None:
            plot, before = self._plot_pan
            position = event.position()
            if position != before:
                plot.pan_between(before, position)
                self._plot_pan = plot, position
            event.accept()
            return
        if self._pan_point is not None:
            delta = event.position() - self._pan_point
            self._pan_point = event.position()
            self._scroll_pixels(-delta.x(), -delta.y())
            event.accept()
            return
        if self._press_point is not None:
            if self._gesture is None and (event.position() - self._press_point).manhattanLength() >= QApplication.startDragDistance():
                if self._press_region is not None:
                    if self._press_region not in self.selected_ids:
                        return
                    self._gesture = "move"
                    self._collapse_on_release = False
                    self.move_started.emit()
                    self.viewport().setCursor(Qt.CursorShape.SizeAllCursor)
                else:
                    self._gesture = "marquee"
                    self.marquee_started.emit(bool(self._press_modifiers & Qt.KeyboardModifier.ControlModifier))
            if self._gesture is not None:
                self._hover_plot_at(None)
                self._update_gesture(event.position(), event.modifiers())
            event.accept()
            return
        point = self.document_point(event.position())
        position = Position(max(-MAX_COORDINATE_MM, min(MAX_COORDINATE_MM, point.x())),
                            max(-MAX_COORDINATE_MM, min(MAX_COORDINATE_MM, point.y())))
        self.pointer_changed.emit(position, snap_position(position, self.grid,
                                  bypass=bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)))
        self._hover_plot_at(event.position())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._gesture == 'resize' and event.button()==Qt.MouseButton.LeftButton:
            self._resize_at(event.position(),event.modifiers())
            self.resize_finished.emit()
            self.reset_gesture()
            event.accept()
            return
        if event.button() == Qt.MouseButton.MiddleButton and (self._plot_pan is not None or self._pan_point is not None):
            if self._plot_pan is not None:
                plot, before = self._plot_pan
                if event.position() != before:
                    plot.pan_between(before, event.position())
                plot.commit_view_ranges()
            self._plot_pan = None
            self._pan_point = None
            self._hover_plot_at(event.position())
            self.viewport().unsetCursor()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and self._press_point is not None:
            if self._gesture is not None:
                self._update_gesture(event.position(), event.modifiers())
                if self._gesture == "move":
                    self.move_finished.emit()
                else:
                    self.marquee_finished.emit()
            elif self._press_region is None:
                point = self.document_point(event.position())
                if abs(point.x()) <= MAX_COORDINATE_MM and abs(point.y()) <= MAX_COORDINATE_MM:
                    self.insertion_requested.emit(Position(point.x(), point.y()),
                                                  bool(self._press_modifiers & Qt.KeyboardModifier.AltModifier))
            elif self._collapse_on_release:
                self.region_chosen.emit(self._press_region)
            elif self._press_modifiers == Qt.KeyboardModifier.NoModifier:
                item = self.items_by_id.get(self._press_region)
                if isinstance(item, VectorPlotItem):
                    item.toggle_pin(event.position())
            self.reset_gesture()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _update_gesture(self, point: QPointF, modifiers) -> None:
        self._drag_point = point
        current = self.document_point(point)
        if self._gesture == "move":
            delta = current - self._press_scene
            self.move_previewed.emit(delta.x(), delta.y(), bool(modifiers & Qt.KeyboardModifier.AltModifier))
            return
        self._set_rubber_band(QRectF(self._press_scene, current).normalized())
        contained = current.x() >= self._press_scene.x()
        found = []
        for item in self.scene().items(self.rubber_band):
            if isinstance(item, (FormulaItem, TextItem, VectorPlotItem, ImageItem)):
                bounds = item.sceneBoundingRect()
                if self.rubber_band.contains(bounds) if contained else self.rubber_band.intersects(bounds):
                    found.append(item.region.id)
        self.marquee_previewed.emit(found)

    def focusOutEvent(self, event) -> None:
        if self._gesture is not None:
            self.gesture_cancelled.emit()
        self.reset_gesture()
        self._hover_plot_at(None)
        super().focusOutEvent(event)

    def resize_handle(self,item):
        bounds = item.sceneBoundingRect()
        radius = 4/self.transform().m11()
        y = bounds.bottom() if isinstance(item, (VectorPlotItem, ImageItem)) else bounds.center().y()
        return QRectF(bounds.right()-radius,y-radius,2*radius,2*radius)

    def _resize_at(self,point,modifiers):
        self._drag_point = point
        if not self._resize_moved and (point-self._press_point).manhattanLength()<QApplication.startDragDistance():
            return
        self._resize_moved = True
        extent = self.document_point(point) - self._press_scene
        self.resize_previewed.emit(extent.x(), extent.y(), bool(modifiers & Qt.KeyboardModifier.AltModifier))

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.UngrabMouse and getattr(self, "_gesture", None) is not None:
            self.gesture_cancelled.emit()
        return super().event(event)

    def viewportEvent(self, event) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            if (item := self._diagnostic_marker_at(event.pos())) is not None:
                QToolTip.showText(event.globalPos(), item.toolTip(), self.viewport())
                return True
        if event.type() == QEvent.Type.UngrabMouse and getattr(self, "_gesture", None) is not None:
            self.gesture_cancelled.emit()
        if event.type() == QEvent.Type.UngrabMouse and getattr(self, "_plot_pan", None) is not None:
            self._plot_pan[0].commit_view_ranges()
            self._plot_pan = None
            self.viewport().unsetCursor()
        if event.type() == QEvent.Type.Leave and getattr(self, "_hovered_plot", None) is not None:
            self._hover_plot_at(None)
        return super().viewportEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange:
            self.setBackgroundBrush(self.palette().brush(QPalette.ColorRole.Base))
            if self.scene() is not None:
                for item in self.items_by_id.values():
                    if isinstance(item, VectorPlotItem):
                        item.apply_palette()
                self.scene().update()

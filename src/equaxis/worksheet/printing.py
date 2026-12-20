"""Prepare worksheet pages and paint them in millimetres on a Qt surface."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from math import hypot, sqrt
from weakref import proxy

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPalette, QTransform
from PySide6.QtWidgets import QGraphicsScene, QGraphicsSimpleTextItem, QGraphicsView

from equaxis.engine import Diagnostic
from equaxis.math_editor.model import EMPTY
from .calculation import RegionResult, ResultPhase, mathematical_signature, result_for_region, wants_result
from .calculation_controller import CalculationController
from .geometry import DISPLAY_UNITS_PER_MM
from .model import Worksheet
from .pages import PageIndex, PageRect, PageSettings, page_ranges, page_rect, work_rect
from .plot import PlotRegion
from .plot_item import VectorPlotItem
from .regions import MathRegion
from .text import TextRegion
from .image import ImageRegion
from .image_item import ImageItem
from .text_item import TextItem
from .view import FormulaItem


@dataclass(frozen=True)
class PrintClipping:
    region_id: str
    crosses_page: bool
    outside_margins: bool


@dataclass(frozen=True)
class PrintPage:
    index: PageIndex
    paper: PageRect
    printable: PageRect
    region_ids: tuple[str, ...]
    clipping: tuple[PrintClipping, ...]
    has_printable_content: bool


@dataclass(frozen=True)
class PrintIssue:
    region_id: str
    phase: ResultPhase
    diagnostic: Diagnostic | None = None
    curve_id: str | None = None


def _qt_rect(rect: PageRect) -> QRectF:
    return QRectF(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


def _bounds(rect: QRectF) -> PageRect:
    return PageRect(rect.left(), rect.top(), rect.right(), rect.bottom())


def _resolution(transform: QTransform) -> float:
    x = hypot(transform.m11(), transform.m12())
    y = hypot(transform.m21(), transform.m22())
    return sqrt(x * y) / DISPLAY_UNITS_PER_MM


def paper_view(*, font: QFont | None = None) -> QGraphicsView:
    # PyQtGraph measures ticks through its associated view. A fixed logical
    # scale gives axes and plot grid the same tick density on every output device.
    view = QGraphicsView()
    view.setScene(QGraphicsScene(view))
    view.setTransform(QTransform.fromScale(DISPLAY_UNITS_PER_MM, DISPLAY_UNITS_PER_MM))
    view.setFont(QFont("Sans Serif") if font is None else font)
    palette = QPalette()
    for role, color in ((QPalette.ColorRole.Base, "white"), (QPalette.ColorRole.Window, "white"),
                        (QPalette.ColorRole.Text, "black"), (QPalette.ColorRole.WindowText, "black"),
                        (QPalette.ColorRole.Highlight, "#1e59a7")):
        palette.setColor(role, QColor(color))
    view.setPalette(palette)
    return view


def _make_pages(settings: PageSettings, bounds: list[tuple[str, PageRect]]) -> tuple[PrintPage, ...]:
    members = defaultdict(list)
    for identifier, rect in bounds:
        rows, columns = page_ranges(settings, rect)
        crosses = len(rows) > 1 or len(columns) > 1
        for row, column in product(rows, columns):
            members[PageIndex(row, column)].append((identifier, rect, crosses))

    pages = []
    for index in sorted(members, key=lambda page: (page.column, page.row)):
        regions = members[index]
        paper, printable = page_rect(settings, index), work_rect(settings, index)
        clipping = {}
        visible = False
        for identifier, rect, crosses in regions:
            portion = PageRect(max(rect.left, paper.left), max(rect.top, paper.top),
                               min(rect.right, paper.right), min(rect.bottom, paper.bottom))
            outside = not printable.contains(portion)
            visible |= (max(portion.left, printable.left) < min(portion.right, printable.right)
                        and max(portion.top, printable.top) < min(portion.bottom, printable.bottom))
            if crosses or outside:
                if (previous := clipping.get(identifier)) is not None:
                    crosses |= previous.crosses_page
                    outside |= previous.outside_margins
                clipping[identifier] = PrintClipping(identifier, crosses, outside)
        region_ids = tuple(dict.fromkeys(identifier for identifier, _, _ in regions))
        pages.append(PrintPage(index, paper, printable, region_ids, tuple(clipping.values()), visible))
    return tuple(pages)


def _current_results(document: Worksheet, calculation: CalculationController | None
                     ) -> tuple[str, dict[str, RegionResult], Diagnostic | None]:
    """Read the controller without synchronizing it or reusing its stale previews."""
    if calculation is None:
        return "not_calculated", {}, None
    if mathematical_signature(document) != mathematical_signature(calculation.document):
        return "stale", {}, None
    previous = {region.id: region for region in calculation.document.math_regions}
    formatted = calculation.results_for_copy(previous)
    records = dict(calculation.results)
    for region in document.math_regions:
        if not region.enabled:
            continue
        before = previous[region.id]
        record = records[region.id]
        if record.phase == ResultPhase.SUCCESS and wants_result(region) and (
            region.id not in formatted or document.effective_display(region) != calculation.document.effective_display(before)
        ):
            records[region.id] = RegionResult(region.id, phase=ResultPhase.STALE)
        elif record.phase == ResultPhase.SUCCESS and before.source != region.source:
            records[region.id] = result_for_region(record, before.source, region)
    return calculation.phase, records, calculation.diagnostic


class PrintDocument:
    """Detached Qt snapshot, reusable for multiple passes over the occupied pages."""

    def __init__(self, document: Worksheet, calculation: CalculationController | None = None, *,
                 annotate_issues: bool = False) -> None:
        self.settings = document.pages
        self.calculation_phase, records, self.calculation_diagnostic = _current_results(document, calculation)
        self._view = paper_view()
        view = proxy(self._view)
        self._plots = {}
        issues = []
        bounds = []
        for order, region in enumerate(document.regions):
            first_issue = len(issues)
            if isinstance(region, ImageRegion):
                item = ImageItem(region, view)
            elif isinstance(region, TextRegion):
                if not (region.background or region.plain_text.strip() or any(p.list_kind for p in region.paragraphs)):
                    continue
                item = TextItem(region, view, paper=True)
            else:
                phase = ResultPhase.STALE if self.calculation_phase == "stale" else ResultPhase.NOT_CALCULATED
                record = records.get(region.id, RegionResult(region.id, phase=phase))
                item = self._calculated_item(region, record, view, issues)
            region_bounds = None
            if item is not None:
                item.setZValue(order)
                if item.scene() is None:
                    self._view.scene().addItem(item)
                region_bounds = _bounds(item.sceneBoundingRect())
                bounds.append((region.id, region_bounds))
            if annotate_issues and (label := _issue_label(issues[first_issue:])):
                note = QGraphicsSimpleTextItem(label)
                font = QFont(view.font())
                font.setPixelSize(14)
                note.setFont(font)
                note.setBrush(QColor("#8b2229"))
                note.setScale(1 / DISPLAY_UNITS_PER_MM)
                x, y = region.position.x_mm, region.position.y_mm
                if region_bounds is not None:
                    y = region_bounds.bottom
                note.setPos(x, y)
                note.setZValue(order)
                self._view.scene().addItem(note)
                bounds.append((region.id, _bounds(note.sceneBoundingRect())))
        self.pages = _make_pages(self.settings, bounds)
        self.printable_pages = tuple(page for page in self.pages if page.has_printable_content)
        self._pages_by_index = {page.index: page for page in self.pages}
        self.issues = tuple(issues)
        outputs = {r.id for r in document.calculation_regions if isinstance(r, PlotRegion) or wants_result(r)}
        self.pending_issues = tuple(
            issue for issue in issues if issue.phase == ResultPhase.RUNNING or (
                issue.region_id in outputs and issue.phase in (
                    ResultPhase.NOT_CALCULATED, ResultPhase.STALE, ResultPhase.STOPPED,
                )
            )
        )
        self.requires_calculation = self.calculation_phase in ("waiting", "running") or bool(self.pending_issues)

    def select_pages(self, numbers: tuple[int, ...] | None = None) -> tuple[PrintPage, ...]:
        if numbers is None:
            return self.printable_pages
        count = len(self.printable_pages)
        if not numbers or any(type(number) is not int or not 1 <= number <= count for number in numbers):
            raise ValueError("Выберите допустимые номера страниц для экспорта в PDF.")
        return tuple(self.printable_pages[number - 1] for number in sorted(set(numbers)))

    def _calculated_item(self, region, record, view, issues):
        presentation = record.presentation
        diagnostic = presentation.diagnostic if presentation is not None else None
        if isinstance(region, MathRegion):
            if not region.enabled:
                return FormulaItem(region, view, paper=True)
            if region.draft is not None or not region.source.strip():
                if record.phase != ResultPhase.INCOMPLETE:
                    diagnostic = Diagnostic("incomplete_expression", "Незавершённое выражение")
                record = RegionResult(region.id, phase=ResultPhase.INCOMPLETE)
            if region.draft == EMPTY or (region.draft is None and not region.source.strip()):
                issues.append(PrintIssue(region.id, record.phase, diagnostic))
                return None
            item = FormulaItem(region, view, paper=True)
            if item.source_diagnostic is not None:
                record = RegionResult(region.id, phase=ResultPhase.ERROR)
                presentation = None
                diagnostic = item.source_diagnostic
        else:
            item = VectorPlotItem(region, view, paper=True)
            self._view.scene().addItem(item)
            self._plots[region.id] = item

        if record.phase == ResultPhase.SUCCESS:
            item.set_calculation(record)
            if isinstance(region, PlotRegion) and item.status:
                issues.append(PrintIssue(region.id, ResultPhase.ERROR, Diagnostic("plot_render_issue", item.status)))
        else:
            # Pending records may still carry a previous presentation or diagnostic.
            if record.phase not in (ResultPhase.ERROR, ResultPhase.INCOMPLETE):
                diagnostic = None
            issues.append(PrintIssue(region.id, record.phase, diagnostic))
        if record.phase in (ResultPhase.SUCCESS, ResultPhase.ERROR) and presentation is not None and presentation.unit_issue:
            issues.append(PrintIssue(region.id, record.phase, presentation.unit_issue))
        if record.phase in (ResultPhase.SUCCESS, ResultPhase.ERROR) and record.plot_data is not None:
            issues.extend(PrintIssue(region.id, ResultPhase.ERROR, curve.diagnostic, curve.id)
                          for curve in record.plot_data.curves if curve.diagnostic is not None)
        return item

    def paint_page(self, painter: QPainter, index: PageIndex) -> None:
        """Paint at the painter's origin. The caller maps millimetres to output units."""
        page = self._pages_by_index[index]
        paper = QRectF(0, 0, *self.settings.size_mm)
        target = _qt_rect(page.printable.relative_to(page.paper))
        pen_scale = _resolution(painter.deviceTransform())
        symbol_scale = _resolution(painter.worldTransform())
        for identifier in page.region_ids:
            if (plot := self._plots.get(identifier)) is not None:
                plot.set_paper_resolution(pen_scale, symbol_scale)
        painter.save()
        try:
            painter.fillRect(paper, QColor("white"))
            painter.setClipRect(target, Qt.ClipOperation.IntersectClip)
            self._view.scene().render(painter, target, _qt_rect(page.printable))
        finally:
            painter.restore()


def _issue_label(issues: list[PrintIssue]) -> str:
    if any(issue.phase == ResultPhase.INCOMPLETE for issue in issues):
        return "Незавершённая формула"
    if any(issue.phase == ResultPhase.ERROR and issue.curve_id is None for issue in issues):
        return "Ошибка вычисления"
    if any(issue.curve_id is not None for issue in issues):
        return "Ошибка кривой графика"
    if any(issue.phase == ResultPhase.SUCCESS and issue.diagnostic is not None for issue in issues):
        return "Ошибка единицы результата"
    return ""

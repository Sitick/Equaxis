"""Send pages of a worksheet print snapshot to a Qt printer."""

from itertools import chain, repeat
import sys

from PySide6.QtCore import QMarginsF, QSizeF, Qt
from PySide6.QtGui import QPageLayout, QPageRanges, QPageSize, QPainter
from PySide6.QtPrintSupport import QPrinter, QPrinterInfo

from .pages import PageSettings
from .printing import PrintDocument, PrintPage


_MM = QPageLayout.Unit.Millimeter
_PRINTER_ERRORS = (QPrinter.PrinterState.Aborted, QPrinter.PrinterState.Error)
_SIZE_TOLERANCE_MM = 0.2  # Qt and drivers can report paper in whole points.


def _orientation(settings: PageSettings) -> QPageLayout.Orientation:
    return (QPageLayout.Orientation.Landscape if settings.orientation == "landscape"
            else QPageLayout.Orientation.Portrait)


def prepare_printer(printer: QPrinter, settings: PageSettings) -> None:
    size = QPageSize(QSizeF(settings.width_mm, settings.height_mm), QPageSize.Unit.Millimeter,
                     settings.paper, QPageSize.SizeMatchPolicy.ExactMatch)
    margins = settings.margins
    layout = QPageLayout(size, _orientation(settings),
                         QMarginsF(margins.left, margins.top, margins.right, margins.bottom), _MM)
    # Give the system dialog the worksheet's paper settings. The selected
    # driver's actual layout and hardware margins are checked after it closes.
    if not printer.setPageLayout(layout):
        printer.setPageSize(size)
        printer.setPageOrientation(layout.orientation())


def _check_printer(printer: QPrinter) -> None:
    if not printer.isValid():
        raise OSError("Выбранный принтер недоступен.")
    if printer.printerState() in _PRINTER_ERRORS:
        raise OSError("Принтер сообщил об отмене задания или ошибке устройства.")


def _layout_mm(printer: QPrinter) -> QPageLayout:
    layout = printer.pageLayout()
    layout.setUnits(_MM)
    return layout


def _matches(width: float, height: float, size: QSizeF) -> bool:
    return (abs(width - size.width()) <= _SIZE_TOLERANCE_MM
            and abs(height - size.height()) <= _SIZE_TOLERANCE_MM)


def _paper_warning(info: QPrinterInfo, settings: PageSettings) -> str:
    width, height = settings.width_mm, settings.height_mm
    sizes = info.supportedPageSizes()
    if any(_matches(width, height, size.size(QPageSize.Unit.Millimeter)) for size in sizes):
        return ""
    unsupported = "Драйвер не поддерживает заданный в листе формат бумаги."
    if not info.supportsCustomPageSizes():
        return unsupported if sizes else ""
    low = info.minimumPhysicalPageSize()
    high = info.maximumPhysicalPageSize()
    short, long = sorted((width, height))
    for limit, lower in ((low, True), (high, False)):
        if limit.isValid():
            size = limit.size(QPageSize.Unit.Millimeter)
            limit_short, limit_long = sorted((size.width(), size.height()))
            if lower and (short + _SIZE_TOLERANCE_MM < limit_short or long + _SIZE_TOLERANCE_MM < limit_long):
                return unsupported
            if not lower and (short - _SIZE_TOLERANCE_MM > limit_short or long - _SIZE_TOLERANCE_MM > limit_long):
                return unsupported
    # A Windows driver can advertise custom sizes and keep the requested
    # layout in Qt while substituting a registered form in the actual job.
    if sys.platform == "win32" and (sizes or settings.paper == "custom"):
        return ("Заданный размер бумаги отсутствует в списке форматов драйвера Windows. "
                "При печати драйвер может подменить формат.")
    return ""


def printer_warnings(printer: QPrinter, settings: PageSettings) -> tuple[str, ...]:
    _check_printer(printer)
    messages = []
    if printer.outputFormat() == QPrinter.OutputFormat.NativeFormat:
        info = QPrinterInfo.printerInfo(printer.printerName())
        if info.isNull():
            raise OSError("Выбранный принтер недоступен.")
        if info.state() in _PRINTER_ERRORS:
            raise OSError("Выбранный принтер сообщил об ошибке устройства.")
        if (warning := _paper_warning(info, settings)):
            messages.append(warning)
    layout = _layout_mm(printer)
    page = layout.fullRect()
    width, height = settings.size_mm
    if not _matches(width, height, page.size()) or layout.orientation() != _orientation(settings):
        messages.append(f"Выбранная бумага или ориентация отличаются от настроек листа "
                        f"({page.width():g} × {page.height():g} мм вместо {width:g} × {height:g} мм).")
    hardware = layout.minimumMargins()
    margins = settings.margins
    sides = tuple(label for label, requested, minimum in (
        ("левое", margins.left, hardware.left()), ("верхнее", margins.top, hardware.top()),
        ("правое", margins.right, hardware.right()), ("нижнее", margins.bottom, hardware.bottom()),
    ) if requested + 0.01 < minimum)
    if sides:
        messages.append(f"Принтер требует увеличить поля листа ({', '.join(sides)}).")
    return tuple(messages)


def print_pages(printer: QPrinter, document: PrintDocument, pages: tuple[PrintPage, ...]) -> None:
    """Render the already selected pages and report only errors observable by Qt."""
    if not pages:
        raise ValueError("Нет страниц для печати.")
    _check_printer(printer)
    layout = _layout_mm(printer)
    clip = layout.fullRect().marginsRemoved(layout.minimumMargins())
    if clip.isEmpty():
        raise OSError("Принтер не сообщил допустимую печатную область.")

    if printer.pageOrder() == QPrinter.PageOrder.LastPageFirst:
        pages = pages[::-1]
    printer.setPageOrder(QPrinter.PageOrder.FirstPageFirst)
    printer.setPageRanges(QPageRanges())
    printer.setPrintRange(QPrinter.PrintRange.AllPages)
    copies = printer.copyCount()
    if printer.supportsMultipleCopies():
        jobs = iter(pages)
    else:
        printer.setCopyCount(1)
        jobs = (chain.from_iterable(repeat(pages, copies)) if printer.collateCopies()
                else chain.from_iterable(repeat(page, copies) for page in pages))

    if sys.platform == "win32" and printer.outputFormat() == QPrinter.OutputFormat.NativeFormat:
        # Windows Qt exposes one logical DPI even on a device with different
        # horizontal and vertical DPI. Setting it explicitly lets Qt map both axes.
        printer.setResolution(printer.resolution())
    printer.setFullPage(True)
    painter = QPainter()
    if not painter.begin(printer):
        raise OSError("Принтер не начал печать. Проверьте устройство или параметры задания.")
    try:
        x_scale, y_scale = printer.logicalDpiX() / 25.4, printer.logicalDpiY() / 25.4
        for number, page in enumerate(jobs, 1):
            if number > 1 and not printer.newPage():
                raise OSError(f"Принтер не смог начать страницу задания {number}.")
            painter.save()
            try:
                painter.scale(x_scale, y_scale)
                painter.setClipRect(clip, Qt.ClipOperation.IntersectClip)
                document.paint_page(painter, page.index)
            finally:
                painter.restore()
            _check_printer(printer)
    except BaseException:
        printer.abort()
        raise
    finally:
        finished = painter.end()
    if not finished:
        raise OSError("Принтер не завершил приём задания.")
    _check_printer(printer)

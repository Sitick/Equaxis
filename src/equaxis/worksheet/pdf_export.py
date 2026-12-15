"""Write the shared worksheet print snapshot to PDF with atomic replacement."""

from pathlib import Path
from stat import S_ISREG

from PySide6.QtCore import QIODevice, QMarginsF, QSaveFile, QSize
from PySide6.QtGui import QPageLayout, QPageSize, QPainter, QPdfWriter

from equaxis.document_io.loader import file_revision
from equaxis.document_io.revision import FileRevision
from .printing import PrintDocument, PrintPage


def pdf_destination_revision(path: Path) -> FileRevision | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not S_ISREG(info.st_mode):
        raise OSError("Путь назначения должен указывать на обычный файл.")
    return file_revision(path, follow_symlinks=False)


def _paint_pdf(output: QSaveFile, document: PrintDocument, pages: tuple[PrintPage, ...]) -> None:
    writer = QPdfWriter(output)
    writer.setCreator("Equaxis")
    # A PDF point is 1/72 in. Use ten device units per point for the painter.
    writer.setResolution(720)
    settings = document.settings
    # QPdfWriter stores integer points in the MediaBox. Round the worksheet
    # dimensions directly so a Qt standard size cannot substitute other values.
    points = QSize(round(settings.width_mm * 72 / 25.4), round(settings.height_mm * 72 / 25.4))
    size = QPageSize(points, settings.paper, QPageSize.SizeMatchPolicy.ExactMatch)
    orientation = (QPageLayout.Orientation.Landscape if settings.orientation == "landscape"
                   else QPageLayout.Orientation.Portrait)
    layout = QPageLayout(size, orientation, QMarginsF())
    layout.setMode(QPageLayout.Mode.FullPageMode)
    if not writer.setPageLayout(layout):
        raise OSError("Не удалось задать размер страницы PDF.")

    painter = QPainter()
    if not painter.begin(writer):
        raise OSError("Не удалось начать формирование PDF.")
    try:
        scale = writer.resolution() / 25.4
        painter.scale(scale, scale)
        for number, page in enumerate(pages):
            if number and not writer.newPage():
                raise OSError(f"Не удалось создать страницу PDF {number + 1}.")
            document.paint_page(painter, page.index)
    finally:
        finished = painter.end()
    if not finished:
        raise OSError("Не удалось завершить формирование PDF.")


def write_pdf(path: Path, document: PrintDocument, *, expected: FileRevision | None = None,
              page_numbers: tuple[int, ...] | None = None) -> None:
    pages = document.select_pages(page_numbers)
    if not pages:
        raise ValueError("Нет содержимого для экспорта в PDF.")
    output = QSaveFile(str(path))
    output.setDirectWriteFallback(False)
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(f"Не удалось открыть файл для записи.\n{path}\n{output.errorString()}")
    try:
        _paint_pdf(output, document, pages)
        current = pdf_destination_revision(path)
        if current != expected and (current is None or not current.same_content(expected)):
            raise OSError("Файл назначения изменился. Повторите экспорт и подтвердите замену.")
        if not output.commit():
            raise OSError(f"Не удалось сохранить PDF.\n{path}\n{output.errorString()}")
    finally:
        if output.isOpen():
            output.cancelWriting()
            output.commit()

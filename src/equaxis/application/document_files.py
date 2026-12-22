"""File commands and the lifetime of the document displayed by one window."""

from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from importlib import import_module
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from equaxis.document_io import DocumentError, DocumentErrorCode as Code
from equaxis.document_io.loader import file_revision, load_file_versioned
from equaxis.document_io.writer import save_file_versioned
from equaxis.worksheet.calculation import ResultPhase
from equaxis.worksheet.plot import PlotRegion
from equaxis.worksheet.view import prepare_formula_layouts
from .document_recovery import DocumentRecovery

if TYPE_CHECKING:
    from PySide6.QtPrintSupport import QPrinter
    from equaxis.worksheet.printing import PrintDocument, PrintPage


_FILTER = "Документы Equaxis (*.eqx);;Все файлы (*)"
_PDF_FILTER = "Документы PDF (*.pdf)"
_RECENT = "application/files/recent"
_BATCHED_OPEN_REGIONS = 512
_OPENING = "Открытие документа…"
_ERRORS = {
    Code.FILE_NOT_FOUND: "Файл не найден",
    Code.ACCESS_DENIED: "Нет доступа к файлу",
    Code.FILE_BUSY: "Файл заблокирован другой программой",
    Code.INVALID_YAML: "Повреждённый YAML",
    Code.UNSUPPORTED_VERSION: "Версия документа не поддерживается",
    Code.INVALID_SCHEMA: "Поля документа не соответствуют схеме",
    Code.FILE_TOO_LARGE: "Превышен размер файла",
    Code.RESOURCE_LIMIT: "Превышен предел формата",
    Code.REPLACE_ERROR: "Не удалось атомарно заменить файл",
}


def _load_for_display(path: Path):
    document, revision = load_file_versioned(path)
    return document, revision, prepare_formula_layouts(document)


def _absolute(path: str | Path) -> Path:
    # Keep the selected final path component so the writer can reject links.
    return Path(os.path.abspath(path))


def _print_warnings(document: "PrintDocument") -> str:
    lines = []
    if document.calculation_diagnostic is not None:
        lines.append(document.calculation_diagnostic.message)
    if any(issue.phase == ResultPhase.INCOMPLETE for issue in document.issues):
        lines.append("В листе есть незавершённые формулы.")
    errors = tuple(dict.fromkeys(
        issue.diagnostic.message for issue in document.issues
        if issue.diagnostic is not None and issue.phase in (ResultPhase.ERROR, ResultPhase.SUCCESS)
    ))
    if errors:
        lines.append("Ошибки вычисления или отображения:")
        lines.extend(f"• {error}" for error in errors[:5])
        if len(errors) > 5:
            lines.append(f"Других диагностик: {len(errors) - 5}.")
    clipped = [page.index.label for page in document.pages if any(issue.outside_margins for issue in page.clipping)]
    if clipped:
        labels = ", ".join(clipped[:8])
        if len(clipped) > 8:
            labels += f" и ещё {len(clipped) - 8}"
        lines.append(f"Содержимое за печатными полями будет обрезано. Страницы сетки: {labels}.")
    return "\n".join(lines)


class DocumentFiles(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.path: Path | None = None
        self.revision = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="equaxis-file")
        self._future: Future | None = None
        self._scene_job = None
        self._scene_timer = QTimer(self)
        self._scene_timer.setSingleShot(True)
        self._scene_timer.timeout.connect(self._build_scene_batch)
        self._poll = QTimer(self)
        self._poll.setInterval(20)
        self._poll.timeout.connect(self._receive)
        self._allow_close = False
        self._deferred_close = False
        self.recovery = DocumentRecovery(self)

    @property
    def window(self):
        return self.parent()

    @property
    def busy(self) -> bool:
        return self._future is not None or self._scene_job is not None

    def title_changed(self) -> None:
        title = self.path.name if self.path is not None else self.window.document.title
        if not title or title == "Без названия":
            title = "Новый документ"
        self.window.setWindowTitle(f"{title}[*] — Equaxis")
        self.window.setWindowModified(self.window.session.is_modified)

    def _set_busy(self, busy: bool) -> None:
        for action in (self.window.new_document_action, self.window.open_document_action, self.window.open_in_new_window_action,
                       self.window.save_document_action, self.window.save_as_action,
                       self.window.print_preview_action, self.window.export_pdf_action, self.window.print_action):
            action.setEnabled(not busy)

    def _start(self, job, complete, status: str) -> None:
        if self.busy:
            raise RuntimeError("File operation in progress")
        self._completion = complete
        self._future = self._pool.submit(job)
        self._set_busy(True)
        self.window.statusBar().showMessage(status)
        self._poll.start()

    def _receive(self) -> None:
        future = self._future
        if future is None or not future.done():
            return
        complete, self._completion = self._completion, None
        self._future = None
        self._poll.stop()
        self._set_busy(False)
        self.window.statusBar().clearMessage()
        try:
            result = future.result()
        except Exception as error:
            complete(None, error)
        else:
            complete(result, None)
        self._resume_close()

    def _resume_close(self) -> None:
        if self._deferred_close and not self.busy:
            self._deferred_close = False
            QTimer.singleShot(0, self.window, self.window.close)

    def _show_error(self, title: str, error: Exception, *, parent=None) -> None:
        if isinstance(error, DocumentError):
            prefix = _ERRORS.get(error.code)
            details = str(error) if prefix is None else f"{prefix}\n{error}"
            if error.committed:
                details = f"Файл уже был заменён.\n{details}"
            if error.cleanup_error is not None:
                details += f"\n{error.cleanup_error}"
        else:
            details = str(error)
        dialog = QMessageBox(QMessageBox.Icon.Warning, title, details, parent=parent or self.window)
        dialog.setPalette(self.window.palette())
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.exec()
        dialog.deleteLater()

    def _ask(self, title: str, message: str, first: str, second: str | None = None, *,
             cancel_text: str = "Отмена", parent=None) -> str:
        dialog = QMessageBox(QMessageBox.Icon.Question, title, message, parent=parent or self.window)
        dialog.setPalette(self.window.palette())
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        accept = dialog.addButton(first, QMessageBox.ButtonRole.AcceptRole)
        alternate = dialog.addButton(second, QMessageBox.ButtonRole.DestructiveRole) if second else None
        cancel = dialog.addButton(cancel_text, QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        selected = dialog.clickedButton()
        dialog.deleteLater()
        if selected is accept:
            return "accept"
        return "alternate" if alternate is not None and selected is alternate else "cancel"

    def _unsaved(self) -> str:
        return self._ask("Несохранённые изменения", "Сохранить изменения текущего документа?",
                         "Сохранить", "Не сохранять")

    def _proceed(self, continuation) -> None:
        if not self.window.session.is_modified:
            continuation()
        else:
            choice = self._unsaved()
            if choice == "alternate":
                continuation()
            elif choice == "accept":
                self.save(after=lambda: self._proceed(continuation))

    def new(self) -> None:
        if not self.busy:
            self.window.new_document_window()

    def _choose_open(self) -> str:
        return QFileDialog.getOpenFileName(self.window, "Открыть документ",
                                           str(self.path.parent) if self.path else "", _FILTER)[0]

    def open(self, path: str | Path | None = None, *, recent: bool = False, new_window: bool = False,
             finished=None) -> None:
        if self.busy:
            return
        path = path or self._choose_open()
        if not path:
            return
        path = _absolute(path)
        session = self.window.session
        self._start(partial(_load_for_display, path),
                    partial(self._opened, path, session, recent, new_window, finished), _OPENING)

    def _opened(self, path, session, recent, new_window, finished, result, error) -> None:
        if self.window.session is not session:
            return
        if error is not None:
            if recent and isinstance(error, DocumentError) and error.code == Code.FILE_NOT_FOUND:
                choice = self._ask("Файл не найден", f"{path}\nУдалить запись из списка недавних документов?",
                                   "Удалить запись", "Оставить")
                if choice == "accept":
                    self._write_recents([item for item in self.recents() if _absolute(item) != path])
            else:
                self._show_error("Не удалось открыть документ", error)
            if finished is not None:
                finished()
            return
        document, revision, layouts = result
        def loaded(prepared_scene=None, *, error=None) -> None:
            if self.window.session is not session:
                return
            if error is not None:
                self._show_error("Не удалось открыть документ", error)
                if finished is not None:
                    finished()
            elif new_window:
                self._remember(path)
                self.window.new_document_window(document=document, path=path, revision=revision, formula_layouts=layouts)
                if finished is not None:
                    finished()
            else:
                self._confirm_replacement(path, document, revision, layouts, finished, prepared_scene)

        cold_plot = ("numpy" not in sys.modules and
                     any(isinstance(region, PlotRegion) for region in document.regions))
        batched_scene = not new_window and len(document.regions) >= _BATCHED_OPEN_REGIONS
        if not (batched_scene or cold_plot):
            loaded()
            return
        builder = self.window.view.prepare_scene(document, layouts) if batched_scene else None
        if cold_plot:
            # Keep both imports on the Qt thread for PySide's import hooks,
            # with a turn of the event loop before PyQtGraph and plot creation.
            try:
                import_module("numpy")
            except ImportError as error:
                loaded(error=error)
                return
        self._scene_job = builder, loaded
        self._set_busy(True)
        self.window.statusBar().showMessage(_OPENING)
        self._scene_timer.start(0)

    def _build_scene_batch(self) -> None:
        builder, loaded = self._scene_job
        error = None
        try:
            prepared = next(builder) if builder is not None else None
        except Exception as failure:
            prepared, error = None, failure
        else:
            if builder is not None and prepared is None:
                self._scene_timer.start(0)
                return
        self._scene_job = None
        self._set_busy(False)
        self.window.statusBar().clearMessage()
        loaded(prepared, error=error)
        self._resume_close()

    def _confirm_replacement(self, path, document, revision, layouts, finished, prepared_scene) -> None:
        baseline = self.revision

        def apply() -> None:
            if path == self.path and self.revision != baseline:
                # Saving this same file from the confirmation changed what Open should read.
                self.open(path, finished=finished)
            else:
                self._replace(path, document, revision, formula_layouts=layouts, prepared_scene=prepared_scene)
                self._remember(path)
                if finished is not None:
                    finished()
        self._proceed(apply)

    def open_example(self, path: Path) -> None:
        if not self.busy:
            self._start(partial(_load_for_display, path), self._example_opened, "Открытие примера…")

    def _example_opened(self, result, error) -> None:
        if error is not None:
            self._show_error("Не удалось открыть пример", error)
            return
        document, _, layouts = result
        self.window.new_document_window(document=document, formula_layouts=layouts)

    def _replace(self, path, document, revision, *, recovered: bool = False,
                 formula_layouts=None, prepared_scene=None) -> None:
        self.recovery.reset()
        self.path, self.revision = path, revision
        self.window.replace_document(document, recovered=recovered, formula_layouts=formula_layouts,
                                     prepared_scene=prepared_scene)
        self.title_changed()

    def _save_dialog(self, title: str, suggested: str, file_filter: str, *, parent=None) -> str:
        return QFileDialog.getSaveFileName(
            parent or self.window, title, suggested, file_filter,
            options=QFileDialog.Option.DontConfirmOverwrite,
        )[0]

    def _choose_save(self) -> str:
        return self._save_dialog("Сохранить документ как", str(self.path) if self.path else "", _FILTER)

    def _print_state(self) -> tuple:
        controller = self.window.calculation.controller
        return (self.window.document, controller, controller.revision, controller.cache_request,
                controller.active, controller.phase, controller.last_reply.tag if controller.last_reply is not None else None)

    def _prepare_print(self) -> "PrintDocument":
        document = self.window.view.print_snapshot(self.window.document)
        return self.window.calculation.prepare_print_document(document, annotate_issues=True)

    def preview_print(self) -> None:
        if self.busy:
            return
        state = self._print_state()
        try:
            from .print_preview import PrintPreviewDialog

            dialog = PrintPreviewDialog(self._prepare_print(), self.window)
        except Exception as error:
            self._show_error("Не удалось открыть предварительный просмотр", error)
            return

        def refresh():
            nonlocal state
            current = self._print_state()
            if current != state:
                try:
                    dialog.set_snapshot(self._prepare_print())
                except Exception as error:
                    self._show_error("Не удалось обновить предварительный просмотр", error, parent=dialog)
                else:
                    state = current

        def output(printing: bool):
            button = dialog.print_button if printing else dialog.export_button
            if not button.isEnabled():
                return
            if self._print_state() != state:
                refresh()
                self._show_error("Печать" if printing else "Экспорт в PDF",
                                 ValueError("Снимок обновлён. Проверьте выбранные страницы."), parent=dialog)
                return
            if printing:
                message = self._send_print_job(dialog.snapshot, state, page_numbers=dialog.selected_numbers, parent=dialog)
            else:
                path = self._export_print(dialog.snapshot, state, page_numbers=dialog.selected_numbers, parent=dialog)
                message = f"PDF сохранён · {path}" if path is not None else None
            if message is not None:
                dialog.status.showMessage(message, 6000)

        self.window.calculation.changed.connect(refresh)
        dialog.export_requested.connect(partial(output, False))
        dialog.print_requested.connect(partial(output, True))
        try:
            dialog.exec()
        finally:
            self.window.calculation.changed.disconnect(refresh)
            dialog.deleteLater()

    def export_pdf(self) -> None:
        if self.busy:
            return
        state = self._print_state()
        try:
            document = self._prepare_print()
        except Exception as error:
            self._show_error("Не удалось экспортировать PDF", error)
            return
        self._export_print(document, state)

    def _confirm_output(self, document: "PrintDocument", *, pdf: bool, **modal) -> bool:
        title, action = ("Экспорт в PDF", "экспорт") if pdf else ("Печать", "печать")
        if document.requires_calculation:
            message = ("Дождитесь завершения вычислений или выполните пересчёт листа (F9), "
                       f"затем повторите {action}.")
            if document.calculation_diagnostic is not None:
                message += f"\n{document.calculation_diagnostic.message}"
            heading = "Результаты для PDF не готовы" if pdf else "Результаты для печати не готовы"
            self._show_error(heading, ValueError(message), **modal)
            return False
        if not document.printable_pages:
            prefix = "В пределах печатных полей нет содержимого" if document.pages else "Нет содержимого"
            suffix = "для экспорта в PDF" if pdf else "для печати"
            self._show_error(title, ValueError(f"{prefix} {suffix}."), **modal)
            return False
        warning = _print_warnings(document)
        return not warning or self._ask(
            title, f"{warning}\n\nПродолжить {action}?", "Продолжить", **modal,
        ) == "accept"

    def _export_print(self, document: "PrintDocument", state: tuple, *, page_numbers: tuple[int, ...] | None = None,
                      parent=None) -> Path | None:
        modal = {"parent": parent} if parent is not None else {}
        try:
            if not self._confirm_output(document, pdf=True, **modal):
                return
            from equaxis.worksheet.pdf_export import pdf_destination_revision, write_pdf

            suggested = str(self.path.with_suffix(".pdf")) if self.path else "Без названия.pdf"
            selected = self._save_dialog("Экспорт в PDF", suggested, _PDF_FILTER, **modal)
            if not selected:
                return
            path = _absolute(selected)
            if path.suffix.casefold() != ".pdf":
                path = path.with_name(path.name + ".pdf")
            if self.path is not None and path.resolve() == self.path.resolve():
                raise OSError("Выберите отдельный файл для PDF. Этот путь занят исходным документом.")
            expected = pdf_destination_revision(path)
            if expected is not None and self._ask(
                "Замена PDF", f"Файл «{path.name}» уже существует.", "Перезаписать", **modal,
            ) != "accept":
                return
            if self._print_state() != state:
                raise ValueError("Состояние листа изменилось во время подготовки. Повторите экспорт.")
            write_pdf(path, document, expected=expected, page_numbers=page_numbers)
        except Exception as error:
            self._show_error("Не удалось экспортировать PDF", error, **modal)
        else:
            self.window.statusBar().showMessage(f"PDF сохранён · {path}", 6000)
            return path
        return None

    def print_document(self) -> None:
        if self.busy:
            return
        state = self._print_state()
        try:
            document = self._prepare_print()
        except Exception as error:
            self._show_error("Не удалось напечатать документ", error)
            return
        self._send_print_job(document, state)

    def _choose_print_pages(self, printer: "QPrinter", document: "PrintDocument",
                            page_numbers: tuple[int, ...] | None, parent) -> "tuple[PrintPage, ...] | None":
        from PySide6.QtPrintSupport import QPrintDialog

        pages = document.select_pages(page_numbers)
        select_range = page_numbers is None and len(pages) > 1
        dialog = QPrintDialog(printer, parent or self.window)
        dialog.setWindowTitle("Печать")
        dialog.setMinMax(1, len(pages))
        dialog.setPrintRange(QPrintDialog.PrintRange.AllPages)
        options = QPrintDialog.PrintDialogOption.PrintCollateCopies | QPrintDialog.PrintDialogOption.PrintShowPageSize
        if select_range:
            options |= QPrintDialog.PrintDialogOption.PrintPageRange
        dialog.setOptions(options)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return None
            if select_range and dialog.printRange() == QPrintDialog.PrintRange.PageRange:
                ranges = printer.pageRanges()
                if ranges.isEmpty():
                    first, last = dialog.fromPage(), dialog.toPage()
                    if not 1 <= first <= last <= len(pages):
                        raise ValueError("Выбран недопустимый диапазон страниц для печати.")
                    return pages[first - 1:last]
                if ranges.lastPage() > len(pages):
                    raise ValueError("Выбран недопустимый диапазон страниц для печати.")
                return tuple(page for number, page in enumerate(pages, 1) if ranges.contains(number))
            return pages
        finally:
            dialog.deleteLater()

    def _send_print_job(self, document: "PrintDocument", state: tuple, *,
                        page_numbers: tuple[int, ...] | None = None, parent=None) -> str | None:
        modal = {"parent": parent} if parent is not None else {}
        try:
            if not self._confirm_output(document, pdf=False, **modal):
                return None
            from PySide6.QtPrintSupport import QPrinter, QPrinterInfo
            from equaxis.worksheet.system_printing import prepare_printer, print_pages, printer_warnings

            names = QPrinterInfo.availablePrinterNames()
            if not names:
                raise OSError("В системе нет доступных принтеров.")
            printer = QPrinter(QPrinter.PrinterMode.HighResolution)
            if printer.printerName() not in names:
                printer.setPrinterName(names[0])
            printer.setDocName(self.path.name if self.path is not None else self.window.document.title)
            prepare_printer(printer, document.settings)
            pages = self._choose_print_pages(printer, document, page_numbers, parent)
            if pages is None:
                return None
            warnings = printer_warnings(printer, document.settings)
            if warnings:
                message = "\n".join(warnings) + "\n\nСодержимое за пределами области печати может быть обрезано."
                if self._ask("Параметры принтера", message, "Печатать без масштабирования", **modal) != "accept":
                    return None
            if self._print_state() != state:
                raise ValueError("Состояние листа изменилось во время подготовки. Повторите печать.")
            print_pages(printer, document, pages)
        except Exception as error:
            self._show_error("Не удалось напечатать документ", error, **modal)
            return None
        message = f"Задание передано принтеру · {printer.printerName()}"
        self.window.statusBar().showMessage(message, 6000)
        return message

    def save(self, *, as_new: bool = False, after=None, aborted=None) -> None:
        if self.busy:
            if aborted is not None:
                aborted()
            return
        if self.path is not None and not as_new:
            self._save_to(self.path, self.revision, after, aborted)
            return
        selected = self._choose_save()
        if not selected:
            if aborted is not None:
                aborted()
            return
        path = _absolute(selected)
        if not path.suffix:
            path = path.with_suffix(".eqx")
        if path == self.path:
            self._save_to(path, self.revision, after, aborted)
        else:
            self._start(partial(file_revision, path), partial(self._confirm_destination, path, after, aborted),
                        "Проверка файла назначения…")

    def _confirm_destination(self, path, after, aborted, revision, error) -> None:
        if error is not None:
            self._show_error("Не удалось сохранить документ", error)
            if aborted is not None:
                aborted()
            return
        if revision is not None:
            choice = self._ask("Замена файла", f"Файл «{path.name}» уже существует.", "Перезаписать", "Сохранить как")
            if choice == "alternate":
                self.save(as_new=True, after=after, aborted=aborted)
                return
            if choice != "accept":
                if aborted is not None:
                    aborted()
                return
        self._save_to(path, revision, after, aborted,
                      overwrite_unverified=revision is not None and revision.digest is None)

    def _save_to(self, path, expected, after, aborted, *, overwrite_unverified: bool = False) -> None:
        self.window._cancel_gesture()
        self.window.finish_editing()
        session = self.window.session
        point = session.save_point()
        document = self.window.document
        self._start(partial(save_file_versioned, document, path, expected, overwrite_unverified=overwrite_unverified),
                    partial(self._saved, path, session, point, document.regions, after, aborted),
                    "Сохранение документа…")

    def _saved(self, path, session, point, regions, after, aborted, revision, error) -> None:
        if self.window.session is not session:
            if aborted is not None:
                aborted()
            return
        if error is not None:
            if isinstance(error, DocumentError) and error.code == Code.FILE_CHANGED and not error.committed:
                self._start(partial(file_revision, path), partial(self._resolve_conflict, path, after, aborted),
                            "Проверка внешней версии…")
            else:
                self._show_error("Не удалось сохранить документ", error)
                if aborted is not None:
                    aborted()
            return
        self.path, self.revision = path, revision
        session.mark_saved(point, regions=regions)
        self.title_changed()
        self.recovery.saved()
        self._remember(path)
        self.window.statusBar().showMessage(f"Документ сохранён · {path.name}", 4000)
        if after is not None:
            after()

    def _resolve_conflict(self, path, after, aborted, revision, error) -> None:
        if error is not None:
            self._show_error("Не удалось проверить изменившийся документ", error)
            if aborted is not None:
                aborted()
            return
        if revision is None:
            message = "Файл был удалён или перемещён."
        elif revision.digest is None:
            message = "Не удалось проверить содержимое файла."
        else:
            message = "Содержимое файла изменилось после открытия или сохранения."
        choice = self._ask("Внешнее изменение файла", f"{message}\n{path}",
                           "Перезаписать", "Сохранить как")
        if choice == "accept":
            self._save_to(path, revision, after, aborted,
                          overwrite_unverified=revision is not None and revision.digest is None)
        elif choice == "alternate":
            self.save(as_new=True, after=after, aborted=aborted)
        elif aborted is not None:
            aborted()

    def close_requested(self) -> bool:
        if self.busy:
            self._deferred_close = True
            return False
        if self._allow_close or not self.window.session.is_modified:
            return True
        choice = self._unsaved()
        if choice == "accept":
            self.save(after=self._close_after_save)
        return choice == "alternate"

    def _close_after_save(self) -> None:
        self._allow_close = not self.window.session.is_modified
        self.window.close()

    def shutdown(self, *, updating: bool = False) -> None:
        self._deferred_close = False
        self.recovery.close(preserve=updating)
        self._poll.stop()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def recents(self) -> list[str]:
        values = self.window.interface_settings.store.value(_RECENT, [])
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            return []
        paths = []
        seen = set()
        for value in values:
            if isinstance(value, str) and "\0" not in value and Path(value).is_absolute():
                key = os.path.normcase(os.path.abspath(value))
                if key not in seen:
                    paths.append(value)
                    seen.add(key)
                    if len(paths) == 10:
                        break
        return paths

    def _write_recents(self, paths: list[str]) -> None:
        self.window.interface_settings.store.setValue(_RECENT, paths[:10])
        self.update_recent_menu()

    def _remember(self, path: Path) -> None:
        key = os.path.normcase(str(path))
        self._write_recents([str(path), *(p for p in self.recents() if os.path.normcase(os.path.abspath(p)) != key)])

    def update_recent_menu(self) -> None:
        menu = self.window.recent_menu
        menu.clear()
        paths = self.recents()
        for value in paths:
            action = menu.addAction(Path(value).name.replace("&", "&&"))
            action.setToolTip(value)
            action.setStatusTip(value)
            action.triggered.connect(lambda checked=False, path=value: self.open(path, recent=True))
        if paths:
            menu.addSeparator()
        menu.addAction("Очистить список", lambda: self._write_recents([])).setEnabled(bool(paths))

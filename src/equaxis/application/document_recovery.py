"""Autosave, recovery discovery and ownership for the current worksheet session."""

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QLockFile, QObject, QStandardPaths, QTimer
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QFormLayout, QSpinBox

from equaxis.document_io import DocumentError
from equaxis.document_io.loader import file_revision
from equaxis.document_io.recovery import (
    RecoveryMetadata, load_recovery, read_recovery_metadata, recovery_candidates, save_recovery, staged_target,
)
from equaxis.qt_dialogs import parameter_buttons
from equaxis.worksheet.session import CommandContext


_ENABLED = "application/recovery/enabled"
_INTERVAL = "application/recovery/seconds"


def default_recovery_directory() -> Path | None:
    directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    return Path(directory) / "recovery" if directory else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _inspect(path: Path):
    metadata = read_recovery_metadata(path)
    if metadata.source is None:
        return metadata, "Документ ещё не сохранён", False
    try:
        current = file_revision(Path(metadata.source))
    except DocumentError:
        return metadata, "Исходный файл недоступен для проверки", True
    if current is None:
        return metadata, "Исходный файл отсутствует", False
    if current.digest is None:
        return metadata, "Исходный файл недоступен для проверки", True
    status = ("Исходный файл соответствует сохранённой версии" if current.same_content(metadata.base)
              else "Исходный файл изменён")
    return metadata, status, True


@dataclass
class _Lease:
    path: Path
    lock: QLockFile
    created: str

    @classmethod
    def claim(cls, path: Path) -> "_Lease | None":
        lock = QLockFile(str(path.with_suffix(".lock")))
        lock.setStaleLockTime(0)
        return cls(path, lock, _now()) if lock.tryLock(0) else None


class DocumentRecovery(QObject):
    def __init__(self, files):
        super().__init__(files)
        self.root = default_recovery_directory()
        self.lease: _Lease | None = None
        self.last = None
        self.origin: RecoveryMetadata | None = None
        self.session_id = uuid4().hex
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        try:
            seconds = files.window.interface_settings.store.value(_INTERVAL, 60, type=int)
        except (ValueError, TypeError):
            seconds = 60
        enabled = files.window.interface_settings.store.value(_ENABLED, True, type=bool)
        self.configure(enabled, seconds if type(seconds) is int and 10 <= seconds <= 600 else 60, persist=False)

    @property
    def files(self):
        return self.parent()

    def configure(self, enabled: bool, seconds: int, *, persist: bool = True) -> None:
        if type(seconds) is not int or not 10 <= seconds <= 600:
            raise ValueError("Интервал автосохранения должен быть от 10 до 600 секунд")
        self.enabled, self.seconds = enabled, seconds
        self.timer.stop()
        self.timer.setInterval(seconds * 1000)
        if enabled:
            self.timer.start()
        if persist:
            settings = self.files.window.interface_settings.store
            settings.setValue(_ENABLED, enabled)
            settings.setValue(_INTERVAL, seconds)

    def show_settings(self) -> None:
        dialog = QDialog(self.files.window)
        dialog.setWindowTitle("Автосохранение")
        dialog.setPalette(self.files.window.palette())
        layout = QFormLayout(dialog)
        enabled = QCheckBox("Сохранять копию для восстановления")
        enabled.setChecked(self.enabled)
        interval = QSpinBox()
        interval.setRange(10, 600)
        interval.setSuffix(" с")
        interval.setValue(self.seconds)
        interval.setEnabled(self.enabled)
        enabled.toggled.connect(interval.setEnabled)
        layout.addRow(enabled)
        layout.addRow("Интервал", interval)
        buttons = parameter_buttons()
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.configure(enabled.isChecked(), interval.value())
        dialog.deleteLater()

    @staticmethod
    def _snapshot_key(sheet):
        return (sheet.title, sheet.regions, sheet.calculation, sheet.row_height_mm, sheet.display,
                sheet.text_defaults, sheet.grid.step_mm, sheet.pages)

    def _error(self, error) -> None:
        self.files.window.statusBar().showMessage(f"Автосохранение · {error}", 12000)

    def tick(self) -> None:
        window = self.files.window
        session = window.session
        if (not self.enabled or self.files.busy or QApplication.activeModalWidget() is not None
                or session.context == CommandContext.GESTURE):
            return
        sheet = session.recovery_document()
        if sheet is None:
            if self.last is not None:
                self._remove_owned()
            return
        key = self._snapshot_key(sheet)
        if key == self.last:
            return
        if self.root is None:
            self._error("Недоступен пользовательский каталог Equaxis")
            return
        if self.lease is None:
            try:
                self.root.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                self._error(error)
                return
            self.lease = _Lease.claim(self.root / f"{self.session_id}.recovery")
            if self.lease is None:
                self._error("Не удалось зарегистрировать сеанс восстановления")
                return
        path = self.files.path
        source = str(path) if path is not None else self.origin.source if self.origin is not None else None
        baseline = self.files.revision if path is not None else self.origin.base if self.origin is not None else None
        name = path.name if path is not None else window.document.title
        metadata = RecoveryMetadata(self.lease.path.stem, source, name, self.lease.created, _now(), baseline)
        self.files._start(partial(save_recovery, sheet, metadata, self.lease.path),
                          partial(self._written, session, key), "Автосохранение…")

    def _written(self, session, key, result, error) -> None:
        if self.files.window.session is not session:
            return
        if error is not None:
            self._error(error)
        else:
            self.last = key
            if session.recovery_document() is None:
                self._remove_owned()

    def saved(self) -> None:
        if not self.files.window.session.is_modified:
            self._remove_owned()

    def _remove_owned(self) -> None:
        if self.lease is not None:
            try:
                self.lease.path.unlink(missing_ok=True)
            except OSError as error:
                self._error(error)
            else:
                self.last = None

    def reset(self) -> None:
        self._remove_owned()
        if self.lease is not None:
            self.lease.lock.unlock()
        self.lease = self.last = self.origin = None
        self.session_id = uuid4().hex

    def offer(self) -> None:
        if self.root is not None and not self.files.busy:
            self.files._start(partial(recovery_candidates, self.root), self._found, "Поиск данных восстановления…")

    def _found(self, paths, error) -> None:
        if error is not None:
            self._error(error)
        else:
            candidates, staged = paths
            for path in staged:
                lease = _Lease.claim(staged_target(path))
                if lease is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as cleanup_error:
                        self._error(cleanup_error)
                    finally:
                        lease.lock.unlock()
            self._next(iter(candidates))

    def _next(self, candidates) -> None:
        for path in candidates:
            lease = _Lease.claim(path)
            if lease is not None:
                self.files._start(partial(_inspect, path), partial(self._offer_one, lease, candidates),
                                  "Проверка данных восстановления…")
                return

    def _offer_one(self, lease, candidates, inspected, error) -> None:
        if error is None:
            metadata, status, attached = inspected
            time = datetime.fromisoformat(metadata.updated).astimezone().strftime("%d.%m.%Y %H:%M:%S")
            lines = [metadata.name or "Новый документ", metadata.source or "Без файла", time, status]
            choice = self.files._ask("Восстановление документа", "\n".join(lines),
                                     "Восстановить", "Удалить", cancel_text="Пропустить")
            if choice == "accept":
                self.files._start(partial(load_recovery, lease.path),
                                  partial(self._restore, lease, candidates, attached), "Восстановление документа…")
                return
        else:
            choice = self.files._ask("Повреждённые данные восстановления", str(error),
                                     "Пропустить", "Удалить")
        if choice == "alternate":
            confirm = self.files._ask("Удалить данные восстановления", "Удалить выбранную копию восстановления?",
                                      "Удалить", "Пропустить")
            if confirm == "accept":
                try:
                    lease.path.unlink(missing_ok=True)
                except OSError as remove_error:
                    self._error(remove_error)
        lease.lock.unlock()
        self._next(candidates)

    def _restore(self, lease, candidates, attached, result, error) -> None:
        if error is not None:
            lease.lock.unlock()
            self.files._show_error("Не удалось восстановить документ", error)
            self._next(candidates)
            return
        metadata, sheet = result

        def apply() -> None:
            path = Path(metadata.source) if attached and metadata.source else None
            self.files._replace(path, sheet, metadata.base if path else None, recovered=True)
            self.lease = lease
            self.lease.created = metadata.created
            self.origin = metadata
            self.last = self._snapshot_key(self.files.window.document)
            self.files.window.statusBar().showMessage("Документ восстановлен. Сохраните изменения.", 8000)
        self.files._proceed(apply)

    def close(self, *, preserve: bool = False) -> None:
        self.timer.stop()
        if preserve:
            if self.lease is not None:
                self.lease.lock.unlock()
            return
        self.reset()

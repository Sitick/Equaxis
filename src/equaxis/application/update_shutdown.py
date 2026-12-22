"""Coordinate saved documents and graceful exit before an installer handoff."""

import hashlib
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile, mkdtemp
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from .update_installation import InstalledEquaxis, current_installation
from .update_releases import Release, version_key


HELPER = Path(__file__).parents[1] / "resources" / "EquaxisUpdate.exe"
_TIMEOUT = 60


def _windows():
    from .main_window import MainWindow

    return [window for window in QApplication.topLevelWidgets()
            if isinstance(window, MainWindow) and not window._closing]


def _cached_helper(directory: Path) -> Path:
    data = HELPER.read_bytes()
    target = directory / f"helper-{hashlib.sha256(data).hexdigest()}.exe"
    if target.is_file() and target.read_bytes() == data:
        return target
    with NamedTemporaryFile(dir=directory, suffix=".part", delete=False) as pending:
        source = Path(pending.name)
        try:
            pending.write(data)
            pending.close()
            source.replace(target)
        finally:
            pending.close()
            source.unlink(missing_ok=True)
    return target


class UpdateShutdown(QObject):
    aborted = Signal(str)

    def __init__(self, release: Release, installation: InstalledEquaxis, verified) -> None:
        app = QApplication.instance()
        super().__init__(app)
        self._app = app
        self._release = release
        self._installation = installation
        self._verified = verified
        self._windows = _windows()
        self._approved = {}
        self._position = 0
        self._work = None
        self._process = None
        self._timer = QTimer(self, interval=50)
        self._timer.timeout.connect(self._handoff_ready)
        self._committing = self._stopped = self._draining = False

    def start(self) -> None:
        if getattr(self._app, "_equaxis_update", None) is not None:
            self._abort("Подготовка обновления уже выполняется.")
            return
        self._app._equaxis_update = self
        QTimer.singleShot(0, self, self._confirm_next)

    def _available(self) -> bool:
        return set(_windows()) == set(self._windows) and all(not window.files.busy for window in self._windows)

    def _confirm_next(self) -> None:
        if self._stopped:
            return
        if not self._available() or QApplication.activeModalWidget() is not None:
            self._abort("Окна Equaxis изменились или заняты файловой операцией. Повторите обновление.")
            return
        while self._position < len(self._windows):
            window = self._windows[self._position]
            self._position += 1
            if window.session.is_modified:
                decision = window.files._unsaved()
                if self._stopped:
                    return
                if decision == "accept":
                    window.files.save(after=lambda: self._saved(window), aborted=self._save_aborted)
                    return
                if decision != "alternate":
                    self._abort("Подготовка обновления отменена.")
                    return
            self._remember(window)
        self._start_helper()

    def _remember(self, window) -> None:
        self._approved[window] = (window.session, window.document, window.files.path, window.files.revision)

    def _saved(self, window) -> None:
        if self._stopped:
            return
        if window.session.is_modified:
            self._abort("После сохранения документ изменился. Повторите обновление.")
            return
        self._remember(window)
        QTimer.singleShot(0, self, self._confirm_next)

    def _save_aborted(self) -> None:
        self._abort("Сохранение не завершилось. Подготовка обновления остановлена.")

    def _unchanged(self) -> bool:
        if not self._available() or QApplication.activeModalWidget() is not None:
            return False
        for window, (session, document, path, revision) in self._approved.items():
            if (window.session is not session or window.document is not document
                    or window.files.path != path or window.files.revision != revision):
                return False
        return True

    def _start_helper(self) -> None:
        if not self._unchanged():
            self._abort("Документы изменились во время подготовки. Повторите обновление.")
            return
        installation, release, verified = self._installation, self._release, self._verified
        if (current_installation(self._app.applicationVersion()) != installation
                or version_key(release.version) <= version_key(installation.version)
                or verified.path.name != release.installer.name or verified.size != release.installer.size):
            self._abort("Версия или регистрация Equaxis изменилась. Выполните проверку обновлений заново.")
            return
        try:
            directory = verified.path.parent
            helper = _cached_helper(directory)
            self._work = Path(mkdtemp(prefix="handoff-", dir=directory))
            args = [helper, self._work, verified.path, installation.directory, installation.registry_key,
                    installation.version, release.version, installation.gate, str(verified.size), verified.sha256]
            self._process = subprocess.Popen(args, cwd=directory, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as error:
            self._abort(f"Не удалось подготовить запуск установщика Equaxis.\n{error}")
            return
        self._deadline = monotonic() + _TIMEOUT
        self._timer.start()

    def _handoff_ready(self) -> None:
        if self._process.poll() is not None:
            message = "Не удалось подготовить запуск установщика Equaxis."
            try:
                message = (self._work / "error").read_text(encoding="utf-8-sig")
            except OSError:
                pass
            self._abort(message)
            return
        if not self._unchanged():
            self._abort("Документы изменились во время подготовки. Повторите обновление.")
            return
        if monotonic() >= self._deadline:
            self._abort("Подготовка обновления заняла слишком много времени. Повторите попытку.")
            return
        if not (self._work / "ready").is_file():
            return
        self._draining = True
        if all([window.calculation.drain_for_update() for window in self._windows]):
            self._close_windows()

    def _close_windows(self) -> None:
        self._timer.stop()
        self._committing = True
        quit_on_close = self._app.quitOnLastWindowClosed()
        self._app.setQuitOnLastWindowClosed(False)
        try:
            for window in self._windows:
                if not window.close_for_update():
                    self._committing = False
                    self._abort("Не удалось закрыть все окна Equaxis.")
                    return
            # The helper sees this only after every window has released its resources.
            with (self._work / "go").open("xb"):
                pass
        except OSError as error:
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.warning(None, "Обновление Equaxis", f"Не удалось передать управление установщику.\n{error}")
            self._committing = False
            self._abort("")
        finally:
            self._app.setQuitOnLastWindowClosed(quit_on_close)
        self._app.quit()

    def cancel(self) -> None:
        if not self._committing:
            self._abort("Подготовка обновления отменена.")

    def _abort(self, message: str) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._timer.stop()
        if self._work is not None:
            try:
                (self._work / "cancel").touch()
            except OSError:
                pass
        if self._draining:
            for window in set(_windows()).intersection(self._windows):
                window.calculation.resume_after_update_cancelled()
        if getattr(self._app, "_equaxis_update", None) is self:
            self._app._equaxis_update = None
        self.aborted.emit(message)
        self.deleteLater()

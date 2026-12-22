"""Update commands, startup scheduling and notifications for the desktop."""

from pathlib import Path
from time import time

from PySide6.QtCore import QLockFile, QObject, QSettings, QStandardPaths, Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from .update_releases import Release, UpdateResult, version_key


AUTOMATIC_KEY = "application/updates/automatic"
LAST_ATTEMPT_KEY = "application/updates/last_automatic_attempt"
_DAY_SECONDS = 24 * 60 * 60
_TITLE = "Обновления Equaxis"
_CHECKING = "Проверка обновлений Equaxis…"


class UpdateControls(QObject):
    def __init__(self, window) -> None:
        super().__init__(window)
        self.store = window.interface_settings.store
        self._check = None
        self._notice: QDialog | None = None
        self._manual = False

    @property
    def window(self):
        return self.parent()

    def add_actions(self) -> None:
        window = self.window
        window.menus["Справка"].addAction(window._action("check_updates", "Проверить обновления", self.check))
        menu = window.menus["Настройки"]
        action = window._action("automatic_updates", "Автоматически проверять обновления", self._set_automatic)
        action.setCheckable(True)
        action.setChecked(self._automatic_enabled())
        menu.aboutToShow.connect(lambda: action.setChecked(self._automatic_enabled()))
        menu.addAction(action)

    def _automatic_enabled(self) -> bool:
        return self.store.value(AUTOMATIC_KEY, True, type=bool)

    def _set_automatic(self, enabled: bool) -> None:
        self.store.setValue(AUTOMATIC_KEY, enabled)
        self.store.sync()
        if not enabled:
            for window in QApplication.topLevelWidgets():
                controls = getattr(window, "updates", None)
                if (isinstance(controls, UpdateControls) and controls.store is self.store
                        and controls._check is not None and not controls._manual):
                    controls._check.cancel()

    def check_on_startup(self) -> None:
        if self.window._closing or not self.window.isVisible() or not self._automatic_enabled():
            return
        if self._check is not None and self._check.pending:
            return
        if self._claim_automatic_attempt():
            self._start(manual=False)

    def _claim_automatic_attempt(self) -> bool:
        # Two independent desktop processes can start with the same user settings.
        if self.store.format() == QSettings.Format.IniFormat:
            path = Path(self.store.fileName()).with_suffix(".updates.lock")
        else:
            directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
            if not directory:
                return False
            path = Path(directory) / "updates.lock"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        lock = QLockFile(str(path))
        if not lock.tryLock(0):
            return False
        try:
            self.store.sync()
            if not self._automatic_enabled():
                return False
            now = int(time())
            try:
                last_attempt = int(self.store.value(LAST_ATTEMPT_KEY, 0))
            except (ValueError, TypeError):
                last_attempt = 0
            if now - last_attempt < _DAY_SECONDS:
                return False
            self.store.setValue(LAST_ATTEMPT_KEY, now)
            self.store.sync()
            return self.store.status() == QSettings.Status.NoError
        finally:
            lock.unlock()

    def check(self) -> None:
        self._start(manual=True)

    def _start(self, *, manual: bool) -> None:
        if self._notice is not None:
            self._notice.raise_()
            self._notice.activateWindow()
            return
        installed = QApplication.applicationVersion()
        try:
            version_key(installed)
        except ValueError:
            if manual:
                self._message("Не удалось определить установленную версию Equaxis.", warning=True)
            return
        if manual:
            self.window.statusBar().showMessage(_CHECKING)
        self._manual = self._manual or manual
        if self._check is None:
            from .update_network import ReleaseCheck

            self._check = ReleaseCheck(self)
            self._check.finished.connect(self._finished)
            self._check.failed.connect(self._failed)
        if not self._check.pending:
            self._check.start(installed)

    def _finish(self) -> bool:
        manual, self._manual = self._manual, False
        status = self.window.statusBar()
        if manual and status.currentMessage() == _CHECKING:
            status.clearMessage()
        return manual

    def _finished(self, result: UpdateResult) -> None:
        manual = self._finish()
        if result.release is not None:
            self._show_update(result.release, activate=manual)
        elif manual:
            self._message("Для более новых выпусков пока нет установщика Windows x64."
                          if result.missing_installer else "Новых стабильных версий Equaxis нет.")

    def _failed(self, error) -> None:
        from .update_network import UpdateError

        if self._finish():
            self._message({
                UpdateError.CONNECTION: "Не удалось подключиться к GitHub. Проверьте интернет-соединение.",
                UpdateError.TIMEOUT: "GitHub не ответил вовремя. Повторите проверку позже.",
                UpdateError.GITHUB: "GitHub Releases сейчас недоступен. Повторите проверку позже.",
                UpdateError.RATE_LIMIT: "GitHub ограничил число запросов. Повторите проверку позже.",
                UpdateError.RESPONSE: "GitHub вернул некорректные сведения о выпусках.",
            }[error], warning=True)

    def _message(self, message: str, *, warning: bool = False) -> None:
        icon = QMessageBox.Icon.Warning if warning else QMessageBox.Icon.Information
        box = QMessageBox(icon, _TITLE, message, QMessageBox.StandardButton.Ok, self.window)
        self._show_notice(box)

    def _show_update(self, release: Release, *, activate: bool) -> None:
        from .update_dialog import ReleaseNotice

        self._show_notice(ReleaseNotice(self.window, release, activate=activate))

    def _show_notice(self, dialog: QDialog) -> None:
        self._notice = dialog
        dialog.setModal(False)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(self._notice_finished)
        dialog.show()

    def _notice_finished(self) -> None:
        self._notice = None

    def close(self) -> None:
        if self._check is not None:
            self._check.cancel()
        if self._notice is not None:
            self._notice.reject()

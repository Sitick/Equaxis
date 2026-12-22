"""Non-modal release details and installer download controls."""

from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QLabel, QMessageBox, QPlainTextEdit, QProgressBar, QVBoxLayout,
)

from .update_releases import Release


def _update_directory() -> Path | None:
    directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    return Path(directory) / "updates" if directory else None


class ReleaseNotice(QDialog):
    def __init__(self, window, release: Release, *, activate: bool) -> None:
        super().__init__(window)
        self._release = release
        self._job = None
        self._verified = None
        self._operation = None
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not activate)
        self.setWindowTitle("Доступно обновление Equaxis")
        self.resize(600, 400)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Текущая версия: {QApplication.applicationVersion()}\n"
                                f"Доступная версия: {release.version}\n"
                                f"Дата выпуска: {release.published_at:%d.%m.%Y}", self))
        layout.addWidget(QLabel("Список изменений", self))
        notes = QPlainTextEdit(self)
        notes.setReadOnly(True)
        notes.setAccessibleName("Список изменений")
        notes.setPlainText(release.notes.strip() or "Автор выпуска не добавил описание изменений.")
        layout.addWidget(notes)
        self._status = QLabel(self)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._progress_bar = QProgressBar(self)
        self._progress_bar.setAccessibleName("Ход загрузки обновления")
        self._progress_bar.hide()
        layout.addWidget(self._progress_bar)

        buttons = QDialogButtonBox(self)
        self._download_button = buttons.addButton("Скачать обновление", QDialogButtonBox.ButtonRole.ActionRole)
        self._download_button.clicked.connect(self._start_download)
        self._install_button = buttons.addButton("Установить и перезапустить", QDialogButtonBox.ButtonRole.ActionRole)
        self._install_button.hide()
        self._install_button.clicked.connect(self._install_update)
        page = buttons.addButton("Открыть страницу выпуска", QDialogButtonBox.ButtonRole.ActionRole)
        page.clicked.connect(self._open_release)
        self._cancel_button = buttons.addButton("Отменить загрузку", QDialogButtonBox.ButtonRole.ActionRole)
        self._cancel_button.hide()
        self._cancel_button.clicked.connect(self._cancel_download)
        later = buttons.addButton("Позже", QDialogButtonBox.ButtonRole.RejectRole)
        later.setDefault(True)
        buttons.rejected.connect(self.reject)
        self.finished.connect(self._cancel_download)
        self.finished.connect(self._cancel_install)
        layout.addWidget(buttons)

    def _open_release(self) -> None:
        if QDesktopServices.openUrl(QUrl(self._release.url)):
            if self._job is None:
                self.accept()
        else:
            self.parentWidget().statusBar().showMessage("Не удалось открыть страницу выпуска в браузере.", 5000)

    def _start_download(self) -> None:
        if self._job is not None or self._operation is not None:
            return
        directory = _update_directory()
        if directory is None:
            self._status.setText("Каталог обновлений недоступен.")
            return
        from .update_download import InstallerDownload

        self._job = InstallerDownload(self._release.installer, directory, QApplication.instance())
        self._job.progress.connect(self._show_progress)
        self._job.finished.connect(self._download_finished)
        self._job.finished.connect(self._job.deleteLater)
        self._download_button.setEnabled(False)
        self._verified = None
        self._install_button.hide()
        self._cancel_button.setEnabled(True)
        self._cancel_button.show()
        self._show_progress(0, self._release.installer.size)
        self._job.start()

    def _show_progress(self, current: int, total: int) -> None:
        mib = 1024 * 1024
        self._progress_bar.setValue(current * 100 // total)
        self._progress_bar.show()
        self._status.setText(f"{current / mib:.2f} МиБ из {total / mib:.2f} МиБ")

    def _cancel_download(self) -> None:
        if self._job is not None:
            self._cancel_button.setEnabled(False)
            self._job.requestInterruption()

    def _download_finished(self) -> None:
        from .update_download import DownloadError

        job, self._job = self._job, None
        self._cancel_button.hide()
        self._download_button.setEnabled(True)
        if job.path is not None:
            from .update_installation import current_installation
            from .update_shutdown import HELPER

            self._verified = job.verified
            self._progress_bar.setValue(100)
            self._status.setText(f"Обновление проверено и готово к установке.\n{job.path}")
            self._install_button.setVisible(HELPER.is_file() and
                                           current_installation(QApplication.applicationVersion()) is not None)
            return
        self._progress_bar.hide()
        self._status.setText({
            DownloadError.CANCELLED: "Загрузка отменена.",
            DownloadError.BUSY: "Это обновление уже загружается или проверяется в другом окне Equaxis.",
            DownloadError.CONNECTION: "Не удалось подключиться к GitHub. Проверьте интернет-соединение.",
            DownloadError.TIMEOUT: "Истекло время ожидания загрузки. Повторите попытку позже.",
            DownloadError.TLS: "Не удалось установить защищённое соединение с GitHub.",
            DownloadError.INTERRUPTED: "Соединение прервалось. Повторите загрузку.",
            DownloadError.GITHUB: "GitHub не предоставил файл. Повторите загрузку или откройте страницу выпуска.",
            DownloadError.REDIRECT: "GitHub указал недопустимый адрес загрузки.",
            DownloadError.DISK_SPACE: "Недостаточно свободного места для сохранения обновления.",
            DownloadError.FILE: "Не удалось прочитать или сохранить файл в каталоге обновлений.",
            DownloadError.LIMIT: "Размер установщика превышает допустимый предел.",
            DownloadError.SIZE: "Размер загруженного файла отличается от размера установщика.",
            DownloadError.CHECKSUM: "Достоверная контрольная сумма SHA-256 установщика недоступна.",
            DownloadError.MISMATCH: "Контрольные суммы SHA-256 не совпадают.",
        }.get(job.error, "Проверка установщика завершилась ошибкой."))

    def _install_update(self) -> None:
        from .update_installation import current_installation
        from .update_shutdown import HELPER, UpdateShutdown

        if self._operation is not None or self._job is not None or self._verified is None:
            return
        installation = current_installation(QApplication.applicationVersion())
        if installation is None or not HELPER.is_file():
            self._status.setText("Для этой установки откройте страницу выпуска.")
            return
        answer = QMessageBox.question(
            self, "Установка обновления",
            "Equaxis проверит открытые документы и закроет окна перед запуском мастера. Продолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._operation = UpdateShutdown(self._release, installation, self._verified)
        self._operation.aborted.connect(self._install_aborted)
        self._install_button.setEnabled(False)
        self._download_button.setEnabled(False)
        self._status.setText("Подготовка к установке обновления…")
        self._operation.start()

    def _install_aborted(self, message: str) -> None:
        self._operation = None
        self._status.setText(message)
        self._install_button.setEnabled(True)
        self._download_button.setEnabled(True)

    def _cancel_install(self) -> None:
        if self._operation is not None:
            self._operation.cancel()

"""Download and verify a release asset in a short-lived Qt worker thread."""

import errno
import hashlib
import os
import re
import shutil
import stat
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

from PySide6.QtCore import QCoreApplication, QEventLoop, QLockFile, QThread, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from .update_network import github_request
from .update_releases import Installer, RELEASES_URL


MAX_INSTALLER_BYTES = 512 * 1024 * 1024
_BLOCK = 128 * 1024
_CHECKSUM_BYTES = 4096
_IDLE_TIMEOUT_MS = 15_000
_JOB_TIMEOUT_SECONDS = 15 * 60
_REDIRECT_LIMIT = 5
_ASSET_HOSTS = {
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
}


class DownloadError(Enum):
    CANCELLED = auto()
    BUSY = auto()
    CONNECTION = auto()
    TIMEOUT = auto()
    TLS = auto()
    INTERRUPTED = auto()
    GITHUB = auto()
    REDIRECT = auto()
    DISK_SPACE = auto()
    FILE = auto()
    LIMIT = auto()
    SIZE = auto()
    CHECKSUM = auto()
    MISMATCH = auto()


class DownloadFailure(Exception):
    def __init__(self, reason: DownloadError) -> None:
        self.reason = reason
        super().__init__(reason.name)


@dataclass(frozen=True)
class VerifiedInstaller:
    path: Path
    size: int
    sha256: str


def _expected_digest(metadata: str | None, sidecar: bytes | None, name: str) -> str:
    expected = None
    if metadata is not None:
        match = re.fullmatch(r"sha256:([a-fA-F0-9]{64})", metadata)
        if match is None:
            raise DownloadFailure(DownloadError.CHECKSUM)
        expected = match[1].lower()
    if sidecar is not None:
        try:
            line = sidecar.decode("ascii").strip()
        except UnicodeDecodeError as error:
            raise DownloadFailure(DownloadError.CHECKSUM) from error
        match = re.fullmatch(r"([a-fA-F0-9]{64})(?:[ \t]+\*?([^\r\n]+))?", line)
        if match is None or match[2] not in (None, name):
            raise DownloadFailure(DownloadError.CHECKSUM)
        published = match[1].lower()
        if expected is not None and published != expected:
            raise DownloadFailure(DownloadError.MISMATCH)
        expected = published
    if expected is None:
        raise DownloadFailure(DownloadError.CHECKSUM)
    return expected


def _allowed_url(url: QUrl) -> bool:
    if not url.isValid() or url.scheme() != "https" or url.userInfo() or url.port(443) != 443:
        return False
    if url.host() in _ASSET_HOSTS:
        return True
    return url.host() == "github.com" and url.path().startswith(QUrl(RELEASES_URL).path() + "/download/")


class InstallerDownload(QThread):
    progress = Signal(int, int)

    def __init__(self, installer: Installer, directory: Path, parent: QCoreApplication | None = None) -> None:
        super().__init__(parent)
        self.installer = installer
        self.directory = directory
        self.verified: VerifiedInstaller | None = None
        self.error: DownloadError | None = None
        self._last_progress = 0.0
        if parent is not None:
            parent.aboutToQuit.connect(self._stop_at_exit)

    def _stop_at_exit(self) -> None:
        self.requestInterruption()
        self.wait()

    @property
    def path(self) -> Path | None:
        return self.verified.path if self.verified is not None else None

    def run(self) -> None:
        self._deadline = monotonic() + _JOB_TIMEOUT_SECONDS
        try:
            self.verified = self._download()
        except DownloadFailure as error:
            self.error = error.reason
        except OSError as error:
            self.error = _file_error(error)

    def _check_active(self) -> None:
        if self.isInterruptionRequested():
            raise DownloadFailure(DownloadError.CANCELLED)
        if monotonic() >= self._deadline:
            raise DownloadFailure(DownloadError.TIMEOUT)

    def _download(self) -> VerifiedInstaller:
        installer = self.installer
        match = re.fullmatch(r"Equaxis-([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9})-windows-x64-Setup\.exe",
                             installer.name)
        if (match is None or installer.url not in (f"{RELEASES_URL}/download/v{match[1]}/{installer.name}",
                                                    f"{RELEASES_URL}/download/{match[1]}/{installer.name}")
                or (installer.checksum_url is not None and installer.checksum_url != installer.url + ".sha256")):
            raise DownloadFailure(DownloadError.REDIRECT)
        if not 0 < installer.size <= MAX_INSTALLER_BYTES:
            raise DownloadFailure(DownloadError.LIMIT)
        self._check_active()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.resolve() != self.directory.parent.resolve() / self.directory.name:
            raise DownloadFailure(DownloadError.FILE)
        target = self.directory / installer.name
        lock = QLockFile(str(target.with_suffix(".lock")))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            reason = DownloadError.BUSY if lock.error() == QLockFile.LockError.LockFailedError else DownloadError.FILE
            raise DownloadFailure(reason)
        try:
            return self._download_locked(target)
        finally:
            lock.unlock()

    def _download_locked(self, target: Path) -> VerifiedInstaller:
        installer = self.installer
        manager = QNetworkAccessManager()
        sidecar = None
        if installer.checksum_url is not None:
            data = bytearray()
            self._fetch(manager, QUrl(installer.checksum_url), _CHECKSUM_BYTES, data.extend,
                        overflow=DownloadError.CHECKSUM)
            sidecar = bytes(data)
        expected = _expected_digest(installer.digest, sidecar, installer.name)
        verified = VerifiedInstaller(target, installer.size, expected)
        if self._valid_cached_file(target, expected):
            return verified
        if shutil.disk_usage(self.directory).free < installer.size:
            raise DownloadFailure(DownloadError.DISK_SPACE)
        temporary = None
        try:
            digest = hashlib.sha256()
            with NamedTemporaryFile(dir=self.directory, prefix=f".{installer.name}.", suffix=".part",
                                    delete=False) as output:
                temporary = Path(output.name)

                def write(block: bytes) -> None:
                    if output.write(block) != len(block):
                        raise DownloadFailure(DownloadError.FILE)
                    digest.update(block)

                size = self._fetch(manager, QUrl(installer.url), installer.size, write, progress=True)
                if size != installer.size:
                    raise DownloadFailure(DownloadError.SIZE)
                if digest.hexdigest() != expected:
                    raise DownloadFailure(DownloadError.MISMATCH)
                output.flush()
                os.fsync(output.fileno())
            self._check_active()
            temporary.replace(target)
            temporary = None
            return verified
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _valid_cached_file(self, target: Path, expected: str) -> bool:
        try:
            saved = target.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(saved.st_mode):
            raise DownloadFailure(DownloadError.FILE)
        if saved.st_size == self.installer.size:
            digest = hashlib.sha256()
            size = 0
            with target.open("rb") as source:
                while block := source.read(_BLOCK):
                    self._check_active()
                    size += len(block)
                    if size > self.installer.size:
                        break
                    digest.update(block)
                    self._report_progress(size)
            if size == self.installer.size and digest.hexdigest() == expected:
                self._check_active()
                return True
            self.progress.emit(0, self.installer.size)
        target.unlink()
        return False

    def _report_progress(self, size: int) -> None:
        now = monotonic()
        if now - self._last_progress >= 0.1 or size == self.installer.size:
            self._last_progress = now
            self.progress.emit(size, self.installer.size)

    def _fetch(self, manager, url: QUrl, limit: int, consume, *, progress: bool = False,
               overflow: DownloadError = DownloadError.SIZE) -> int:
        for _ in range(_REDIRECT_LIMIT + 1):
            self._check_active()
            if not _allowed_url(url):
                raise DownloadFailure(DownloadError.REDIRECT)
            size, redirect = self._receive(manager, url, limit, consume, progress, overflow)
            if redirect is None:
                return size
            url = url.resolved(redirect)
        raise DownloadFailure(DownloadError.REDIRECT)

    def _receive(self, manager, url, limit, consume, progress, overflow) -> tuple[int, QUrl | None]:
        request = github_request(url)
        request.setRawHeader(b"Accept-Encoding", b"identity")
        request.setTransferTimeout(_IDLE_TIMEOUT_MS)
        reply = manager.get(request)
        reply.setReadBufferSize(_BLOCK)
        loop = QEventLoop()
        timer = QTimer(interval=50)
        size = 0
        failure = None
        status_attribute = QNetworkRequest.Attribute.HttpStatusCodeAttribute

        def guarded(action) -> None:
            nonlocal failure
            if failure is not None:
                return
            try:
                self._check_active()
                action()
            except DownloadFailure as error:
                failure = error.reason
                reply.abort()
            except OSError as error:
                failure = _file_error(error)
                reply.abort()

        def read() -> None:
            nonlocal size
            block = bytes(reply.readAll())
            if reply.attribute(status_attribute) != 200 or not block:
                return
            size += len(block)
            if size > limit:
                raise DownloadFailure(overflow)
            consume(block)
            if progress:
                self._report_progress(size)

        def data_ready() -> None:
            guarded(read)

        def check_active() -> None:
            guarded(lambda: None)

        timer.timeout.connect(check_active)
        reply.readyRead.connect(data_ready)
        reply.finished.connect(loop.quit)
        try:
            timer.start()
            if not reply.isFinished():
                loop.exec()
            data_ready()
            if failure is not None:
                raise DownloadFailure(failure)
            status = reply.attribute(status_attribute)
            error = reply.error()
            network_error = QNetworkReply.NetworkError
            # Qt 6.8 reports a transfer timeout as an aborted reply. An explicit
            # abort in guarded() is already handled by failure above.
            if error in (network_error.TimeoutError, network_error.OperationCanceledError):
                raise DownloadFailure(DownloadError.TIMEOUT)
            if error == network_error.SslHandshakeFailedError:
                raise DownloadFailure(DownloadError.TLS)
            if error != network_error.NoError:
                if status == 200:
                    raise DownloadFailure(DownloadError.INTERRUPTED)
                raise DownloadFailure(DownloadError.CONNECTION if status is None else DownloadError.GITHUB)
            if status in (301, 302, 303, 307, 308):
                redirect = reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute)
                if not isinstance(redirect, QUrl) or redirect.isEmpty():
                    raise DownloadFailure(DownloadError.REDIRECT)
                return 0, redirect
            if status != 200:
                raise DownloadFailure(DownloadError.GITHUB)
            return size, None
        finally:
            timer.stop()
            reply.readyRead.disconnect(data_ready)
            reply.deleteLater()


def _file_error(error: OSError) -> DownloadError:
    return (DownloadError.DISK_SPACE if error.errno == errno.ENOSPC or getattr(error, "winerror", None) == 112
            else DownloadError.FILE)

"""Asynchronous access to the public GitHub Releases API."""

from enum import Enum, auto

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from .update_releases import RELEASES_API, UpdateResult, select_update


_TIMEOUT_MS = 10_000
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class UpdateError(Enum):
    CONNECTION = auto()
    TIMEOUT = auto()
    GITHUB = auto()
    RATE_LIMIT = auto()
    RESPONSE = auto()


def github_request(url: QUrl) -> QNetworkRequest:
    request = QNetworkRequest(url)
    request.setRawHeader(b"User-Agent", b"Equaxis")
    request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                         QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
    return request


class ReleaseCheck(QObject):
    finished = Signal(object)
    failed = Signal(object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._manager = QNetworkAccessManager(self)
        self._manager.finished.connect(self._receive)
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(lambda: self._fail(UpdateError.TIMEOUT))
        self._reply: QNetworkReply | None = None

    @property
    def pending(self) -> bool:
        return self._reply is not None

    def start(self, installed: str) -> None:
        self._installed = installed
        self._page = 1
        self._result = UpdateResult()
        self._timer.start(_TIMEOUT_MS)
        self._request_page()

    def _request_page(self) -> None:
        request = github_request(QUrl(f"{RELEASES_API}?per_page=30&page={self._page}"))
        request.setRawHeader(b"Accept", b"application/vnd.github+json")
        request.setRawHeader(b"X-GitHub-Api-Version", b"2022-11-28")
        self._body = bytearray()
        self._reply = self._manager.get(request)
        self._reply.setReadBufferSize(64 * 1024)
        self._reply.readyRead.connect(self._read)

    def _read(self) -> None:
        if self._reply is not None:
            self._body.extend(bytes(self._reply.readAll()))
            if len(self._body) > _MAX_RESPONSE_BYTES:
                self._fail(UpdateError.RESPONSE)

    def _receive(self, reply: QNetworkReply) -> None:
        reply.deleteLater()
        if reply is not self._reply:
            return
        self._read()
        if not self.pending:
            return
        self._reply = None
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        error = reply.error()
        if status == 429 or (status == 403 and (
                reply.rawHeader("X-RateLimit-Remaining") == b"0" or reply.hasRawHeader("Retry-After")
                or b"rate limit" in self._body.lower())):
            self._fail(UpdateError.RATE_LIMIT)
        elif error == QNetworkReply.NetworkError.TimeoutError:
            self._fail(UpdateError.TIMEOUT)
        elif status is None:
            self._fail(UpdateError.CONNECTION)
        elif status != 200 or error != QNetworkReply.NetworkError.NoError:
            self._fail(UpdateError.GITHUB)
        else:
            try:
                self._result = select_update(self._body, self._installed, self._result)
            except (ValueError, RecursionError):
                self._fail(UpdateError.RESPONSE)
                return
            if b'rel="next"' in bytes(reply.rawHeader("Link")):
                self._page += 1
                self._request_page()
            else:
                self._timer.stop()
                self.finished.emit(self._result)

    def _fail(self, error: UpdateError) -> None:
        self.cancel()
        self.failed.emit(error)

    def cancel(self) -> None:
        self._timer.stop()
        reply, self._reply = self._reply, None
        if reply is not None and not reply.isFinished():
            reply.abort()

"""Asynchronous transport and scheduling for one formula in a Qt window."""

from dataclasses import replace

from PySide6.QtCore import QObject, QProcess, QTimer, Signal

from equaxis.engine import CalculationSettings, Diagnostic, DisplaySettings, IsolatedResult, IsolatedStatus
from equaxis.engine.isolated import (
    MAX_ISOLATED_REPLY_BYTES, IsolatedRequest, decode_isolated_result, format_request, isolated_failure,
    isolated_session_command,
)
from equaxis.engine.limits import DEFAULT_LIMITS

from .evaluation import EvaluationController, EvaluationPhase
from .model import Editable, EditNode, Kind


_REFORMATTABLE = (IsolatedStatus.VALUE, IsolatedStatus.FORMAT_ERROR)


class EvaluationProcess(QObject):
    reply_limit = MAX_ISOLATED_REPLY_BYTES
    replied = Signal(int, object, object)
    available = Signal()

    def __init__(self, parent: QObject | None = None, *, timeout_ms: int = 5000, command: list[str] | None = None):
        super().__init__(parent)
        self._command = isolated_session_command() if command is None else command
        self._timeout_ms = timeout_ms
        self._process = QProcess(self)
        self._process.started.connect(self._started)
        self._process.readyReadStandardOutput.connect(self._read)
        self._process.readyReadStandardError.connect(self._process.readAllStandardError)
        self._process.errorOccurred.connect(self._process_error)
        self._process.finished.connect(self._finished)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(self._expired)
        self._revision: int | None = None
        self._display: DisplaySettings | None = None
        self._payload = b""
        self._buffer = b""
        self._reusable = False
        self._limits = DEFAULT_LIMITS
        self._next_id = 0
        self._request_id: int | None = None
        self._requires_id = False

    @property
    def idle(self) -> bool:
        return self._process.state() == QProcess.ProcessState.NotRunning

    @property
    def can_format(self) -> bool:
        return self._reusable and self._display is None and not self.idle

    def _number_request(self, *, required: bool) -> int:
        self._next_id += 1
        self._request_id = self._next_id
        self._requires_id = required
        return self._request_id

    def start(
        self, revision: int, request: IsolatedRequest, display: DisplaySettings, *, unit: str | None = None,
    ) -> None:
        assert self.idle
        self._revision, self._display = revision, display
        self._limits = request.limits
        self._reusable = False
        self._payload = request.encode(
            display, unit=unit, request_id=self._number_request(required=unit is not None or request.catalog_only),
        )
        self._timeout.start(self._timeout_ms)
        self._process.start(self._command[0], self._command[1:])

    def reformat(self, display: DisplaySettings, *, unit: str | None = None) -> None:
        assert self.can_format
        self._display = display
        self._timeout.start(self._timeout_ms)
        self._write(format_request(display, unit=unit, request_id=self._number_request(required=True)))

    def cancel(self) -> None:
        self._timeout.stop()
        self._revision = self._display = None
        self._request_id = None
        self._payload = self._buffer = b""
        self._reusable = False
        if not self.idle:
            self._process.kill()

    def close(self) -> None:
        self.cancel()
        if not self.idle:
            self._process.waitForFinished(1000)

    def _started(self) -> None:
        if self._revision is None:
            self._process.kill()
            return
        payload, self._payload = self._payload, b""
        self._write(payload)

    def _write(self, payload: bytes) -> None:
        if self._process.write(payload) == -1:
            self._fail("worker_failed", "Не удалось отправить запрос вычислителю")

    def _read(self) -> None:
        chunk = bytes(self._process.readAllStandardOutput())
        if self._revision is None or self._display is None:
            return
        self._buffer += chunk
        if len(self._buffer) > self.reply_limit:
            self._fail("worker_failed", "Превышен размер ответа вычислителя")
            return
        line, delimiter, rest = self._buffer.partition(b"\n")
        if not delimiter:
            return
        try:
            if rest.strip():
                raise ValueError("Unexpected extra reply")
            result = self._decode_reply(line)
            if (result.request_id is not None or self._requires_id) and result.request_id != self._request_id:
                raise ValueError("Mismatched request identifier")
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            self._fail("worker_failed", "Некорректный ответ вычислителя")
            return
        revision, display = self._revision, self._display
        self._display = None
        self._buffer = b""
        self._timeout.stop()
        self._reusable = self._can_reuse(result)
        self.replied.emit(revision, display, result)

    def _fail(self, code: str, message: str) -> None:
        revision, display = self._revision, self._display
        self.cancel()
        if revision is not None and display is not None:
            self.replied.emit(revision, display, self._failure(Diagnostic(code, message)))

    def _decode_reply(self, line):
        return decode_isolated_result(line, limits=self._limits)

    def _can_reuse(self, result):
        return result.status in _REFORMATTABLE

    def _failure(self, diagnostic):
        return isolated_failure(diagnostic)

    def _expired(self) -> None:
        self._fail("evaluation_timeout", "Истекло время ожидания вычисления")

    def _process_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._finished()

    def _finished(self, *_: object) -> None:
        self._read()
        if self._display is not None:
            self._fail("worker_failed", "Процесс вычислителя завершился без ответа")
        self._reusable = False
        self.available.emit()


class QtEvaluation(QObject):
    changed = Signal(object)
    catalog_changed = Signal(object)

    def __init__(
        self, parent: QObject | None = None, *, worker: EvaluationProcess | None = None, debounce_ms: int = 150,
    ):
        super().__init__(parent)
        self.controller = EvaluationController()
        self.display = DisplaySettings()
        self.preferred_unit: str | None = None
        self.previous_unit: str | None = None
        self.has_previous_unit = False
        self.catalog = ()
        self._catalog_dirty = False
        self._catalog_revision: int | None = None
        self._unit_rollback: tuple[str | None, str | None, bool] | None = None
        self.worker = EvaluationProcess(self) if worker is None else worker
        self.worker.replied.connect(self._receive)
        self.worker.available.connect(self._start_if_ready)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(debounce_ms)
        self._debounce.timeout.connect(self._start_if_ready)
        self._closed = False

    def update(
        self, *, tree: Editable | None = None, definitions: str | None = None,
        calculation: CalculationSettings | None = None,
    ) -> None:
        controller = self.controller
        old_tree, old_definitions, old_calculation = controller.tree, controller.definitions, controller.calculation
        if self._closed or not controller.update(tree=tree, definitions=definitions, calculation=calculation):
            return
        if (
            controller.definitions != old_definitions or controller.calculation != old_calculation
            or isinstance(old_tree, EditNode) and old_tree.kind == Kind.UNIT_DEFINITION and old_tree != controller.tree
        ):
            self._set_catalog(())
            self._catalog_dirty = any(line.lstrip().startswith("unit ") for line in controller.definitions.splitlines())
        if self._catalog_revision is not None:
            self._catalog_dirty = True
        self._catalog_revision = None
        if self._unit_rollback is not None:
            self.preferred_unit, self.previous_unit, self.has_previous_unit = self._unit_rollback
            self._unit_rollback = None
        self._debounce.stop()
        if controller.view.phase == EvaluationPhase.WAITING or self._catalog_dirty:
            self._debounce.start()
        self.worker.cancel()
        self.changed.emit(self.controller.view)

    def _set_catalog(self, entries: tuple) -> None:
        if entries != self.catalog:
            self.catalog = entries
            self.catalog_changed.emit(entries)

    def set_result_unit(self, unit: str | None) -> bool:
        view = self.controller.view
        if (
            self._closed or view.phase != EvaluationPhase.VALUE or view.result.dimension is None
        ):
            return False
        if self.preferred_unit == unit and view.result.active_unit == unit:
            return True
        self._unit_rollback = self.preferred_unit, self.previous_unit, self.has_previous_unit
        self.previous_unit, self.has_previous_unit = self.preferred_unit, True
        self.preferred_unit = unit
        self.controller.start_format(preserve_value=True)
        self.changed.emit(self.controller.view)
        self._format()
        return True

    def restore_result_unit(self) -> bool:
        return self.has_previous_unit and self.set_result_unit(self.previous_unit)

    def reset_result_unit(self) -> bool:
        if self.set_result_unit(None):
            return True
        if self._closed or self.preferred_unit is None or self.controller.view.phase == EvaluationPhase.RUNNING:
            return False
        self.previous_unit, self.has_previous_unit = self.preferred_unit, True
        self.preferred_unit = None
        view = self.controller.view
        if view.result is not None:
            self.controller.view = replace(view, result=replace(view.result, unit_issue=None))
        self.changed.emit(self.controller.view)
        return True

    def set_display(self, display: DisplaySettings) -> None:
        if self._closed or self.display == display:
            return
        self.display = display
        view = self.controller.view
        if view.phase == EvaluationPhase.RUNNING or view.result is None or view.result.status not in _REFORMATTABLE:
            return
        self.controller.start_format()
        self.changed.emit(self.controller.view)
        self._format()

    def _format(self) -> None:
        if self.worker.can_format:
            if self.preferred_unit is not None:
                self.worker.reformat(self.display, unit=self.preferred_unit)
            else:
                self.worker.reformat(self.display)
        elif self.worker.idle and self.controller.retry_missing_value():
            self._start_if_ready()
        else:
            self._receive(self.controller.view.revision, self.display, isolated_failure(
                Diagnostic("worker_failed", "Вычисленное значение больше недоступно"),
            ))

    def _start_if_ready(self) -> None:
        if self._closed or self._debounce.isActive() or not self.worker.idle:
            return
        revision = self.controller.view.revision
        if (request := self.controller.start(revision)) is not None:
            if self.preferred_unit is not None:
                self.worker.start(revision, request, self.display, unit=self.preferred_unit)
            else:
                self.worker.start(revision, request, self.display)
            self.changed.emit(self.controller.view)
        elif self._catalog_dirty:
            self._catalog_revision = revision
            self.worker.start(revision, IsolatedRequest(
                "", self.controller.definitions, self.controller.calculation, self.controller.limits, catalog_only=True,
            ), self.display)

    def _receive(self, revision: int, display: DisplaySettings, result: IsolatedResult) -> None:
        if self._closed or revision != self.controller.view.revision:
            return
        self._set_catalog(result.custom_units)
        self._catalog_dirty = False
        if revision == self._catalog_revision:
            self._catalog_revision = None
            return
        if self._unit_rollback is not None:
            if result.unit_issue is not None or result.status not in _REFORMATTABLE:
                self.preferred_unit, self.previous_unit, self.has_previous_unit = self._unit_rollback
                previous = self.controller.view.result
                if result.unit_issue is not None and result.status == IsolatedStatus.FORMAT_ERROR and previous is not None:
                    result = replace(previous, unit_issue=result.unit_issue)
            self._unit_rollback = None
        if display != self.display and result.status in _REFORMATTABLE:
            self._format()
        elif self.controller.accept(revision, result):
            self.changed.emit(self.controller.view)

    def close(self) -> None:
        self._closed = True
        self._debounce.stop()
        self.worker.close()

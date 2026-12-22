"""Asynchronous transport and scheduling for one formula in a Qt window."""

from dataclasses import replace
from time import monotonic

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


class WorkerTransport(QObject):
    """Own a QProcess, its deadline, and the lifetime of buffered stdout."""

    replied = Signal(int, object, object)
    available = Signal()

    def __init__(self, parent, *, command):
        super().__init__(parent)
        self._command = command
        self._process = QProcess(self)
        self._process.started.connect(self._started)
        self._process.readyReadStandardOutput.connect(self._read)
        self._process.readyReadStandardError.connect(self._process.readAllStandardError)
        self._process.errorOccurred.connect(self._process_error)
        self._process.finished.connect(self._finished)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(self._expired)
        self._read_timer = QTimer(self)
        self._read_timer.setSingleShot(True)
        self._read_timer.timeout.connect(self._drain)
        self._buffer = b""
        self._finishing = self._closing = False

    @property
    def idle(self) -> bool:
        return not self._finishing and self._process.state() == QProcess.ProcessState.NotRunning

    @property
    def running(self) -> bool:
        return not self._finishing and self._process.state() == QProcess.ProcessState.Running

    @property
    def accepts_output(self) -> bool:
        return self.busy

    @property
    def consumed_reply_bytes(self) -> int:
        return 0

    def _start_process(self) -> None:
        self._process.start(self._command[0], self._command[1:])

    def _wait_for_reply(self, timeout_ms) -> None:
        self._timeout.start(timeout_ms)

    def _reply_received(self) -> None:
        self._timeout.stop()

    def _clear_output(self) -> None:
        self._read_timer.stop()
        self._buffer = b""

    def _next_line(self) -> bytes | None:
        line, delimiter, rest = self._buffer.partition(b"\n")
        if not delimiter:
            return None
        self._buffer = rest
        return line

    def _has_line(self) -> bool:
        return b"\n" in self._buffer

    def _has_extra_output(self) -> bool:
        return bool(self._buffer.strip())

    def _defer_read(self) -> None:
        self._read_timer.start(0)

    def _collect_output(self) -> bool:
        chunk = bytes(self._process.readAllStandardOutput())
        if not self.accepts_output:
            return False
        self._buffer += chunk
        if len(self._buffer) + self.consumed_reply_bytes > self.reply_limit:
            self._fail("worker_failed", "Превышен размер ответа вычислителя")
            return False
        return True

    def _read(self) -> None:
        if self._collect_output() and not self._read_timer.isActive():
            self._drain()

    def _write(self, payload: bytes) -> None:
        if self._process.write(payload) == -1:
            self._fail("worker_failed", "Не удалось отправить запрос вычислителю")

    def cancel(self) -> None:
        self._reply_received()
        self._clear_output()
        self._reset_session()
        if self._process.state() != QProcess.ProcessState.NotRunning:
            self._process.kill()

    def close(self) -> None:
        self._closing = True
        self.cancel()
        deadline = monotonic() + 1
        while self._process.state() != QProcess.ProcessState.NotRunning:
            remaining_ms = round((deadline - monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            # A pipe error can end the wait before Qt observes process exit.
            self._process.waitForFinished(remaining_ms)

    def _fail(self, code: str, message: str) -> None:
        failure = self._failure_reply(Diagnostic(code, message))
        self.cancel()
        if failure is not None:
            self.replied.emit(*failure)

    def _expired(self) -> None:
        self._fail("evaluation_timeout", "Истекло время ожидания вычисления")

    def _process_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._finished()

    def _notify_available(self) -> None:
        if not (self._finishing or self._closing):
            self.available.emit()

    def _finished(self, *_: object) -> None:
        # A reply emitted while draining the last bytes must not start another
        # request until the terminating session has released all its state.
        self._finishing = True
        self._read_timer.stop()
        try:
            if self._collect_output():
                self._drain(final=True)
            if self.busy:
                self._fail("worker_failed", "Процесс вычислителя завершился без ответа")
            else:
                self.cancel()
        finally:
            self._finishing = False
        self._notify_available()


class EvaluationProcess(WorkerTransport):
    reply_limit = MAX_ISOLATED_REPLY_BYTES

    def __init__(self, parent: QObject | None = None, *, timeout_ms: int = 5000, command: list[str] | None = None):
        super().__init__(parent, command=isolated_session_command() if command is None else command)
        self._timeout_ms = timeout_ms
        self._limits = DEFAULT_LIMITS
        self._next_id = 0
        self._reset_session()

    @property
    def busy(self) -> bool:
        return self._display is not None

    @property
    def can_format(self) -> bool:
        return self._reusable and not self.busy and self.running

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
        self._wait_for_reply(self._timeout_ms)
        self._start_process()

    def reformat(self, display: DisplaySettings, *, unit: str | None = None) -> None:
        assert self.can_format
        self._display = display
        self._wait_for_reply(self._timeout_ms)
        self._write(format_request(display, unit=unit, request_id=self._number_request(required=True)))

    def _reset_session(self) -> None:
        self._revision = self._display = None
        self._request_id = None
        self._payload = b""
        self._requires_id = self._reusable = False

    def _started(self) -> None:
        if self.busy:
            payload, self._payload = self._payload, b""
            self._write(payload)
        else:
            self.cancel()

    def _drain(self, *, final=False) -> None:
        if not self.busy or (line := self._next_line()) is None:
            return
        try:
            if self._has_extra_output():
                raise ValueError("Unexpected extra reply")
            result = decode_isolated_result(line, limits=self._limits)
            if (result.request_id is not None or self._requires_id) and result.request_id != self._request_id:
                raise ValueError("Mismatched request identifier")
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            self._fail("worker_failed", "Некорректный ответ вычислителя")
            return
        revision, display = self._revision, self._display
        self._display = None
        self._clear_output()
        self._reply_received()
        self._reusable = result.status in _REFORMATTABLE
        self.replied.emit(revision, display, result)

    def _failure_reply(self, diagnostic):
        if self.busy:
            return self._revision, self._display, isolated_failure(diagnostic)
        return None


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

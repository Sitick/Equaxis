"""Persistent document worker, bounded frames and latest-revision scheduling."""

from dataclasses import replace
from time import monotonic
from PySide6.QtCore import QObject, QTimer, Signal

from equaxis.engine import ComputationMode, Diagnostic, DisplaySettings
from equaxis.engine.isolated import worker_python
from equaxis.math_editor.evaluation_process import EvaluationProcess
from .calculation_controller import CalculationController
from .calculation_protocol import (
    MAX_REPLY_BYTES, MAX_REQUEST_BYTES, CalculationReply, ReplyBasis, _read_reply_data, _format_data, _snapshot_data,
)
from .model import Worksheet
from .session_protocol import frame, read_frame
from .settings import DEFAULT_DEBOUNCE_MS, validate_debounce_ms
from .plot import PlotRegion
from .plot_calculation import PLOT_TIME_SECONDS


class DocumentProcess(EvaluationProcess):
    reply_limit = MAX_REPLY_BYTES

    def __init__(self, parent=None, *, command=None):
        super().__init__(parent, command=command or [
            worker_python(), '-I', '-B', '-m', 'equaxis.worksheet._calculation_worker', '--session',
        ])
        self.tag = None
        self.operation = 'calculate'
        self.session_id = None
        self.statistics = {}
        self._chunks = []
        self._reply_bytes = 0
        self._draining = False
        self._cached_records = ()
        self._reply_basis = None

    @property
    def ready(self):
        return self.session_id is not None and not self.idle and self._display is None

    def start_document(self, snapshot, *, full=True):
        assert self.idle or self.ready
        payload = _snapshot_data(snapshot)
        payload['full'] = full
        self.tag = snapshot.tag
        self.operation = 'calculate'
        self._revision = snapshot.tag.revision
        self._display = DisplaySettings()
        self._limits = snapshot.limits
        self._request_id = snapshot.tag.request_id
        self._requires_id = True
        self._payload = payload
        self._chunks = []
        self._reply_bytes = 0
        plot_time = PLOT_TIME_SECONDS if any(isinstance(r, PlotRegion) for r in snapshot.document.regions) else 0
        self._timeout.start(round((snapshot.pass_limits.timeout_seconds + plot_time) * 1000))
        if self.idle:
            self.session_id = None
            self._buffer = b''
            self._cached_records = ()
            self._reply_basis = None
            self._process.start(self._command[0], self._command[1:])
        else:
            self._send_pending()

    def _started(self):
        # Ready arrives after Python and its mathematical libraries have loaded.
        pass

    def _send_pending(self):
        payload, self._payload = self._payload, None
        if payload is not None:
            encoded = frame(self.session_id, 'request', payload)
            if len(encoded) > MAX_REQUEST_BYTES:
                self._fail('calculation_request_error', 'Превышен размер запроса сессии')
            else:
                self._write(encoded)

    def format_document(self, tag, calculation_request, preferences):
        assert self.can_format
        self.tag = tag
        self.operation = 'format'
        self._revision = tag.revision
        self._request_id = tag.request_id
        self._display = DisplaySettings()
        self._chunks = []
        self._reply_bytes = 0
        self._timeout.start(5000)
        encoded = frame(self.session_id, 'request', _format_data(tag, calculation_request, preferences))
        if len(encoded) > MAX_REQUEST_BYTES:
            self._fail('calculation_request_error', 'Превышен размер запроса сессии')
        else:
            self._write(encoded)

    def reset_cache(self):
        if not self.ready:
            return False
        self._reusable = False
        self._cached_records = ()
        self._reply_basis = None
        self._write(frame(self.session_id, 'reset'))
        return True

    def _decode_reply(self, data):
        result = _read_reply_data(data, limits=self._limits, basis=self._reply_basis)
        if result.tag != self.tag or result.operation != self.operation:
            raise ValueError('Mismatched calculation tag')
        return result

    def _read(self):
        self._buffer += bytes(self._process.readAllStandardOutput())
        if len(self._buffer) + self._reply_bytes > MAX_REPLY_BYTES:
            self._fail('worker_failed', 'Превышен размер ответа вычислителя')
            return
        if not self._draining:
            self._drain()

    def _drain(self):
        self._draining = False
        started = monotonic()
        try:
            while b'\n' in self._buffer:
                line, _, self._buffer = self._buffer.partition(b'\n')
                envelope = read_frame(line)
                if envelope['kind'] == 'ready':
                    if self.session_id is not None or self._display is None or envelope['payload'] is not None:
                        raise ValueError('Unexpected ready frame')
                    self.session_id = envelope['session_id']
                    self._send_pending()
                elif envelope['session_id'] != self.session_id:
                    raise ValueError('Mismatched session')
                elif envelope['kind'] == 'ack':
                    if envelope['payload'] is not None:
                        raise ValueError('Invalid reset acknowledgement')
                elif envelope['kind'] in ('chunk', 'complete') and self._display is not None:
                    self._reply_bytes += len(line) + 1
                    payload = envelope['payload']
                    if envelope['kind'] == 'complete':
                        count = payload.pop('region_count')
                        prefix = payload.pop('prefix_count')
                        self.statistics = payload.pop('cache_statistics')
                        if (type(count) is not int or type(prefix) is not int or not 0 <= prefix <= len(self._cached_records)
                            or count != prefix + len(self._chunks) or not isinstance(self.statistics, dict)
                            or self.operation == 'format' and prefix):
                            raise ValueError('Invalid reply completion')
                    reply = self._decode_reply(payload)
                    if envelope['kind'] == 'chunk':
                        if not 1 <= len(reply.regions) <= 32:
                            raise ValueError('Invalid chunk length')
                        self._chunks.extend(reply.regions)
                    else:
                        if reply.regions:
                            raise ValueError('Unexpected completion records')
                        if prefix and (not reply.completed or self._reply_basis is None or not self._reply_basis.matches(reply.tag)):
                            raise ValueError('Unexpected reused reply prefix')
                        reply = replace(reply, regions=(*self._cached_records[:prefix], *self._chunks))
                        if reply.completed:
                            if self.operation == 'calculate':
                                self._cached_records = reply.regions
                                self._reply_basis = ReplyBasis.from_results(reply.tag, reply.regions)
                            else:
                                updated = {r.region_id:r for r in reply.regions}
                                self._cached_records = tuple(updated.get(r.region_id,r) for r in self._cached_records)
                                if self._reply_basis is not None:
                                    self._reply_basis = ReplyBasis.from_results(self._reply_basis.tag, self._cached_records)
                        elif self.operation == 'calculate':
                            self._reply_basis = None
                        self._chunks = []
                        revision, display = self._revision, self._display
                        self._display = None
                        self._timeout.stop()
                        self._reusable = reply.completed
                        self._reply_bytes = 0
                        self.replied.emit(revision, display, reply)
                        self.available.emit()
                else:
                    raise ValueError('Unexpected session message')
                if monotonic() - started >= 0.006 and b'\n' in self._buffer:
                    self._draining = True
                    QTimer.singleShot(0, self, self._drain)
                    break
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            self._fail('worker_failed', 'Некорректный ответ вычислителя')

    def _can_reuse(self, result):
        return result.completed

    def _failure(self, diagnostic):
        return CalculationReply(self.tag, completed=False, diagnostic=diagnostic, operation=self.operation)

    def cancel(self):
        super().cancel()
        self.session_id = None
        self._chunks = []
        self._reply_bytes = 0
        self._cached_records = ()
        self._reply_basis = None


class WorksheetCalculation(QObject):
    changed = Signal()

    def __init__(self, document, parent=None, *, worker=None, debounce_ms=DEFAULT_DEBOUNCE_MS,
                 acceleration_allowed=True):
        super().__init__(parent)
        validate_debounce_ms(debounce_ms)
        self._source_document = document
        self.acceleration_allowed = acceleration_allowed
        self.controller = CalculationController(self._effective_document(document))
        self._worker = worker
        if worker is not None:
            self._connect_worker()
        self._pending = None
        self._closed = False
        self.automatic = False
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(debounce_ms)
        self._debounce.timeout.connect(self._automatic_request)
        self._obsolete = QTimer(self)
        self._obsolete.setSingleShot(True)
        self._obsolete.setInterval(1500)
        self._obsolete.timeout.connect(self._abort_obsolete)

    @property
    def worker(self):
        if self._worker is None:
            self._worker = DocumentProcess(self)
            self._connect_worker()
        return self._worker

    def _connect_worker(self):
        self._worker.replied.connect(self._receive)
        self._worker.available.connect(self._worker_available)

    def _worker_available(self):
        if self._closed:
            return
        if self._worker.idle and self.controller.phase == 'ready' and self._pending is None:
            self.controller.fail(Diagnostic('worker_failed', 'Сессия вычисления завершилась; требуется пересчёт'))
            self.changed.emit()
        self._start_pending()

    @property
    def debounce_ms(self):
        return self._debounce.interval()

    def set_debounce_ms(self, value):
        validate_debounce_ms(value)
        if value != self.debounce_ms:
            pending = self._debounce.isActive()
            self._debounce.setInterval(value)
            if pending:
                self._debounce.start()

    def set_automatic(self, enabled):
        self.automatic = bool(enabled)
        self._debounce.stop()
        if not enabled and self._pending is not None and not self._pending[1]:
            self._pending = None
            self.controller.discard_request()
            self.controller.phase = 'stale'
        if enabled and self.controller.phase in ('not_calculated', 'stale', 'waiting', 'cancelled', 'failed') and self.controller.document.calculation_regions:
            self._schedule()
        elif not enabled and self.controller.phase == 'waiting':
            self.controller.phase = 'stale'
        self.changed.emit()

    def _schedule(self):
        self.controller.phase = 'waiting'
        self._debounce.start()

    def _effective_document(self, document):
        if self.acceleration_allowed or document.calculation.mode is ComputationMode.EXACT:
            return document
        return replace(document, calculation=replace(document.calculation, mode=ComputationMode.EXACT))

    def prepare_print_document(self, document, *, annotate_issues=False):
        from .printing import PrintDocument

        return PrintDocument(self._effective_document(document), self.controller, annotate_issues=annotate_issues)

    def set_acceleration_allowed(self, allowed):
        if self._closed or self.acceleration_allowed == allowed:
            return
        self.acceleration_allowed = allowed
        if self.synchronize(self._source_document):
            return
        if not allowed and self.controller.document.calculation_regions:
            self._request(full=True)
        else:
            self.changed.emit()

    def synchronize(self, document):
        if self._closed:
            return False
        self._source_document = document
        effective = self._effective_document(document)
        before, after = self.controller.document.calculation, effective.calculation
        policy_changed = before.mode != after.mode or before.budget_multipliers != after.budget_multipliers
        if self.controller.synchronize(effective):
            self._pending = None
            if policy_changed:
                self._debounce.stop()
                self._obsolete.stop()
                if self._worker is not None:
                    self._worker.cancel()
                self.changed.emit()
                self._request(full=True)
                return True
            if self._worker is not None and self._worker._display is not None and not self._obsolete.isActive():
                self._obsolete.start()
            if self.automatic:
                self._schedule()
            self.changed.emit()
        else:
            if self.controller.visibility_changed:
                self.changed.emit()
            if self.controller.formatting_changed:
                self._format_if_ready()
        return False

    def _automatic_request(self):
        if self.automatic and not self._closed:
            self.calculate(self._source_document, full=False)

    def calculate(self, document, *, full=True, **options):
        if self._closed:
            return
        if self.synchronize(document):
            return
        self._request(full=full, **options)

    def _request(self, *, full, **options):
        self._debounce.stop()
        self._pending = self.controller.start(full=full, **options), full
        if self._worker is not None and self._worker._display is not None and not self._obsolete.isActive():
            self._obsolete.start()
        self.changed.emit()
        self._start_pending()

    def _abort_obsolete(self):
        if self._worker is not None and self._worker._display is not None:
            self._worker.cancel()

    def _start_pending(self):
        if self._closed or self._pending is None or not (self.worker.idle or self.worker.ready):
            return
        snapshot, full = self._pending
        self._pending = None
        self._obsolete.stop()
        try:
            self.worker.start_document(snapshot, full=full)
        except (ValueError, TypeError) as error:
            self.controller.fail(Diagnostic('calculation_request_error', str(error)))
            self.changed.emit()

    def _receive(self, revision, display, reply):
        if self._closed:
            return
        self._obsolete.stop()
        try:
            accepted = self.controller.accept(reply)
        except ValueError as error:
            self.worker.cancel()
            self.controller.fail(Diagnostic('worker_failed', str(error)))
            accepted = True
        if accepted:
            self.changed.emit()
            self._format_if_ready()
        self._start_pending()

    def _format_if_ready(self):
        preferences = self.controller.pending_formats()
        if not preferences:
            return
        if not self.worker.can_format:
            if self.worker.idle:
                self.controller.fail(Diagnostic('cached_value_unavailable', 'Вычисленные значения недоступны; выполните F9'))
                self.changed.emit()
            return
        request = self.controller.start_format(preferences)
        if request is not None:
            self.worker.format_document(*request)
            self.changed.emit()

    def cancel(self):
        self._pending = None
        self._debounce.stop()
        self._obsolete.stop()
        if self._worker is not None:
            self._worker.cancel()
        self.controller.cancel()
        self.changed.emit()

    def replace_document(self, document) -> None:
        """Invalidate requests and start the replacement with an empty worker session."""
        self._pending = None
        self._debounce.stop()
        self._obsolete.stop()
        worker, self._worker = self._worker, None
        self._source_document = document
        self.controller = CalculationController(self._effective_document(document))
        if worker is not None:
            worker.replied.disconnect(self._receive)
            worker.available.disconnect(self._worker_available)
            worker.close()
            worker.deleteLater()
        self.set_automatic(self.automatic)

    def close(self):
        self._closed = True
        self._pending = None
        self.controller.discard_request()
        self._debounce.stop()
        self._obsolete.stop()
        if self._worker is not None:
            self._worker.close()
        self._source_document = Worksheet()
        self.controller = CalculationController(self._source_document)

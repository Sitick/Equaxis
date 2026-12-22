"""Persistent document worker, bounded frames and latest-revision scheduling."""

from dataclasses import dataclass, replace
from itertools import islice
from time import monotonic
from PySide6.QtCore import QObject, QTimer, Signal

from equaxis.engine import ComputationMode, Diagnostic, DisplaySettings
from equaxis.engine.isolated import worker_python
from equaxis.engine.limits import EvaluationLimits
from equaxis.math_editor.evaluation_process import WorkerTransport
from .calculation_controller import CalculationController
from .calculation_protocol import (
    MAX_REPLY_BYTES, MAX_REQUEST_BYTES, CalculationReply, ReplyBasis, RequestTag, _read_reply_data, _format_data, _snapshot_data,
)
from .model import Worksheet
from .session_protocol import CHUNK_REGIONS, frame, read_frame
from .settings import DEFAULT_DEBOUNCE_MS, validate_debounce_ms
from .plot import PLOT_TIME_SECONDS, PlotRegion


@dataclass(frozen=True)
class _DocumentRequest:
    tag: RequestTag
    operation: str
    limits: EvaluationLimits


class DocumentProcess(WorkerTransport):
    reply_limit = MAX_REPLY_BYTES

    def __init__(self, parent=None, *, command=None):
        super().__init__(parent, command=command or [
            worker_python(), '-I', '-B', '-m', 'equaxis.worksheet._calculation_worker', '--session',
        ])
        self.statistics = {}
        self._reset_session()

    def _reset_session(self):
        self.session_id = None
        self._request = None
        self._calculation_limits = None
        self._pending_payload = None
        self._exit_requested = False
        self._reusable = False
        self._chunks = []
        self._reply_bytes = 0
        self._reply_basis = None

    @property
    def busy(self):
        return self._request is not None

    @property
    def accepts_output(self):
        return self.busy or self.session_id is not None

    @property
    def consumed_reply_bytes(self):
        return self._reply_bytes

    @property
    def ready(self):
        return self.session_id is not None and self.running and not (self.busy or self._exit_requested)

    @property
    def can_format(self):
        return self._reusable and self.ready

    def request_idle_exit(self) -> bool:
        """Let the session finish its current frame and exit on EOF."""
        if self.idle:
            return True
        if self.ready:
            self._exit_requested = True
            self._process.closeWriteChannel()
        return False

    def start_document(self, snapshot, *, full=True):
        assert self.idle or self.ready
        payload = _snapshot_data(snapshot)
        payload['full'] = full
        self._calculation_limits = snapshot.limits
        self._request = _DocumentRequest(snapshot.tag, 'calculate', snapshot.limits)
        self._pending_payload = payload
        plot_time = PLOT_TIME_SECONDS if any(isinstance(r, PlotRegion) for r in snapshot.document.regions) else 0
        self._wait_for_reply(round((snapshot.pass_limits.timeout_seconds + plot_time) * 1000))
        if self.idle:
            self._start_process()
        else:
            self._send_pending()

    def _started(self):
        if not self.busy:
            self.cancel()

    def _send_pending(self):
        payload, self._pending_payload = self._pending_payload, None
        if payload is not None:
            encoded = frame(self.session_id, 'request', payload)
            if len(encoded) > MAX_REQUEST_BYTES:
                self._fail('calculation_request_error', 'Превышен размер запроса сессии')
            else:
                self._write(encoded)

    def format_document(self, tag, calculation_request, preferences):
        assert self.can_format
        self._request = _DocumentRequest(tag, 'format', self._calculation_limits)
        self._pending_payload = _format_data(tag, calculation_request, preferences)
        self._wait_for_reply(5000)
        self._send_pending()

    def reset_cache(self):
        if not self.ready:
            return False
        self.statistics = {}
        self._reusable = False
        self._reply_basis = None
        self._write(frame(self.session_id, 'reset'))
        return True

    def _decode_reply(self, data):
        request = self._request
        result = _read_reply_data(data, limits=request.limits, basis=self._reply_basis)
        if result.tag != request.tag or result.operation != request.operation:
            raise ValueError('Mismatched calculation tag')
        return result

    def _drain(self, *, final=False):
        started = monotonic()
        try:
            while (line := self._next_line()) is not None:
                envelope = read_frame(line)
                if envelope['kind'] == 'ready':
                    if self.session_id is not None or not self.busy or envelope['payload'] is not None:
                        raise ValueError('Unexpected ready frame')
                    self.session_id = envelope['session_id']
                    self._send_pending()
                elif envelope['session_id'] != self.session_id:
                    raise ValueError('Mismatched session')
                elif envelope['kind'] == 'ack':
                    if envelope['payload'] is not None:
                        raise ValueError('Invalid reset acknowledgement')
                elif envelope['kind'] in ('chunk', 'complete') and self.busy:
                    request = self._request
                    self._reply_bytes += len(line) + 1
                    payload = envelope['payload']
                    if envelope['kind'] == 'complete':
                        count = payload.pop('region_count')
                        prefix = payload.pop('prefix_count')
                        self.statistics = payload.pop('cache_statistics')
                        cached = self._reply_basis.regions if self._reply_basis is not None else {}
                        if (type(count) is not int or type(prefix) is not int or not 0 <= prefix <= len(cached)
                            or count != prefix + len(self._chunks) or not isinstance(self.statistics, dict)
                            or request.operation == 'format' and prefix):
                            raise ValueError('Invalid reply completion')
                    reply = self._decode_reply(payload)
                    if envelope['kind'] == 'chunk':
                        if not 1 <= len(reply.regions) <= CHUNK_REGIONS:
                            raise ValueError('Invalid chunk length')
                        self._chunks.extend(reply.regions)
                    else:
                        if reply.regions:
                            raise ValueError('Unexpected completion records')
                        if prefix and (not reply.completed or self._reply_basis is None or not self._reply_basis.matches(reply.tag)):
                            raise ValueError('Unexpected reused reply prefix')
                        reply = replace(reply, regions=(*islice(cached.values(), prefix), *self._chunks))
                        if reply.completed:
                            if request.operation == 'calculate':
                                self._reply_basis = ReplyBasis.from_results(reply.tag, reply.regions)
                            else:
                                for record in reply.regions:
                                    if record.region_id in cached:
                                        cached[record.region_id] = record
                        else:
                            self._reply_basis = None
                        self._chunks = []
                        self._request = None
                        self._reply_received()
                        self._reusable = reply.completed
                        self._reply_bytes = 0
                        self.replied.emit(request.tag.revision, DisplaySettings(), reply)
                        self._notify_available()
                else:
                    raise ValueError('Unexpected session message')
                if not final and monotonic() - started >= 0.006 and self._has_line():
                    self._defer_read()
                    break
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            self._fail('worker_failed', 'Некорректный ответ вычислителя')

    def _failure_reply(self, diagnostic):
        request = self._request
        if request is None:
            return None
        reply = CalculationReply(request.tag, completed=False, diagnostic=diagnostic, operation=request.operation)
        return request.tag.revision, DisplaySettings(), reply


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
        self._draining_for_update = False
        self._resume_after_drain = False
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
        if self._draining_for_update:
            if self._resume_after_drain:
                self.resume_after_update_cancelled()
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
            if self._worker is not None and self._worker.busy and not self._obsolete.isActive():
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
        if self.automatic and not (self._closed or self._draining_for_update):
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
        if self._worker is not None and self._worker.busy and not self._obsolete.isActive():
            self._obsolete.start()
        self.changed.emit()
        self._start_pending()

    def _abort_obsolete(self):
        if self._worker is not None and self._worker.busy:
            self._worker.cancel()

    def _start_pending(self):
        if (self._closed or self._draining_for_update or self._pending is None
                or not (self.worker.idle or self.worker.ready)):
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
        if self._draining_for_update:
            return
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
        self._source_document = document
        self.controller = CalculationController(self._effective_document(document))
        if self._worker is not None and not (
            self.automatic and self.controller.document.calculation_regions and self._worker.reset_cache()
        ):
            worker, self._worker = self._worker, None
            worker.replied.disconnect(self._receive)
            worker.available.disconnect(self._worker_available)
            worker.close()
            worker.deleteLater()
        self.set_automatic(self.automatic)

    def drain_for_update(self) -> bool:
        self._resume_after_drain = False
        if not self._draining_for_update:
            self._draining_for_update = True
            self._debounce.stop()
            self._obsolete.stop()
        return self._worker is None or self._worker.request_idle_exit()

    @property
    def draining_for_update(self) -> bool:
        return self._draining_for_update

    def resume_after_update_cancelled(self) -> None:
        if not self._draining_for_update:
            return
        if self._worker is not None and self._worker._exit_requested and not self._worker.idle:
            self._resume_after_drain = True
            return
        self._draining_for_update = False
        self._resume_after_drain = False
        if self._pending is not None:
            self._start_pending()
        elif self.automatic:
            self._schedule()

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

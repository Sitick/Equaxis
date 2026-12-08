"""Private persistent JSON worker: one full pass, then cached formatting only."""

from dataclasses import replace
import sys

from equaxis.engine import Diagnostic, EngineError
from equaxis.engine.isolated import isolated_failure, IsolatedStatus
from .calculation import ResultPhase

from .calculation import evaluate_document, format_region
from .calculation_protocol import (
    MAX_REPLY_BYTES, MAX_REQUEST_BYTES, CalculationReply, ReplyBasis, decode_snapshot, decode_format, encode_reply,
)

PLOT_CHUNK_BYTES = 192 * 1024


def _without_plot_points(reply):
    failure = isolated_failure(Diagnostic("plot_reply_limit", "Превышен объём данных графиков в ответе worker"))
    return replace(reply, regions=tuple(
        replace(record, points=None, plot_data=None, phase=ResultPhase.ERROR, presentation=failure)
        if record.plot_point_count else record for record in reply.regions
    ))


def _chunks(records, limit, basis=None):
    chunk, point_bytes = [], 0
    seen = set()
    for record in records:
        if record.plot_data is not None:
            previous = basis.previous_curves(record.region_id) if basis is not None else {}
            points = {(True, id(curve.points)): curve.points for curve in record.plot_data.curves
                      if curve.points is not None and previous.get(curve.id) is not curve.points}
        elif record.points is not None and (basis is None or not basis.previous_points(record)):
            points = {(False, id(record.points)): record.points}
        else:
            points = {}
        sizes = {key: len(point.data) + len(point.validity or b"") for key, point in points.items()}
        additional = sum(sizes[key] for key in sizes.keys() - seen)
        if chunk and (len(chunk) == limit or point_bytes + additional > PLOT_CHUNK_BYTES):
            yield tuple(chunk)
            chunk, point_bytes = [], 0
            seen.clear()
            additional = sum(sizes.values())
        chunk.append(record)
        point_bytes += additional
        seen.update(points)
    if chunk:
        yield tuple(chunk)


def session_main():
    """A session owns one bounded cache; complete frames delimit atomic revisions."""
    import json
    from uuid import uuid4
    from .calculation_cache import DocumentEvaluation
    from .calculation_protocol import read_message
    from .session_protocol import CHUNK_REGIONS, frame, read_frame, payload_bytes
    session_id = str(uuid4())
    cache = DocumentEvaluation()
    tag = None
    snapshot = None
    calculation_request = None
    published_without_points = False
    published_tag = None

    def send(kind, payload=None):
        sys.stdout.buffer.write(frame(session_id, kind, payload))
        sys.stdout.buffer.flush()

    send('ready')
    for line in iter(lambda: sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1), b''):
        envelope = read_frame(line, MAX_REQUEST_BYTES)
        if envelope['session_id'] != session_id:
            raise ValueError('Unknown calculation session')
        if envelope['kind'] == 'close':
            return
        if envelope['kind'] == 'reset':
            cache.reset()
            tag = calculation_request = snapshot = None
            published_without_points = False
            published_tag = None
            send('ack')
            continue
        if envelope['kind'] != 'request':
            raise ValueError('Expected session request')
        payload = payload_bytes(envelope['payload'])
        data = read_message(payload, MAX_REQUEST_BYTES)
        operation = data['operation']
        reused = 0
        basis = None
        try:
            if operation == 'calculate':
                # Full vs suffix is a session concern; mathematical payload validation stays shared.
                full = data.pop('full', True)
                if type(full) is not bool:
                    raise ValueError('Invalid full-pass flag')
                snapshot = decode_snapshot(payload_bytes(data))
                if tag is not None and tag.document_id != snapshot.tag.document_id:
                    cache.reset()
                tag = snapshot.tag
                previous = cache.results
                result = cache.calculate(snapshot.document, full=full, limits=snapshot.limits, pass_limits=snapshot.pass_limits)
                if not full and result.completed and not published_without_points:
                    if published_tag is not None and published_tag.document_id == tag.document_id:
                        basis = ReplyBasis.from_results(published_tag, previous)
                        if not basis.matches(tag):
                            basis = None
                    for old, current in zip(previous[:cache.statistics.get('prefix', 0)], result.regions):
                        if old != current:
                            break
                        reused += 1
                calculation_request = tag.request_id if result.completed and cache.document is not None else None
                reply = CalculationReply(tag, result.regions, result.completed, result.diagnostic,
                    operations=result.operations, elapsed_seconds=result.elapsed_seconds,
                    executed_operations=result.executed_operations)
            elif operation == 'format':
                request, original, preferences = decode_format(payload)
                if tag is None or (request.document_id, request.revision, original) != (tag.document_id, tag.revision, calculation_request):
                    raise ValueError('Unknown cached calculation')
                reply = CalculationReply(request, cache.reformat(preferences), operation='format')
                if cache.document is None:
                    calculation_request = None
            else:
                raise ValueError('Unknown calculation operation')
        except (ValueError, ArithmeticError, RecursionError, EngineError) as error:
            from .calculation_protocol import _tag
            cache.clear()
            calculation_request = None
            reply = CalculationReply(_tag(data), completed=False,
                diagnostic=Diagnostic('worker_failed', str(error)), operation=operation)
        def encode_frames(reply, reused, basis=None):
            total, frames = 0, []
            for records in _chunks(reply.regions[reused:], CHUNK_REGIONS, basis):
                chunk = replace(reply, regions=records)
                encoded = frame(session_id, 'chunk', json.loads(encode_reply(chunk, basis=basis)))
                total += len(encoded)
                if total > MAX_REPLY_BYTES:
                    raise ValueError("Session reply exceeds limit")
                frames.append(encoded)
            complete = json.loads(encode_reply(replace(reply, regions=())))
            complete.update(region_count=len(reply.regions), prefix_count=reused, cache_statistics=cache.statistics)
            frames.append(frame(session_id, 'complete', complete))
            if total + len(frames[-1]) > MAX_REPLY_BYTES:
                raise ValueError("Session reply exceeds limit")
            return frames

        try:
            frames = encode_frames(reply, reused, basis)
        except ValueError:
            if not any(record.plot_point_count for record in reply.regions):
                raise
            frames = encode_frames(_without_plot_points(reply), 0)
            published_without_points = True
            published_tag = None
        else:
            if operation == 'calculate':
                published_without_points = False
                published_tag = reply.tag if reply.completed else None
        for encoded in frames:
            sys.stdout.buffer.write(encoded)
            sys.stdout.buffer.flush()
        # Only the bounded cache owns a finished pass while the worker waits on stdin.
        del frames, encoded, reply
        previous = result = basis = None


def main():
    line = sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1)
    snapshot = decode_snapshot(line)
    tag = snapshot.tag
    try:
        result = evaluate_document(snapshot.document, limits=snapshot.limits, pass_limits=snapshot.pass_limits)
        reply = CalculationReply(tag, result.regions, result.completed, result.diagnostic,
                                 operations=result.operations, elapsed_seconds=result.elapsed_seconds,
                                 executed_operations=result.executed_operations)
        try:
            payload = encode_reply(reply)
        except ValueError:
            if not any(record.plot_point_count for record in reply.regions):
                raise
            payload = encode_reply(_without_plot_points(reply))
    except (ValueError, ArithmeticError, RecursionError) as error:
        result = None
        payload = encode_reply(CalculationReply(tag, completed=False, diagnostic=Diagnostic("worker_failed", str(error))))
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()
    if result is None or not result.completed:
        return
    formulas = {region.id for region in snapshot.document.math_regions}
    records = {record.region_id: record for record in result.regions if record.region_id in formulas}
    for line in iter(lambda: sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1), b""):
        request, calculation_request, preferences = decode_format(line)
        if (request.document_id, request.revision, calculation_request) != (tag.document_id, tag.revision, tag.request_id):
            raise ValueError("Unknown cached calculation")
        if not set(preferences) <= records.keys():
            raise ValueError("Unknown cached region")
        updated = []
        for key, display in preferences.items():
            try:
                record = format_region(records[key], display, snapshot.limits)
            except EngineError as error:
                record = replace(records[key], phase=ResultPhase.ERROR,
                    presentation=replace(isolated_failure(error.diagnostic), status=IsolatedStatus.FORMAT_ERROR))
            updated.append(record)
        updated = tuple(updated)
        payload = encode_reply(CalculationReply(request, updated, operation="format"))
        records.update((record.region_id, record) for record in updated)
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    if '--session' in sys.argv:
        session_main()
    else:
        main()

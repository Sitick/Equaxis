"""Version 2 envelopes around the bounded, typed version 1 document payloads."""

import json
from .calculation_protocol import MAX_REPLY_BYTES, _unique_fields
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.math_editor.clipboard import _check_json_depth

SESSION_VERSION = 2
CHUNK_REGIONS = 32


def frame(session_id, kind, payload=None):
    return (json.dumps(dict(version=SESSION_VERSION, session_id=session_id, kind=kind, payload=payload),
        ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def read_frame(data, maximum=MAX_REPLY_BYTES):
    if len(data) > maximum:
        raise ValueError('Session frame exceeds limit')
    source = data.decode('utf-8')
    _check_json_depth(source, DEFAULT_LIMITS.max_ast_depth + 40, envelope_depth=1)
    result = json.loads(source, object_pairs_hook=_unique_fields, parse_constant=lambda v: (_ for _ in ()).throw(ValueError(v)))
    if (not isinstance(result, dict) or set(result) != {'version', 'session_id', 'kind', 'payload'}
        or type(result['version']) is not int or result['version'] != SESSION_VERSION
        or not isinstance(result['session_id'], str) or not 1 <= len(result['session_id']) <= 128
        or result['kind'] not in ('ready', 'request', 'chunk', 'complete', 'reset', 'close', 'ack')):
        raise ValueError('Invalid session frame')
    return result


def payload_bytes(payload):
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')

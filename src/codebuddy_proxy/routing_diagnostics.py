"""Small, bounded routing events; never record request bodies or credentials."""
import contextvars
import json
import logging
import os
import re
import uuid


current_trace = contextvars.ContextVar('routing_diagnostics', default=None)


class RouteTrace:
    def __init__(self, logger=None, **fields):
        self.logger = logger
        self.fields = {'routing_request_id': uuid.uuid4().hex, 'pid': os.getpid(), **fields}

    def bind(self, **fields):
        return RouteTrace(self.logger, **{**self.fields, **fields})

    def emit(self, event, **fields):
        if self.logger is not None:
            try:
                self.logger(event, **{**self.fields, **fields})
            except Exception:
                logging.getLogger(__name__).warning('Could not write routing diagnostic')


def trace_fields():
    trace = current_trace.get()
    return trace.fields if trace is not None else {}


def session_hash(body, headers):
    from codebuddy_proxy.session_routing import session_key, SessionRoutingError
    try:
        return session_key(body or {}, headers)
    except SessionRoutingError:
        return None


def safe_text(value, limit=300, secrets=()):
    if type(value) not in (str, int, float):
        return None
    value = str(value)
    for secret in secrets:
        if isinstance(secret, str) and secret:
            value = value.replace(secret, '[redacted]')
    value = re.sub(r'(?i)\bBearer\s+[^\s,;"\'}]+', 'Bearer [redacted]', value)
    value = re.sub(r'(?i)((?:access[_-]?token|refresh[_-]?token|api[_-]?key|authorization|password|session|token)["\']?\s*[:=]\s*["\']?)[^\s,"\'};&]+', r'\1[redacted]', value)
    value = re.sub(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b', '[redacted]', value)
    return ' '.join(value.split())[:limit]


def error_fields(value, secrets=()):
    if not isinstance(value, dict):
        return {}
    fields = {}
    for _ in range(8):
        for dest, keys in [('upstream_code', ('code', 'error_code', 'errorCode')),
                           ('upstream_error_type', ('type', 'error_type')),
                           ('upstream_reason', ('message', 'msg', 'reason', 'detail', 'error')),
                           ('upstream_request_id', ('request_id', 'requestId', 'traceId'))]:
            for key in keys:
                text = safe_text(value.get(key), secrets=secrets)
                if text:
                    fields[dest] = text
                    break
        display = value.get('displayMsg')
        if isinstance(display, dict):
            message = safe_text(display.get('zh') or display.get('en'), secrets=secrets)
            if message:
                fields['upstream_reason'] = message
        nested = next((value[key] for key in ('error','data','detail') if isinstance(value.get(key),dict)),None)
        if nested is None:
            for key in ('message','msg','detail','error'):
                encoded = value.get(key)
                if not isinstance(encoded,str) or len(encoded)>8192 or not encoded.lstrip().startswith('{'):
                    continue
                try:
                    decoded = json.loads(encoded)
                except (ValueError,RecursionError):
                    continue
                if isinstance(decoded,dict):
                    nested = decoded
                    break
        if nested is None:
            break
        value = nested
    return fields

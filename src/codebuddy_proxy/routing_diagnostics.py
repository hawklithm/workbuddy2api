"""Small, bounded routing events; never record request bodies or credentials."""
import contextvars
import json
import logging
import os
import re
import time
import uuid


current_trace = contextvars.ContextVar('routing_diagnostics', default=None)


class FailureLogWindow:
    """Coalesce identical background failures without changing work or retry timing."""

    def __init__(self):
        self.entries = {}

    def report(self, key, signature):
        """Return the skipped count for a new report, or None for a duplicate."""
        if signature is None:
            self.entries.pop(key, None)
            return None
        now = time.monotonic()
        previous, until, count = self.entries.get(key, (None, 0, 0))
        if previous == signature and now < until:
            self.entries[key] = (previous, until, count + 1)
            return None
        if key not in self.entries and len(self.entries) >= 256:
            self.entries.pop(next(iter(self.entries)))
        self.entries[key] = (signature, now + 1800, 0)
        return count if previous == signature else 0


catalog_failures = FailureLogWindow()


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


# Match both JSON field names and HTTP header spellings, including X-IDE-Token.
_SECRET_NAME = (
    r'(?:authorization|(?:access|refresh|id|device|ide|session)?[_-]?token|api[_-]?key|'
    r'password|secret|private[_-]?key|session(?:[_-]?id)?|cookie|machine[_-]?id|'
    r'(?:device|user|enterprise|tenant|conversation)[_-]?id|department[_-]?info|dsh[_-]?compact[_-]?key|prompt[_-]?cache[_-]?key)'
)
_SECRET_FIELD = re.compile(r'(?:^|[-_])' + _SECRET_NAME + r'$', re.I)
_SECRET_PAIR = re.compile(
    r"""(?i)(\b""" + _SECRET_NAME + r"""["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,"'};&]+)"""
)


def safe_text(value, limit=300, secrets=()):
    """Redact credentials before truncation so a cut-off token cannot escape."""
    if type(value) not in (str, int, float):
        return None
    value = str(value)
    # 1. Remove exact secrets first, including unlabelled upstream echoes.
    for secret in secrets:
        if isinstance(secret, str) and secret:
            value = value.replace(secret, '[redacted]')
    # 2. Cover common header, URL, JSON and compact JWT representations.
    value = re.sub(r'(?i)\b(Bearer|Basic)\s+[^\s,;"\'}]+', r'\1 [redacted]', value)
    value = re.sub(r'(?i)\b((?:set-)?cookie\s*:)[^\r\n]*', r'\1 [redacted]', value)
    value = _SECRET_PAIR.sub(r'\1[redacted]', value)
    value = re.sub(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b', '[redacted]', value)
    return ' '.join(value.split())[:limit]


def log_fields(value, depth=0):
    """Build a bounded diagnostic copy without mutating request or response data."""
    # 1. Keep structured fields searchable, but never serialize credential values.
    if depth >= 10:
        return '[truncated]'
    if isinstance(value, dict):
        return {k: '[redacted]' if not isinstance(v, bool) and _SECRET_FIELD.search(str(k)) else log_fields(v, depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [log_fields(item, depth + 1) for item in value[:100]]
    # 2. Free-form upstream messages may contain credentials embedded in text.
    return safe_text(value, 1000) if isinstance(value, str) else value


def safe_headers(headers):
    """Keep useful protocol metadata and withhold unknown or private header values."""
    public = {'accept', 'content-type', 'content-length', 'retry-after', 'date',
              'x-product-code', 'x-product-version', 'x-ide-name', 'x-ide-version', 'x-ide-type'}
    return {key: safe_text(str(value), 160) if key.lower() in public else '<redacted>'
            for key, value in headers.items()}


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

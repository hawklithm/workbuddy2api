"""Explicit transport for the observed TDID registration request."""

from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.request import Request, urlopen

try:
    from .tdid_codec import safe_stringify_subset
except ImportError:
    from tdid_codec import safe_stringify_subset


REGISTRATION_URL = 'https://browsertdidticket.m.qq.com/jprx/1941'


@dataclass(frozen=True)
class RegistrationResponse:
    status: int
    body: bytes


def submit_registration(request: dict, *, timeout: float, opener=urlopen) -> RegistrationResponse:
    """Send a caller-provided request; return raw response for later parsing."""
    if not isinstance(request, dict) or set(request) != {'req'} or not isinstance(request['req'], dict):
        raise ValueError('invalid registration request')
    fields = request['req']
    if set(fields) != {'content', 'channel', 'token', 'version', 'type', 'timestamp'} or not all(
            isinstance(value, str) for value in fields.values()):
        raise ValueError('invalid registration fields')
    if type(timeout) not in (int, float) or not 0 < timeout < float('inf'):
        raise ValueError('timeout must be positive and finite')
    body = safe_stringify_subset(request).encode('utf-8')
    outgoing = Request(REGISTRATION_URL, data=body, method='POST',
                       headers={'Content-Type': 'application/json'})
    try:
        with opener(outgoing, timeout=timeout) as response:
            return RegistrationResponse(response.status, response.read())
    except HTTPError as error:
        try:
            return RegistrationResponse(error.code, error.read())
        finally:
            error.close()

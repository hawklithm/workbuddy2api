"""Observed TDID entrypoint subset for offline differential testing only.

It does not collect device features or parse real successful tickets. Sequence IDs
and the simulated transport are injected until their real behavior is recovered.
"""
import asyncio
from collections.abc import Callable
from dataclasses import dataclass

try:
    from .tdid_codec import observed_v2_callback_subset
except ImportError:
    from tdid_codec import observed_v2_callback_subset


class IncompleteProtocolError(NotImplementedError):
    """Raised when a branch has not yet been reconstructed."""


@dataclass(frozen=True)
class SyntheticV2Internal:
    """Marks an already-decoded synthetic internal result, not a network response."""
    value: dict


@dataclass(frozen=True)
class SyntheticHttpResponse:
    """An injected local response; payload None represents invalid JSON."""
    status: int
    payload: dict | None


def observed_empty_v2_success(response: SyntheticHttpResponse, seq: str) -> dict:
    """Decode the one minimal HTTP 200 success shape verified against the SDK.

    A successful return code here carries no ticket and must not be treated as
    proof of successful device registration.
    """
    payload = response.payload
    if (response.status != 200 or not isinstance(seq, str) or not isinstance(payload, dict)
            or set(payload) != {'data'} or not isinstance(payload['data'], dict)
            or set(payload['data']) != {'resp'} or not isinstance(payload['data']['resp'], dict)
            or set(payload['data']['resp']) != {'ret'}
            or type(payload['data']['resp']['ret']) is not int or payload['data']['resp']['ret'] != 0):
        raise IncompleteProtocolError('successful response shape not yet characterized')
    return {'ret': 0, 'deviceToken': '', 'seq': seq, 'err': ''}


def observed_v2_http_error(response: SyntheticHttpResponse) -> tuple[int, str]:
    """Interpret only HTTP and response errors confirmed by synthetic probes."""
    if response.status in (429, 500):
        return -100000 - response.status, 'network failed'
    if response.status != 200:
        raise IncompleteProtocolError('HTTP status not yet characterized')
    data = response.payload.get('data') if isinstance(response.payload, dict) else None
    body = data.get('resp') if isinstance(data, dict) else None
    if not isinstance(body, dict):
        return -1002, 'network failed'
    if 'ret' not in body:
        raise IncompleteProtocolError('missing server ret produces JS NaN')
    code = body['ret']
    if type(code) is int and code == 0:
        raise IncompleteProtocolError('successful response parsing is not yet characterized')
    if code is None:
        code = 0
    elif type(code) is int:
        pass
    elif isinstance(code, str) and code.isascii() and code.isdecimal():
        code = int(code)
    else:
        raise IncompleteProtocolError('server ret type not yet characterized')
    if abs(code) > (1 << 53) - 1:
        raise IncompleteProtocolError('server ret outside safe integer range')
    return -100000 - abs(code), 'server error'


def observed_v2_repeat_result(first: dict, elapsed_seconds: float, *, force: bool,
                              cooldown_seconds: float | None) -> dict | None:
    """Model the one verified V2 repeat branch after a failed first call.

    The SDK does not send a second registration request in the observed runs.
    Within the cooldown window both force=true and force=false return 100202
    "retry later"; afterwards the cached failure result is returned. The
    cooldown boundary was only bracketed between 1s and 61s, so callers must
    supply it explicitly instead of relying on an invented default.
    """
    if not isinstance(first, dict) or type(first.get('ret')) is not int:
        raise ValueError('invalid first V2 result')
    if type(elapsed_seconds) not in (int, float) or elapsed_seconds < 0:
        raise ValueError('elapsed_seconds must be nonnegative')
    if type(force) is not bool:
        raise ValueError('force must be a bool')
    if cooldown_seconds is not None and (
            type(cooldown_seconds) not in (int, float) or cooldown_seconds < 0):
        raise ValueError('cooldown_seconds must be nonnegative or None')
    if first['ret'] == 0:
        return None  # success caching was not characterized; leave to caller
    if cooldown_seconds is None:
        return dict(first)
    if elapsed_seconds < cooldown_seconds:
        return {**first, 'ret': 100202, 'err': 'retry later'}
    return dict(first)


class ObservedSdk:
    def __init__(self, *, seq_factory: Callable[[], str], transport,
                 clock: Callable[[], float] | None = None,
                 retry_cooldown_seconds: float | None = None):
        self.seq_factory = seq_factory
        self.transport = transport
        self.clock = clock
        self.retry_cooldown_seconds = retry_cooldown_seconds
        self._initializing = False
        self._ready = False
        self._ready_event = asyncio.Event()
        self._tasks = []
        self._request = None
        self.channel = None
        self._v2_result = None
        self._v2_completed_at = None

    @staticmethod
    def get_sdk_ver():
        return {'version': '2.10.0', 'name': 'h5', 'platform': 'h5'}

    def _seq(self):
        value = self.seq_factory()
        if not isinstance(value, str):
            raise ValueError('test sequence must be a string')
        return value

    def init(self, options: dict, callback=None):
        if not isinstance(options, dict):
            raise IncompleteProtocolError('non-object options not yet characterized')
        if self._initializing or self._ready:
            async def repeat():
                if self._initializing:
                    await self._ready_event.wait()
                if callable(callback):
                    callback({'ret': 0, 'err': '', 'seq': self._seq()})
            self._tasks.append(asyncio.create_task(repeat()))
            return None
        channel = options.get('channel')
        valid = (isinstance(channel, str) and channel != '') or type(channel) in (int, float)
        self._initializing = valid
        if valid:
            self.channel = channel
            self._ready_event = asyncio.Event()

        def complete():
            self._ready = valid
            self._initializing = False
            self._ready_event.set()
            if valid:
                self._request = asyncio.create_task(self._request_once())
            if callable(callback):
                callback({'ret': 0 if valid else -1018,
                          'err': '' if valid else 'channel is required and must be a string or number',
                          'seq': self._seq()})

        asyncio.get_running_loop().call_soon(complete)

    async def _request_once(self):
        try:
            return await self.transport()
        except TimeoutError as exc:
            return exc

    @staticmethod
    def _error_result(kind, ret, err, seq):
        result = {'ret': ret, 'err': err, 'seq': seq}
        if kind == 'ticket':
            result.update({'ticketID': '', 'ticketTAID': ''})
        else:
            result['deviceToken'] = ''
            if kind == 'v3':
                result['isDowngrade'] = False
        return result

    def _remember_v2(self, result: dict) -> None:
        if self._v2_result is None:
            self._v2_result = dict(result)
            self._v2_completed_at = self.clock() if self.clock else 0.0

    def _get(self, kind, callback=None, force=False):
        # A repeat call during the observed cooldown is answered from cache for
        # both force=true and force=false; only a fresh forced request is
        # uncharacterized.
        if force is not False and not (kind == 'v2' and self._v2_result is not None):
            raise IncompleteProtocolError('force-refresh behavior not yet characterized')
        if not callable(callback):
            return None

        async def run():
            if self._initializing:
                await self._ready_event.wait()
            if not self._ready:
                callback(self._error_result(kind, -1017, 'SDK not ready', self._seq()))
                return
            if kind == 'v2' and self._v2_result is not None:
                elapsed = self.clock() - self._v2_completed_at if self.clock else 0.0
                repeat = observed_v2_repeat_result(
                    self._v2_result, elapsed, force=force,
                    cooldown_seconds=self.retry_cooldown_seconds)
                if repeat is not None:
                    callback({**repeat, 'seq': self._seq()})
                    return
            response = await self._request
            if isinstance(response, TimeoutError):
                if kind == 'v3':
                    raise IncompleteProtocolError('V3 local downgrade token not yet characterized')
                result = self._error_result(kind, -1012, 'request timeout', self._seq())
                if kind == 'v2':
                    self._remember_v2(result)
                callback(result)
                return
            if kind == 'v2' and isinstance(response, SyntheticV2Internal):
                result = observed_v2_callback_subset(response.value, self._seq())
                self._remember_v2(result)
                callback(result)
                return
            if kind == 'v2' and isinstance(response, SyntheticHttpResponse):
                payload = response.payload
                body = payload.get('data', {}).get('resp') if (isinstance(payload, dict)
                        and isinstance(payload.get('data'), dict)) else None
                if (response.status == 200 and isinstance(body, dict)
                        and type(body.get('ret')) is int and body['ret'] == 0):
                    result = observed_empty_v2_success(response, self._seq())
                    self._remember_v2(result)
                    callback(result)
                    return
                ret, err = observed_v2_http_error(response)
                result = self._error_result(kind, ret, err, self._seq())
                self._remember_v2(result)
                callback(result)
                return
            raise IncompleteProtocolError('successful response parsing is not yet characterized')

        self._tasks.append(asyncio.create_task(run()))
        return None

    def get_ticket(self, callback=None):
        return self._get('ticket', callback)

    def get_device_token(self, callback=None):
        return self._get('v1', callback)

    def get_device_token_v2(self, callback=None, force=False):
        return self._get('v2', callback, force)

    def get_device_token_v3(self, callback=None, force=False):
        return self._get('v3', callback, force)

    async def wait_pending(self):
        while self._tasks:
            tasks, self._tasks = self._tasks, []
            await asyncio.gather(*tasks)

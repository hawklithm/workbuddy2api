"""DuMate account-backed OpenAI gateway with bounded token refresh."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

from codebuddy_proxy import traffic
from codebuddy_proxy.provider_policies import Failure
from codebuddy_proxy.role_compat import adapt_developer_roles
from codebuddy_proxy.routing_diagnostics import current_trace, error_fields, safe_text
from codebuddy_proxy.upstream_timeouts import upstream_timeout


GATEWAY_URL = 'https://dumate-svc.baidu.com/gateway/apis/v1'
CATALOGS = {}


def _headers(token):
    return {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}


def _account_error(exc):
    return HTTPException(getattr(exc, 'status_code', 409), exc.message)


def _retry_after(headers):
    value = headers.get('retry-after', '')
    return {'Retry-After': value} if value and len(value) <= 128 and not any(c in value for c in '\r\n') else {}


async def _error_response(response, token, device=None):
    payload = bytearray()
    async def read():
        async for chunk in response.aiter_bytes():
            payload.extend(chunk[:max(0, 8192-len(payload))])
            if len(payload) >= 8192:
                break
    try:
        await asyncio.wait_for(read(), 2)
    except (httpx.HTTPError, asyncio.TimeoutError):
        pass
    try:
        raw = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        raw = {}
    info = error_fields(raw, secrets=(token, device))
    # DuMate uses error_message alongside error_code in some rejection bodies.
    message = info.get('upstream_reason') or safe_text(raw.get('error_message'), secrets=(token, device)) if isinstance(raw, dict) else None
    message = message or f'DuMate 上游请求失败 (HTTP {response.status_code})'
    request_id = safe_text(response.headers.get('x-request-id') or response.headers.get('request-id'), 128, (token, device))
    error = {'type': info.get('upstream_error_type') or 'upstream_error',
             'code': info.get('upstream_code') or str(response.status_code), 'message': message}
    if request_id:
        error['request_id'] = request_id
    status = response.status_code if 400 <= response.status_code <= 599 else 502
    headers = _retry_after(response.headers)
    result = JSONResponse({'error': error}, status_code=status, headers=headers)
    result.provider_failure = Failure(status, response.status_code, error['code'], error['type'], message,
                                      headers.get('Retry-After'), request_id)
    return result


async def models_for_account(accounts, account_id, refresh=False):
    try:
        account = await accounts.get(account_id)
        account_id = account['id']
        key = (str(accounts.root), account_id)
        cached = CATALOGS.get(key)
        if not refresh and cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        for attempt in range(2):
            token = await accounts.token(account_id, force=bool(attempt))
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                response = await client.get(GATEWAY_URL + '/models', headers=_headers(token))
            if response.status_code == 401 and not attempt:
                continue
            if not 200 <= response.status_code < 300:
                rejected = await _error_response(response, token)
                raise HTTPException(rejected.status_code, json.loads(rejected.body)['error'], headers=_retry_after(response.headers))
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get('data'), list):
                raise ValueError('invalid model catalog')
            result = {'object': 'list', 'source': 'live', 'data': [item for item in data['data']
                      if isinstance(item, dict) and isinstance(item.get('id'), str) and item['id'].strip()]}
            CATALOGS[key] = (time.monotonic(), result)
            while len(CATALOGS) > 128:
                CATALOGS.pop(next(iter(CATALOGS)))
            return result
    except AccountManagerError as exc:
        raise _account_error(exc) from None
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, 'DuMate 模型目录请求失败') from None


async def forward_dumate(body, accounts, account_id):
    if not isinstance(body, dict) or not isinstance(body.get('model'), str) or not body['model'].strip() or not isinstance(body.get('messages'), list) or ('stream' in body and type(body['stream']) is not bool):
        raise HTTPException(400, 'Invalid DuMate chat request')
    try:
        account = await accounts.get(account_id)
    except AccountManagerError as exc:
        raise _account_error(exc) from None

    async def call():
        await traffic.observe_request(body)
        return await _send(body, accounts, account['id'])
    return await traffic.track('dumate', account['id'], body['model'], call)


async def _send(body, accounts, account_id):
    upstream = dict(body)
    # DuMate's Chat Completions gateway does not accept the developer role.
    upstream['messages'], _ = adapt_developer_roles(body['messages'])
    if upstream.get('stream') and 'stream_options' not in upstream:
        upstream['stream_options'] = {'include_usage': True}
    trace = current_trace.get()
    started = time.monotonic()
    try:
        device = await accounts.device_id(account_id)
    except AccountManagerError as exc:
        raise _account_error(exc) from None
    for attempt in range(2):
        try:
            token = await accounts.token(account_id, force=bool(attempt))
        except AccountManagerError as exc:
            raise _account_error(exc) from None
        client = httpx.AsyncClient(timeout=upstream_timeout('dumate'), follow_redirects=False)
        response = None
        try:
            headers = {**_headers(token), 'Content-Type': 'application/json'}
            if device:
                headers['X-Dumate-Device-Id'] = device
            if upstream.get('stream'):
                headers['Accept'] = 'text/event-stream'
            request = client.build_request('POST', GATEWAY_URL + '/chat/completions', headers=headers, json=upstream)
            response = await client.send(request, stream=True)
            if trace:
                trace.emit('dumate_upstream_response', upstream_status=response.status_code,
                           upstream_request_id=safe_text(response.headers.get('x-request-id'), 128, (token, device)),
                           elapsed_ms=round((time.monotonic()-started)*1000), token_refresh=bool(attempt))
            if response.status_code == 401 and not attempt:
                await response.aclose()
                await client.aclose()
                continue
            if not 200 <= response.status_code < 300:
                result = await _error_response(response, token, device)
                if trace:
                    failure = result.provider_failure
                    trace.emit('dumate_upstream_error', stage='http_response',
                               upstream_status=failure.transport_status, upstream_code=failure.code,
                               upstream_error_type=failure.error_type, upstream_reason=failure.message,
                               upstream_request_id=failure.request_id,
                               retry_after=safe_text(failure.retry_after, 128, (token, device)),
                               elapsed_ms=round((time.monotonic()-started)*1000))
                await response.aclose()
                await client.aclose()
                return result
        except httpx.HTTPError as exc:
            if response is not None:
                await response.aclose()
            await client.aclose()
            if trace:
                trace.emit('dumate_upstream_error', stage='request', error_type=type(exc).__name__,
                           elapsed_ms=round((time.monotonic()-started)*1000))
            return JSONResponse({'error': {'type': 'upstream_error', 'code': 'upstream_transport_error',
                                           'message': 'DuMate 上游连接或读取响应超时'}}, status_code=502)
        except BaseException:
            if response is not None:
                await response.aclose()
            await client.aclose()
            raise

        if upstream.get('stream'):
            async def stream(response=response, client=client):
                """Close the exact response and client that own this stream."""
                try:
                    async for chunk in response.aiter_bytes():
                        yield chunk
                except httpx.HTTPError as exc:
                    if trace:
                        trace.emit('dumate_upstream_error', stage='stream', error_type=type(exc).__name__)
                    error = {'error': {'type': 'upstream_error', 'code': 'upstream_stream_error',
                                       'message': 'DuMate 上游流中断'}}
                    yield ('\n\ndata: ' + json.dumps(error, ensure_ascii=False) + '\n\n').encode()
                finally:
                    await response.aclose()
                    await client.aclose()
            return StreamingResponse(stream(), media_type='text/event-stream', headers=_retry_after(response.headers))
        try:
            data = json.loads(await response.aread())
            if not isinstance(data, dict):
                raise ValueError('invalid response')
            return JSONResponse(data)
        except (httpx.HTTPError, ValueError):
            return JSONResponse({'error': {'type': 'upstream_error', 'code': 'upstream_response_error',
                                           'message': 'DuMate 上游响应无效或读取超时'}}, status_code=502)
        finally:
            await response.aclose()
            await client.aclose()

"""OpenAI-compatible Loomy gateway."""
from __future__ import annotations

import httpx
import asyncio
import json
import hashlib
import time
import uuid
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import loomy_protocol as protocol
from codebuddy_proxy.loomy_accounts import LoomyAccounts
from codebuddy_proxy import traffic
from codebuddy_proxy.routing_diagnostics import current_trace, error_fields, safe_text
from codebuddy_proxy.upstream_timeouts import upstream_timeout

router = APIRouter()
ERROR_LOG_TIMEOUT = 2


def _request_shape(body):
    """Return bounded structural diagnostics without message or tool contents."""
    messages = body.get('messages')
    if not isinstance(messages, list):
        return {'messages_valid': False}
    pending, seen = set(), set()
    missing_ids = duplicate_ids = unmatched_results = invalid_arguments = 0
    roles = {'system', 'developer', 'user', 'assistant', 'tool', 'function'}
    recent = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        calls = message.get('tool_calls')
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, dict):
                    missing_ids += 1
                    continue
                ident = call.get('id')
                if not isinstance(ident, str) or not ident:
                    missing_ids += 1
                else:
                    duplicate_ids += int(ident in seen)
                    seen.add(ident)
                    pending.add(ident)
                function = call.get('function')
                arguments = function.get('arguments') if isinstance(function, dict) else None
                if isinstance(arguments, str):
                    try:
                        json.loads(arguments)
                    except (ValueError, RecursionError):
                        invalid_arguments += 1
        if message.get('role') == 'tool':
            ident = message.get('tool_call_id')
            if not isinstance(ident, str) or not ident or ident not in pending:
                unmatched_results += 1
            else:
                pending.remove(ident)
        role = message.get('role')
        content = message.get('content')
        recent.append({'role': role if isinstance(role, str) and role in roles else 'other',
                       'content_type': 'text' if isinstance(content, str) else 'parts' if isinstance(content, list) else 'null' if content is None else 'other',
                       'tool_calls': len(calls) if isinstance(calls, list) else 0,
                       'tool_result_id_present': isinstance(message.get('tool_call_id'), str) and bool(message.get('tool_call_id'))})
        if len(recent) > 8:
            recent.pop(0)
    return {'message_count': len(messages), 'tool_count': len(body.get('tools')) if isinstance(body.get('tools'), list) else None,
            'missing_tool_call_ids': missing_ids, 'duplicate_tool_call_ids': duplicate_ids,
            'unmatched_tool_results': unmatched_results, 'pending_tool_calls': len(pending),
            'invalid_tool_arguments_json': invalid_arguments, 'recent_messages': recent}


async def _error_body(response):
    payload = bytearray()
    async for part in response.aiter_bytes():
        remaining = 8192 - len(payload)
        payload.extend(part[:remaining])
        if len(part) > remaining:
            return payload, True
    return payload, False


def get_accounts(request):
    manager = request.app.state.trae_get_account_manager()
    with manager._lock:
        if getattr(manager, 'loomy_accounts', None) is None:
            manager.loomy_accounts = LoomyAccounts(manager.store.root)
        return manager.loomy_accounts


async def get_account(request):
    try:
        return await get_accounts(request).get(request.headers.get('x-loomy-account-id'))
    except AccountManagerError as exc:
        raise HTTPException(409 if exc.status_code == 404 else exc.status_code, exc.message) from None


@router.get('/loomy/v1/models')
async def models(request: Request):
    payload = await models_for_account(get_accounts(request), request.headers.get('x-loomy-account-id'))
    return JSONResponse(payload)


async def models_for_account(accounts, account_id):
    try:
        account = await accounts.get(account_id)
    except AccountManagerError as exc:
        raise HTTPException(409 if exc.status_code == 404 else exc.status_code, exc.message) from None
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            headers = protocol.model_headers(account['session'])
            if account.get('device_id'):
                headers['X-Loomy-Device-ID'] = account['device_id']
            response = await client.get(protocol.API_URL + '/desktop/models', headers=headers)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
                raise ValueError()
            return payload
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, 'Loomy 模型列表请求失败') from None


async def routing_models_for_account(accounts, account_id, refresh=False):
    """Briefly reuse a successful catalog while keeping it tied to the login session."""
    account = await accounts.get(account_id)
    session_hash = hashlib.sha256(account['session'].encode()).digest()
    cached = accounts.model_cache.get(account_id)
    if not refresh and cached and cached[0] == session_hash and time.monotonic() - cached[1] < 60:
        return cached[2]
    payload = await models_for_account(accounts, account_id)
    accounts.model_cache[account_id] = (session_hash, time.monotonic(), payload)
    return payload


def loom_run_id(body, headers):
    metadata = body.get('metadata') if isinstance(body, dict) else None
    metadata = metadata if isinstance(metadata, dict) else {}
    headers = {str(k).lower(): v for k, v in (headers or {}).items()}
    value = metadata.get('run_id') or metadata.get('runId') or metadata.get('turn_id') or headers.get('x-loomy-turn-id') or headers.get('x-run-id')
    return value if isinstance(value, str) and 0 < len(value) <= 256 and not any(ord(c) < 32 for c in value) else None


@router.post('/loomy/v1/chat/completions')
async def chat(request: Request):
    body = await request.app.state.trae_parse_request_body(request)
    if not isinstance(body, dict):
        raise HTTPException(400, 'Invalid Loomy chat request')
    from codebuddy_proxy.provider_policies import standalone_policy
    from codebuddy_proxy.session_context import SessionContext
    session = SessionContext.from_request(body, request.headers, body).conversation_id
    run_id = loom_run_id(body, request.headers)
    accounts = get_accounts(request)
    return await standalone_policy(request,'loomy',body,accounts,request.headers.get('x-loomy-account-id'),
                                   lambda account:forward_loomy(body,accounts,account,session,run_id))


async def forward_loomy(body, accounts, account_id=None, session_id=None, run_id=None):
    if not isinstance(body, dict) or not isinstance(body.get('model'), str) or not body['model'].strip() or not isinstance(body.get('messages'), list) or ('stream' in body and type(body['stream']) is not bool):
        raise HTTPException(400, 'Invalid Loomy chat request')
    try:
        account = await accounts.get(account_id)
    except AccountManagerError as exc:
        raise HTTPException(409 if exc.status_code == 404 else exc.status_code, exc.message) from None
    try:
        evidence = getattr(accounts, 'device_evidence', None)
        if evidence:
            evidence.note(account)
        account['device_evidence'] = evidence.headers(account) if evidence else {}
        return await traffic.track('loomy', account.get('id') or account_id or account.get('uid'), body['model'],
                                   lambda: _send_loomy(body, account, session_id, run_id) if run_id else _send_loomy(body, account, session_id))
    except HTTPException as exc:
        if exc.status_code == 401 and account.get('website_cookie'):
            await accounts.invalidate_credential(account['id'], account['session'])
        raise


async def _send_loomy(body, account, session_id=None, run_id=None):
    trace = current_trace.get()
    started = time.monotonic()
    if body.get('stream') and 'stream_options' not in body:
        body = {**body, 'stream_options': {'include_usage': True}}
    await traffic.observe_request(body)
    client = httpx.AsyncClient(timeout=upstream_timeout('loomy'), follow_redirects=False)
    try:
        headers = protocol.model_headers(account['session'])
        if account.get('device_id'):
            headers['X-Loomy-Device-ID'] = account['device_id']
        headers.update(account.get('device_evidence') or {})
        if session_id:
            headers['ChatId'] = hashlib.sha256(session_id.encode('utf-8')).hexdigest()[:32]
            headers['TurnId'] = hashlib.sha256(('loomy-run|' + session_id + '|' + run_id).encode('utf-8')).hexdigest()[:32] if run_id else uuid.uuid4().hex
            headers['MsgId'] = uuid.uuid4().hex
        response = await client.send(client.build_request('POST', protocol.API_URL + '/chat/completions',
                                      headers=headers, json=body), stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        if trace is not None:
            trace.emit('loomy_upstream_error', stage='upstream_response_wait' if isinstance(exc, httpx.ReadTimeout) else 'connect', provider='loomy',
                       account_id=account.get('id') or account.get('uid'), upstream_model=body.get('model'),
                       error_type=type(exc).__name__, elapsed_ms=round((time.monotonic()-started)*1000))
        message = 'Loomy 上游响应超时' if isinstance(exc, httpx.ReadTimeout) else 'Loomy 上游连接失败'
        raise HTTPException(504 if isinstance(exc, httpx.ReadTimeout) else 502, message) from None
    retry_after = response.headers.get('retry-after', '')
    retry_headers = {'Retry-After': retry_after} if retry_after and len(retry_after) <= 128 and not any(c in retry_after for c in '\r\n') else None
    if response.status_code >= 400:
        status = response.status_code
        info = {}
        try:
            payload = bytearray()
            truncated, read_error = False, None
            try:
                payload, truncated = await asyncio.wait_for(_error_body(response), ERROR_LOG_TIMEOUT)
            except (httpx.HTTPError, asyncio.TimeoutError) as exc:
                read_error = type(exc).__name__
            try:
                detail = json.loads(payload)
            except (ValueError, UnicodeError, RecursionError):
                detail = None
            secrets = (account.get('session'), (account.get('device_evidence') or {}).get('X-Loomy-Device-Token'))
            info = error_fields(detail, secrets=secrets)
            upstream_id = response.headers.get('x-request-id') or response.headers.get('request-id')
            if upstream_id:
                info['upstream_request_id'] = safe_text(upstream_id, 128, secrets)
            if trace is not None:
                if status == 400:
                    try:
                        trace.emit('loomy_request_shape', provider='loomy', account_id=account.get('id') or account.get('uid'),
                                   upstream_model=body.get('model'), request_shape=_request_shape(body))
                    except Exception:
                        pass
                trace.emit('loomy_upstream_error', stage='http_response', provider='loomy',
                           account_id=account.get('id') or account.get('uid'), upstream_model=body.get('model'),
                           upstream_status=status, gateway_status=status,
                           retry_after=safe_text(response.headers.get('retry-after'), 128, secrets),
                           error_body_truncated=truncated, error_body_parseable=isinstance(detail, dict),
                           body_read_error=read_error, elapsed_ms=round((time.monotonic()-started)*1000), **info)
        finally:
            await response.aclose()
            await client.aclose()
        from codebuddy_proxy.provider_policies import Failure
        failure = Failure(status, status, info.get('upstream_code') or str(status), info.get('upstream_error_type'),
                          info.get('upstream_reason') or 'Loomy 上游请求失败', retry_after or None,
                          info.get('upstream_request_id'))
        rejection = HTTPException(status, failure.error(), headers=retry_headers)
        rejection.provider_failure = failure
        raise rejection
    if trace is not None:
        protected = (account.get('session'), (account.get('device_evidence') or {}).get('X-Loomy-Device-Token'))
        trace.emit('loomy_upstream_response', provider='loomy', account_id=account.get('id') or account.get('uid'),
                   upstream_model=safe_text(body.get('model'), 256), upstream_status=response.status_code,
                   upstream_request_id=safe_text(response.headers.get('x-request-id') or response.headers.get('request-id'), 128, protected),
                   retry_after=safe_text(response.headers.get('retry-after'), 128, protected),
                   elapsed_ms=round((time.monotonic()-started)*1000))
    if body.get('stream', False):
        async def stream():
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()
        return StreamingResponse(stream(), media_type='text/event-stream', headers=retry_headers)
    try:
        payload = await response.aread()
        return JSONResponse(json.loads(payload))
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, 'Loomy 上游响应无效') from None
    finally:
        await response.aclose()
        await client.aclose()

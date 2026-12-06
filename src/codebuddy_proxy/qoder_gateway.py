"""Qoder inference and catalogs, returning Chat wire data to shared routing."""
import asyncio
import json
import time

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from codebuddy_proxy import qoder_protocol as protocol, traffic
from codebuddy_proxy.routing_diagnostics import current_trace, error_fields, safe_text
from codebuddy_proxy.upstream_timeouts import upstream_timeout

CATALOGS = {}


async def error_text(response):
    payload = bytearray()
    async def read():
        async for part in response.aiter_bytes():
            payload.extend(part[:max(0, 8192 - len(payload))])
            if len(payload) >= 8192:
                break
    try:
        await asyncio.wait_for(read(), 2)
    except (httpx.HTTPError, asyncio.TimeoutError):
        if not payload:
            return '上游错误响应体读取失败或超时'
    return payload.decode('utf-8', errors='replace')


def rejection(status, payload, account, headers=None):
    secrets = (account['token'], account.get('refresh_token', ''))
    info = error_fields(payload, secrets=secrets)
    code = info.get('upstream_code')
    message = info.get('upstream_reason') or safe_text(payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False), 600, secrets)
    kind = 'insufficient_quota' if status == 402 else 'rate_limit_error' if status == 429 or str(code) == '10605' else 'authentication_error' if status in (401, 403) else 'upstream_error'
    normalized = 429 if kind == 'rate_limit_error' else status if status >= 400 else 502
    error = {'type': kind, 'code': code if code is not None else status, 'message': message,
             'transport_status': status}
    if headers:
        error['request_id'] = safe_text(headers.get('x-request-id') or headers.get('request-id'), 128, secrets)
    return JSONResponse({'error': error}, status_code=normalized,
                        headers={'Retry-After': headers['retry-after']} if headers and headers.get('retry-after') else None)


async def models_for_account(accounts, account_id=None, refresh=False, _refreshed=False):
    account = await accounts.get(account_id)
    key = (str(accounts.root), account['id'])
    cached = CATALOGS.get(key)
    if cached and not refresh and time.monotonic() - cached[0] < 60:
        return cached[1]
    body = protocol.encode(b'{}')
    last = None
    for host in protocol.HOSTS[accounts.region]:
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                response = await client.request('GET', host + protocol.MODELS_PATH + '?Encode=1', content=body,
                    headers=protocol.session(account, accounts.region).headers(body, protocol.MODELS_PATH))
            if response.status_code == 401 and not _refreshed:
                result = await accounts.operate(account['id'], 'keepalive')
                if result['status'] == 'ok':
                    return await models_for_account(accounts, account['id'], refresh=True, _refreshed=True)
            if response.status_code >= 400:
                last = rejection(response.status_code, response.text[:8192], account, response.headers)
                if response.status_code < 500:
                    break
                continue
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get('chat'), list):
                raise ValueError('Qoder 模型目录没有 chat 列表')
            result = {'object': 'list', 'source': 'live', 'data': [{**m, 'id': m['key'], 'object': 'model',
                       'owned_by': 'qoder-' + accounts.region} for m in data['chat'] if isinstance(m, dict) and m.get('key')]}
            CATALOGS[key] = (time.monotonic(), result)
            while len(CATALOGS) > 128:
                CATALOGS.pop(next(iter(CATALOGS)))
            return result
        except (httpx.HTTPError, ValueError) as exc:
            last = rejection(502, str(exc), account)
    detail = json.loads(last.body)['error'] if last else {'message': 'Qoder 模型目录不可用'}
    raise HTTPException(last.status_code if last else 502, detail=detail)


async def forward_qoder(body, accounts, account_id):
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    try:
        await accounts.get(account_id)
    except AccountManagerError as exc:
        raise HTTPException(409, exc.message) from None
    async def call():
        await traffic.observe_request(body)
        try:
            return await _send(body, accounts, account_id)
        except (httpx.HTTPError, ValueError) as exc:
            return rejection(502, str(exc), await accounts.get(account_id))
    return await traffic.track('qoder-' + accounts.region, account_id, body.get('model', ''), call)


async def _send(body, accounts, account_id, refreshed=False):
    account = await accounts.get(account_id)
    catalog = await models_for_account(accounts, account_id)
    account = await accounts.get(account_id)
    meta = next((m for m in catalog['data'] if m['id'] == body.get('model')), None)
    if meta is None:
        return JSONResponse({'error': {'type': 'invalid_request_error', 'message': '该 Qoder 账号没有提供此模型', 'code': 404}}, status_code=404)
    prepared = protocol.chat_body(body, meta, account, accounts.region)
    encoded = protocol.encode(protocol.compact(prepared).encode())
    auth = protocol.session(account, accounts.region).headers(encoded, protocol.CHAT_PATH, meta['key'])
    trace = current_trace.get()
    client = httpx.AsyncClient(timeout=upstream_timeout('qoder'), follow_redirects=False)
    response = None
    try:
        for host in protocol.HOSTS[accounts.region]:
            try:
                response = await client.send(client.build_request('POST', host + protocol.CHAT_PATH + '?Encode=1',
                                             content=encoded, headers=auth), stream=True)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Connection establishment failed before a request could reach this host.
                continue
        if response is None:
            raise httpx.ConnectError('Qoder 推理主机连接失败')
        if trace:
            trace.emit('qoder_upstream_response', upstream_status=response.status_code,
                       upstream_request_id=safe_text(response.headers.get('x-request-id'), 128))
        if response.status_code >= 400:
            rejected = rejection(response.status_code, await error_text(response), account, response.headers)
            await response.aclose()
            await client.aclose()
            if response.status_code == 401 and not refreshed:
                result = await accounts.operate(account_id, 'keepalive')
                if result['status'] == 'ok':
                    return await _send(body, accounts, account_id, refreshed=True)
            return rejected
    except BaseException:
        if response:
            await response.aclose()
        await client.aclose()
        raise

    async def chunks():
        terminal = False
        finished = False
        try:
            async for line in response.aiter_lines():
                chunk = protocol.unwrap(line)
                if chunk is None:
                    continue
                if chunk == '[DONE]':
                    terminal = True
                    break
                if 'error' in chunk:
                    rejected = rejection(int(chunk['error'].get('transport_status') or 502),
                                         chunk, account)
                    yield {'error': json.loads(rejected.body)['error']}
                    terminal = True
                    return
                if any(c.get('finish_reason') for c in chunk.get('choices', [])):
                    finished = True
                chunk['model'] = body['model']
                yield chunk
            if not terminal and not finished:
                raise ValueError('Qoder 响应流提前结束，未收到完成标记')
        except (httpx.HTTPError, ValueError) as exc:
            result = rejection(502, str(exc), account)
            yield {'error': json.loads(result.body)['error']}
        finally:
            await response.aclose()
            await client.aclose()
    if body.get('stream'):
        async def stream():
            async for chunk in chunks():
                yield 'data: ' + json.dumps(chunk, ensure_ascii=False) + '\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(stream(), media_type='text/event-stream')
    content, reasoning, calls, usage, finish = '', '', {}, {}, 'stop'
    async for chunk in chunks():
        if 'error' in chunk:
            error = chunk['error']
            status = error.get('transport_status', 502)
            if error.get('type') == 'rate_limit_error':
                status = 429
            return JSONResponse(chunk, status_code=status if type(status) is int and 400 <= status <= 599 else 502)
        usage = chunk.get('usage') or usage
        for choice in chunk.get('choices', []):
            delta = choice.get('delta') or {}
            content += delta.get('content') or ''
            reasoning += delta.get('reasoning_content') or ''
            finish = choice.get('finish_reason') or finish
            for call in delta.get('tool_calls') or []:
                slot = calls.setdefault(call.get('index', 0), {'id': '', 'type': 'function', 'function': {'name': '', 'arguments': ''}})
                slot['id'] = call.get('id') or slot['id']
                for key in ('name', 'arguments'):
                    slot['function'][key] += (call.get('function') or {}).get(key) or ''
    message = {'role': 'assistant', 'content': content}
    if reasoning:
        message['reasoning_content'] = reasoning
    if calls:
        message['tool_calls'] = list(calls.values())
    return JSONResponse({'id': prepared['request_id'], 'object': 'chat.completion', 'model': body['model'],
                         'choices': [{'index': 0, 'message': message, 'finish_reason': finish}], 'usage': usage})

"""CodeArts Agent signed inference and account-scoped model catalog.

Signature and request behavior reference CodeArts2API (Apache-2.0);
see LICENSE-CodeArts2API.txt and THIRD_PARTY_NOTICES.txt.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import re
import time
import uuid
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import traffic
from codebuddy_proxy.provider_policies import Failure
from codebuddy_proxy.role_compat import adapt_developer_roles
from codebuddy_proxy.routing_diagnostics import current_trace, error_fields, safe_text
from codebuddy_proxy.upstream_timeouts import upstream_timeout
from codebuddy_proxy.codearts_regions import (
    INTERNATIONAL, MAINLAND, STATIONS, host as station_host, station_of_record,
)

HOST = STATIONS[MAINLAND]['snap']
CATALOGS = {}


def _credential_station(credentials):
    # Preserve legacy mainland callers; account managers validate the saved site
    # and include an explicit station before handing credentials to the gateway.
    return station_of_record(credentials)


def _normalize_stop(body):
    if 'stop' not in body:
        return
    stop = body.get('stop')
    values = stop if isinstance(stop, list) else [stop]
    kept = [item for item in values if isinstance(item, str) and item != '']
    if kept:
        body['stop'] = kept
    else:
        body.pop('stop', None)


def sign_request(credentials, method, url, body=b'', headers=None):
    """Sign the exact body bytes sent to the configured Huawei Cloud origin."""
    parts = urlsplit(url)
    headers = {key.lower(): str(value) for key, value in (headers or {}).items()}
    headers['host'] = parts.netloc
    headers.setdefault('x-sdk-date', datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    if credentials.get('securitytoken'):
        headers['x-security-token'] = credentials['securitytoken']
    names = sorted(headers)
    signed = ';'.join(names)
    canonical_headers = ''.join(f'{name}:{headers[name].strip()}\n' for name in names)
    canonical_uri = '/'.join(quote(unquote(part), safe='-_.~') for part in (parts.path or '/').split('/'))
    if not canonical_uri.endswith('/'):
        canonical_uri += '/'
    query = '&'.join(f'{quote(k, safe="-_.~")}={quote(v, safe="-_.~")}'
                     for k, v in sorted(parse_qsl(parts.query, keep_blank_values=True)))
    payload = body if method.upper() in ('POST', 'PUT', 'PATCH') else b''
    digest = lambda value: hashlib.sha256(value).hexdigest()
    request = '\n'.join((method.upper(), canonical_uri, query, canonical_headers, signed, digest(payload)))
    to_sign = '\n'.join(('SDK-HMAC-SHA256', headers['x-sdk-date'], digest(request.encode())))
    signature = hmac.new(credentials['secretKey'].encode(), to_sign.encode(), hashlib.sha256).hexdigest()
    headers['authorization'] = f"SDK-HMAC-SHA256 Access={credentials['accessKey']}, SignedHeaders={signed}, Signature={signature}"
    return headers


def base_headers(credentials, model=None):
    trace = uuid.uuid4().hex
    identity = str(credentials.get('domainId') or '') + '|' + credentials['accessKey']
    session = 'ses_' + hashlib.sha256(identity.encode()).hexdigest()[:16]
    headers = {'content-type': 'application/json', 'app-id': 'CodeAgent3.0',
               'x-ot-function': 'agent-general', 'x-ot-trace-id': trace,
               'x-ot-span-id': uuid.uuid4().hex[:16], 'x-snap-traceid': trace + '_' + uuid.uuid4().hex[:16],
               'x-ot-client-type': 'IDE', 'x-ot-client-version': '26.11.302',
               'plugin-name': 'codemate_vscode', 'plugin-version': '26.11.300',
               'ide-name': 'VSCode', 'ide-version': '26.11.302', 'x-language': 'zh-cn',
               'created-time': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
               'user-msg-id': 'msg_' + uuid.uuid4().hex[:24], 'x-ot-session-id': session,
               'x-ot-parent-session-id': '', 'user-session-id': session, 'is_confidential': 'false'}
    if model is not None:
        headers.update({'model-id': model, 'model-name': model})
    return headers


async def _open(credentials, method, path, body=None, model=None, extra=None):
    payload = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode() if body is not None else b''
    headers = {**base_headers(credentials, model), **(extra or {})}
    url = station_host(_credential_station(credentials)) + path
    headers = sign_request(credentials, method, url, payload, headers)
    client = httpx.AsyncClient(timeout=upstream_timeout('codearts'), follow_redirects=False)
    try:
        request = client.build_request(method, url, content=payload if method != 'GET' else None, headers=headers)
        response = await client.send(request, stream=True)
        return client, response
    except BaseException:
        await client.aclose()
        raise


def _account_error(exc):
    return HTTPException(getattr(exc, 'status_code', 409), exc.message)


def _failure_status(code, fallback):
    code = str(code or '')
    if code.startswith(('APIG.0301', 'APIG.0303', 'STS5.')) or code == 'invalid_grant':
        return 401
    if code == 'TM.00001041':
        return 429
    match = re.search(r'(?:^|\.)([45]\d\d)$', code)
    return int(match.group(1)) if match else fallback


async def _read_error(response, credentials):
    data = bytearray()
    async def read():
        async for chunk in response.aiter_bytes():
            data.extend(chunk[:max(0, 8192 - len(data))])
            if len(data) >= 8192:
                break
    try:
        await asyncio.wait_for(read(), 2)
    except (httpx.HTTPError, asyncio.TimeoutError):
        pass
    try:
        raw = json.loads(data)
    except (ValueError, UnicodeError):
        raw = {}
    secrets = tuple(credentials.get(k) for k in ('accessKey', 'secretKey', 'securitytoken'))
    info = error_fields(raw, secrets=secrets)
    if isinstance(raw, dict):
        info.setdefault('upstream_reason', safe_text(raw.get('error_msg') or raw.get('error_message'), secrets=secrets))
    message = info.get('upstream_reason') or f'CodeArts 上游请求失败 (HTTP {response.status_code})'
    code = info.get('upstream_code') or str(response.status_code)
    request_id = safe_text(response.headers.get('x-request-id'), 128, secrets)
    error = {'type': info.get('upstream_error_type') or 'upstream_error', 'code': code, 'message': message}
    if request_id:
        error['request_id'] = request_id
    retry = response.headers.get('retry-after', '')
    headers = {'Retry-After': retry} if retry and len(retry) <= 128 and not any(c in retry for c in '\r\n') else {}
    status = _failure_status(code, response.status_code if 400 <= response.status_code <= 599 else 502)
    result = JSONResponse({'error': error}, status_code=status, headers=headers)
    result.provider_failure = Failure(status, response.status_code, code, error['type'], message,
                                      headers.get('Retry-After'), request_id)
    return result, not data


def _business_error(raw, credentials):
    if not isinstance(raw, dict):
        return None
    code = raw.get('error_code')
    if code is None or str(code) in ('', '0'):
        return None
    code = str(code)
    status = _failure_status(code, 400)
    secrets = tuple(credentials.get(k) for k in ('accessKey', 'secretKey', 'securitytoken'))
    message = safe_text(raw.get('error_msg') or raw.get('message'), secrets=secrets) or 'CodeArts 上游返回业务错误'
    error = {'type': 'upstream_error', 'code': code, 'message': message}
    result = JSONResponse({'error':error}, status_code=status)
    result.provider_failure = Failure(status, 200, code, error['type'], message, None, None)
    return result


async def _json_get(accounts, account_id, path):
    try:
        credentials = await accounts.credentials(account_id)
        client, response = await _open(credentials, 'GET', path, extra={'agent-type': 'PromptCenter'})
        try:
            if response.status_code != 200:
                rejected, _ = await _read_error(response, credentials)
                raise HTTPException(rejected.status_code, detail=json.loads(rejected.body)['error'])
            data = json.loads(await response.aread())
            if not isinstance(data, dict):
                raise ValueError()
            return data
        finally:
            await response.aclose()
            await client.aclose()
    except AccountManagerError as exc:
        raise _account_error(exc) from None
    except (httpx.HTTPError, ValueError, KeyError):
        raise HTTPException(502, 'CodeArts 上游接口不可用') from None


async def models_for_account(accounts, account_id, refresh=False):
    try:
        account = await accounts.get(account_id)
        account_id = account['id']
        key = (str(accounts.root), account_id)
        cached = CATALOGS.get(key)
        if not refresh and cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        raw = await _json_get(accounts, account_id, '/v1/model/builtin')
        models = raw.get('builtinModels')
        if not isinstance(models, list):
            raise ValueError('invalid CodeArts model catalog')
        result = {'object': 'list', 'source': 'live', 'data': [
            {'id': m['model_id'], 'display_name': m.get('model_name') or m['model_id'],
             'supports_images': m.get('supports_images'), 'credit': m.get('credit')}
            for m in models if isinstance(m, dict) and m.get('enable') is True
            and isinstance(m.get('model_id'), str) and m['model_id'].strip()]}
        CATALOGS[key] = (time.monotonic(), result)
        while len(CATALOGS) > 128:
            CATALOGS.pop(next(iter(CATALOGS)))
        return result
    except AccountManagerError as exc:
        raise _account_error(exc) from None
    except ValueError:
        raise HTTPException(502, 'CodeArts 模型目录格式无效') from None


def _token_amount(value):
    if value is None or isinstance(value, bool):
        raise ValueError()
    if isinstance(value, str) and not value.strip():
        raise ValueError()
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError()
    return number


def _safe_plan(value):
    if isinstance(value, str) and value.strip():
        return value.strip()[:100]
    return None


def _safe_date(value):
    if isinstance(value, str) and value.strip():
        return value.strip()[:64]
    return None


async def credits_for_account(accounts, account_id):
    data = await _json_get(accounts, account_id, '/snap-manager/v1/statistics/plugin')
    metrics = data.get('metrics')
    if not isinstance(metrics, list):
        raise HTTPException(502, 'CodeArts 积分信息格式无效')
    package = data.get('package') if isinstance(data.get('package'), dict) else {}
    if package.get('is_token_package') is True:
        plan = (_safe_plan(package.get('package_name_en')) or _safe_plan(package.get('package_name_cn'))
                or _safe_plan(package.get('spec_code')))
        base = {'unit': 'tokens', 'plan': plan,
                'start_date': _safe_date(data.get('start_date')), 'end_date': _safe_date(data.get('end_date'))}
        row = next((item for item in metrics if isinstance(item, dict)
                    and item.get('name') == 'usageTokenChatMessages' and item.get('show') is not False), None)
        try:
            if row is None:
                raise ValueError()
            total = _token_amount(row.get('package_token_amount'))
            used = _token_amount(row.get('usage_token_num'))
            if used > total:
                raise ValueError()
        except (KeyError, ValueError, TypeError, OverflowError):
            return {**base, 'status': 'unknown', 'message': '上游未返回完整 token 数据',
                    'remaining': None, 'total': None, 'used': None, 'partial': True,
                    'packages': [], 'checked_at': time.time()}
        remaining = total - used
        return {**base, 'status': 'ok', 'remaining': remaining, 'total': total, 'used': used,
                'partial': False,
                'packages': [{'name': plan or 'Tokens', 'remaining': remaining, 'total': total, 'used': used, 'unit': 'tokens'}],
                'checked_at': time.time()}
    row = next((item for item in metrics if isinstance(item, dict) and item.get('name') == 'usageTotalPackageCredit'), None)
    if row is None:
        return {'status': 'unknown', 'message': '上游未返回积分套餐', 'remaining': None, 'partial': True, 'packages': []}
    try:
        remaining = float(row['package_credit_remain'])
        total = float(row['package_credit_amount'])
        used = float(row['package_credit_used'])
        if not all(math.isfinite(n) and n >= 0 for n in (remaining, total, used)):
            raise ValueError()
        return {'status': 'ok', 'remaining': remaining, 'total': total, 'used': used, 'partial': False,
                'packages': [{'name': 'CodeArts 积分', 'remaining': remaining, 'total': total}], 'checked_at': time.time()}
    except (KeyError, ValueError, TypeError):
        return {'status': 'unknown', 'message': '上游未返回完整积分数据', 'remaining': None, 'partial': True, 'packages': []}


async def checkin_status_for_account(accounts, account_id):
    account = await accounts.get(account_id)
    if station_of_record(account) == INTERNATIONAL:
        return {'status': 'unsupported', 'checked_at': time.time(), 'campaign_id': None,
                'claimable': False, 'message': '国际站暂不支持每日签到'}
    raw = await _json_get(accounts, account_id, '/v1/ops/delivery?channel=IDE')
    data = raw.get('data')
    rows = data.get('items') if isinstance(data, dict) else None
    if raw.get('code') != 0 or not isinstance(rows, list):
        raise HTTPException(502, 'CodeArts 活动状态不可用')
    matches = [item for item in rows if isinstance(item, dict) and item.get('type') == 'USER_LOGIN']
    if len(matches) != 1:
        return {'status': 'unknown', 'checked_at': time.time(), 'campaign_id': None,
                'claimable': False, 'message': '上游未返回唯一的每日登录活动'}
    row = matches[0]
    campaign = row.get('campaignId')
    valid_id = type(campaign) is int and campaign > 0
    state = row.get('status')
    manual = isinstance(row.get('extra'), dict) and row['extra'].get('triggerMode') == 'MANUAL_CLAIM'
    available = state == 'ELIGIBLE' and row.get('claimable') is True and manual and valid_id
    status = 'unchecked' if available else 'checked' if state in ('CLAIMED', 'CONFIRMED', 'CONSUMED') else 'unknown'
    return {'status': status, 'checked_at': time.time(), 'campaign_id': campaign if valid_id else None,
            'claimable': available, 'message': '' if status != 'unknown' else '上游未确认每日登录活动状态'}


async def forward_codearts(body, accounts, account_id):
    if not isinstance(body, dict) or not isinstance(body.get('model'), str) or not body['model'].strip() or not isinstance(body.get('messages'), list) or ('stream' in body and type(body['stream']) is not bool):
        raise HTTPException(400, 'Invalid CodeArts chat request')
    try:
        account = await accounts.get(account_id)
    except AccountManagerError as exc:
        raise _account_error(exc) from None
    async def call():
        await traffic.observe_request(body)
        return await _send(body, accounts, account['id'])
    return await traffic.track('codearts', account['id'], body['model'], call)


async def _send(body, accounts, account_id):
    messages, _ = adapt_developer_roles(body['messages'])
    body = {**body, 'messages': messages}
    try:
        credentials = await accounts.credentials(account_id)
        if _credential_station(credentials) == INTERNATIONAL:
            _normalize_stop(body)
        client, response = await _open(credentials, 'POST', '/api/v2/chat/completions', body, body['model'])
    except AccountManagerError as exc:
        raise _account_error(exc) from None
    except (httpx.HTTPError, KeyError, ValueError):
        return JSONResponse({'error': {'type':'upstream_error', 'code':'upstream_transport_error', 'message':'CodeArts 上游连接失败或超时'}}, status_code=502)
    if response.status_code != 200:
        try:
            result, empty = await _read_error(response, credentials)
        finally:
            await response.aclose()
            await client.aclose()
        if response.status_code == 400 and empty and not body.get('stream'):
            return await _aggregate_stream(body, credentials)
        return result
    if body.get('stream'):
        if 'text/event-stream' not in response.headers.get('content-type', '').lower():
            try:
                data = json.loads(await response.aread())
                return _business_error(data, credentials) or JSONResponse({'error':{'type':'upstream_error','code':'invalid_stream','message':'CodeArts 上游未返回流式响应'}}, status_code=502)
            except (httpx.HTTPError, ValueError):
                return JSONResponse({'error':{'type':'upstream_error','code':'invalid_stream','message':'CodeArts 上游流响应无效'}}, status_code=502)
            finally:
                await response.aclose()
                await client.aclose()
        trace = current_trace.get()
        async def stream():
            lines = []
            def emit_event(event):
                data = [line[5:].lstrip(' ') for line in event if line.startswith('data:')]
                if data and '\n'.join(data) != '[DONE]':
                    try:
                        value = json.loads('\n'.join(data))
                    except ValueError:
                        value = None
                    error = _business_error(value, credentials)
                    if error is None and isinstance(value, dict) and isinstance(value.get('error'), dict):
                        secrets = tuple(credentials.get(k) for k in ('accessKey', 'secretKey', 'securitytoken'))
                        fields = error_fields(value['error'], secrets=secrets)
                        payload = {'error': {'type': fields.get('upstream_error_type') or 'upstream_error',
                                             'code': fields.get('upstream_code') or 'upstream_error',
                                             'message': fields.get('upstream_reason') or 'CodeArts 上游返回错误'}}
                        return ('data: ' + json.dumps(payload, ensure_ascii=False) + '\n\n').encode(), True
                    if error is not None:
                        return b'data: ' + error.body + b'\n\n', True
                return ('\n'.join(event) + '\n\n').encode(), False
            try:
                async for line in response.aiter_lines():
                    if line:
                        lines.append(line)
                        continue
                    if lines:
                        chunk, failed = emit_event(lines)
                        lines.clear()
                        yield chunk
                        if failed:
                            return
                if lines:
                    chunk, _ = emit_event(lines)
                    yield chunk
            except httpx.HTTPError as exc:
                if trace:
                    trace.emit('codearts_upstream_error', stage='stream', error_type=type(exc).__name__)
                error = {'error': {'type':'upstream_error', 'code':'upstream_stream_error', 'message':'CodeArts 上游流中断'}}
                yield ('\n\ndata: ' + json.dumps(error, ensure_ascii=False) + '\n\n').encode()
            finally:
                await response.aclose()
                await client.aclose()
        return StreamingResponse(stream(), media_type='text/event-stream')
    try:
        data = json.loads(await response.aread())
        if not isinstance(data, dict):
            raise ValueError()
        return _business_error(data, credentials) or JSONResponse(data)
    except (httpx.HTTPError, ValueError):
        return JSONResponse({'error': {'type':'upstream_error', 'code':'upstream_response_error', 'message':'CodeArts 上游响应无效或读取超时'}}, status_code=502)
    finally:
        await response.aclose()
        await client.aclose()


async def _aggregate_stream(body, credentials):
    """Retry only an empty HTTP 400 rejection, before any content was emitted."""
    upstream = {**body, 'stream': True}
    try:
        client, response = await _open(credentials, 'POST', '/api/v2/chat/completions', upstream, body['model'])
    except (httpx.HTTPError, KeyError, ValueError):
        return JSONResponse({'error':{'type':'upstream_error','code':'upstream_transport_error','message':'CodeArts 上游连接失败或超时'}}, status_code=502)
    try:
        if response.status_code != 200:
            return (await _read_error(response, credentials))[0]
        if 'text/event-stream' not in response.headers.get('content-type', '').lower():
            raw = json.loads(await response.aread())
            return _business_error(raw, credentials) or JSONResponse({'error':{'type':'upstream_error','code':'invalid_stream','message':'CodeArts 上游未返回流式响应'}}, status_code=502)
        message = {'role':'assistant', 'content':''}
        tools, finish, usage, metadata, data_lines = {}, None, None, {}, []
        done = False
        async for line in response.aiter_lines():
            if line.startswith('data:'):
                data_lines.append(line[5:].lstrip(' '))
                continue
            if line or not data_lines:
                continue
            value = '\n'.join(data_lines)
            data_lines.clear()
            if value == '[DONE]':
                done = True
                break
            chunk = json.loads(value)
            if not isinstance(chunk, dict):
                raise ValueError()
            error = _business_error(chunk, credentials)
            if error is not None:
                return error
            if isinstance(chunk.get('error'), dict):
                secrets = tuple(credentials.get(k) for k in ('accessKey', 'secretKey', 'securitytoken'))
                fields = error_fields(chunk['error'], secrets=secrets)
                return JSONResponse({'error': {'type': 'upstream_error',
                    'code': fields.get('upstream_code') or 'upstream_error',
                    'message': fields.get('upstream_reason') or 'CodeArts 上游返回错误'}}, status_code=502)
            for key in ('id', 'model', 'created'):
                if chunk.get(key) is not None:
                    metadata[key] = chunk[key]
            if isinstance(chunk.get('usage'), dict):
                usage = chunk['usage']
            for choice in chunk.get('choices', []):
                if choice.get('index', 0) != 0:
                    continue
                delta = choice.get('delta') or {}
                for key in ('content', 'reasoning_content'):
                    if isinstance(delta.get(key), str):
                        message[key] = (message.get(key) or '') + delta[key]
                for tool in delta.get('tool_calls', []):
                    index = tool.get('index', 0)
                    entry = tools.setdefault(index, {'id':'', 'type':'function', 'function':{'name':'', 'arguments':''}})
                    if tool.get('id'): entry['id'] = tool['id']
                    if tool.get('type'): entry['type'] = tool['type']
                    for name in ('name', 'arguments'):
                        if isinstance((tool.get('function') or {}).get(name), str):
                            entry['function'][name] += tool['function'][name]
                if choice.get('finish_reason') is not None:
                    finish = choice['finish_reason']
        if not done and finish is None:
            raise ValueError('incomplete stream')
        if tools:
            message['tool_calls'] = [tools[index] for index in sorted(tools)]
        result = {**metadata, 'object':'chat.completion', 'choices':[{'index':0,'message':message,'finish_reason':finish}]}
        if usage is not None:
            result['usage'] = usage
        return JSONResponse(result)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return JSONResponse({'error':{'type':'upstream_error','code':'invalid_stream','message':'CodeArts 上游流响应无效或提前结束'}}, status_code=502)
    finally:
        await response.aclose()
        await client.aclose()

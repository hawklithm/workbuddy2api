"""OpenAI-compatible Loomy gateway."""
from __future__ import annotations

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import loomy_protocol as protocol
from codebuddy_proxy.loomy_accounts import LoomyAccounts

router = APIRouter()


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
        raise HTTPException(409, exc.message) from None


@router.get('/loomy/v1/models')
async def models(request: Request):
    account = await get_account(request)
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            response = await client.get(protocol.API_URL + '/models', headers={'token': account['session'], 'Accept': 'application/json'})
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError()
            return JSONResponse(payload)
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, 'Loomy 模型列表请求失败') from None


@router.post('/loomy/v1/chat/completions')
async def chat(request: Request):
    body = await request.app.state.trae_parse_request_body(request)
    if not isinstance(body, dict) or not isinstance(body.get('model'), str) or not body['model'].strip() or not isinstance(body.get('messages'), list) or ('stream' in body and type(body['stream']) is not bool):
        raise HTTPException(400, 'Invalid Loomy chat request')
    account = await get_account(request)
    client = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15), follow_redirects=False)
    try:
        response = await client.send(client.build_request('POST', protocol.API_URL + '/chat/completions',
                                      headers=protocol.model_headers(account['session']), json=body), stream=True)
    except httpx.HTTPError:
        await client.aclose()
        raise HTTPException(502, 'Loomy 上游连接失败') from None
    if response.status_code >= 400:
        status = response.status_code
        await response.aclose()
        await client.aclose()
        raise HTTPException(status if status in (401, 403, 429) else 502, 'Loomy 上游请求失败')
    if body.get('stream', False):
        async def stream():
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()
        return StreamingResponse(stream(), media_type='text/event-stream')
    try:
        payload = await response.aread()
        import json
        return JSONResponse(json.loads(payload))
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, 'Loomy 上游响应无效') from None
    finally:
        await response.aclose()
        await client.aclose()

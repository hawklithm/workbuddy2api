import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.responses import StreamingResponse

import codebuddy_proxy.__main__ as proxy
from codebuddy_proxy.model_routing import ModelRouting


@pytest.mark.parametrize('protocol', ['responses', 'anthropic'])
@pytest.mark.parametrize('failure', [False, True])
def test_fragmented_sse_and_utf8_survive_protocol_conversion(tmp_path, monkeypatch, protocol, failure):
    routing = ModelRouting(tmp_path)
    routing.set('m', {'provider': 'dumate', 'account_id': 'd1'})
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path))
    state = SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda *a, **kw: None)
    chunk = {'choices': [{'index': 0, 'delta': {'content': '中文'}, 'finish_reason': None}]}
    terminal = ({'error': {'code': 'upstream_problem', 'message': '额度错误'}} if failure else
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})
    wire = (': keepalive\r\n\r\ndata: {"choices":\r\ndata: ' + json.dumps(chunk['choices'], ensure_ascii=False) + '}\r\n\r\n'
            + 'data: ' + json.dumps(terminal, ensure_ascii=False) + '\r\n\r\n'
            + ('' if failure else 'data: [DONE]\r\n\r\n')).encode('utf-8')
    closed = []
    async def dispatch(*args):
        async def stream():
            try:
                for byte in wire:
                    yield bytes([byte])
            finally:
                closed.append(True)
        return StreamingResponse(stream(), media_type='text/event-stream')
    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    async def run():
        token = proxy._request_state.set(state)
        try:
            body = {'model': 'm', 'messages': [], 'stream': True}
            response = await proxy.route_model_chat(body, protocol, body)
            raw = ''.join([part.decode() if isinstance(part, bytes) else part async for part in response.body_iterator])
        finally:
            proxy._request_state.reset(token)
        events = [json.loads(line[5:]) for line in raw.splitlines() if line.startswith('data:')]
        assert '中文' in raw
        if failure:
            assert '额度错误' in raw and 'upstream_problem' in raw
            assert events[-1]['type'] in ('response.failed', 'error')
        elif protocol == 'responses':
            assert events[-1]['type'] == 'response.completed'
        else:
            assert events[-1]['type'] == 'message_stop'
        assert closed == [True]
    asyncio.run(run())

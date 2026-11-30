"""Qoder Responses requests through the real HTTP routing/conversion path; no network upstream."""
import json
from types import SimpleNamespace

import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

import codebuddy_proxy.__main__ as proxy
from codebuddy_proxy.model_routing import ModelRouting
from codebuddy_proxy.responses_adapter import ResponsesStreamConverter
from codebuddy_proxy.session_routing import SessionRouting, SessionRoutingError, session_key


def test_cache_key_is_explicit_session_fallback_with_existing_precedence():
    expected = session_key({'session_id': 'a'}, {})
    assert session_key({'prompt_cache_key': 'a'}, {}) == expected
    assert session_key({'prompt_cache_key': 'b'}, {'X-Session-Id': 'a'}) == expected
    assert session_key({'prompt_cache_key': 'b', 'metadata': {'sessionId': 'a'}}, {}) == expected
    assert session_key({'prompt_cache_key': 'b'}, {}) != expected
    for value in [None, '', ' ', 123, {}, 'a' * 513]:
        with pytest.raises(SessionRoutingError):
            session_key({'prompt_cache_key': value}, {})


def _events(response):
    assert response.status_code == 200, response.text
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data:')]


def test_qoder_http_multiturn_tools_session_binding_and_cooldown(tmp_path, monkeypatch):
    import codebuddy_proxy.model_routing as routing
    config = ModelRouting(tmp_path)
    config.set_auto_assign('hy4flash-free', True)
    config.set_auto_switch('hy4flash-free', True)
    accounts = [{'provider': 'trae', 'account_id': 'a'}, {'provider': 'trae', 'account_id': 'b'}]
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path))
    logs, calls = [], []
    state = SimpleNamespace(account_runtime=manager, client=None, enable_optimize_context=False,
                            verbose_llm=False, json_logger=None, logger=None,
                            write_log=lambda event, **fields: logs.append({'event': event, **fields}))
    monkeypatch.setattr(proxy, 'proxy_state', state)

    async def candidates(*a, **k):
        return {'hy4flash-free': accounts}, 0

    async def dispatch(body, protocol, original, state, manager, target):
        calls.append((body, protocol, original, target))
        delta = ({'tool_calls': [{'index': 0, 'id': 'call_1', 'type': 'function',
                                 'function': {'name': 'lookup', 'arguments': '{"path":"a.txt"}'}}]}
                 if len(calls) == 1 else {'content': '完成'})
        async def stream():
            for chunk in [
                {'choices': [{'delta': delta}]},
                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls' if len(calls) == 1 else 'stop'}]},
                {'choices': [], 'usage': {'prompt_tokens': 12, 'completion_tokens': 3, 'total_tokens': 15,
                                         'prompt_tokens_details': {'cached_tokens': 5}}},
            ]:
                yield 'data: ' + json.dumps(chunk) + '\n\n'
        return StreamingResponse(stream(), media_type='text/event-stream')

    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    body = {'model': 'hy4flash-free', 'stream': True, 'store': False,
            'include': ['reasoning.encrypted_content'], 'prompt_cache_key': 'qoder-session-a',
            'instructions': 'Be helpful', 'reasoning': {'effort': 'medium', 'summary': 'auto'},
            'max_output_tokens': 8192, 'input': [{'type': 'message', 'role': 'user', 'content': 'Read a.txt'}],
            'tools': [{'type': 'function', 'name': 'lookup',
                       'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}}}]}
    with TestClient(proxy.app) as http:
        events = _events(http.post('/v1/responses', json=body))
        terminal = events[-1]
        assert terminal['type'] == 'response.completed'
        call = terminal['response']['output'][0]
        assert call['type'] == 'function_call' and call['call_id'] == 'call_1'
        assert call['name'] == 'lookup' and json.loads(call['arguments']) == {'path': 'a.txt'}
        assert terminal['response']['usage']['input_tokens_details']['cached_tokens'] == 5
        assert calls[0][0]['reasoning_effort'] == 'medium' and calls[0][0]['max_tokens'] == 8192
        assert calls[0][1] == 'responses'
        body['input'] += [call, {'type': 'function_call_output', 'call_id': 'call_1', 'output': 'contents'}]
        events = _events(http.post('/v1/responses', json=body))
        assert calls[0][3] == calls[1][3] == accounts[0]
        assert calls[1][0]['messages'][-1] == {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'contents'}
        assert events[-1]['response']['output'][0]['content'][0]['type'] == 'output_text'
        assert events[-1]['response']['output'][0]['content'][0]['text'] == '完成'
        _events(http.post('/v1/responses', json={**body, 'prompt_cache_key': 'qoder-session-b'}))
        assert calls[2][3] == accounts[1]
        SessionRouting(tmp_path).record('hy4flash-free', accounts[0], 'quota', True)
        _events(http.post('/v1/responses', json=body))
        assert calls[3][3] == accounts[1]
    assert all('qoder-session-' not in json.dumps(log) for log in logs)
    assert any(log.get('session_hash') == session_key(body, {}) for log in logs)


@pytest.mark.parametrize('finish,reason', [('length', 'max_output_tokens'), ('content_filter', 'content_filter'), ('stop', None)])
def test_responses_terminal_schema_and_usage(finish, reason):
    converter = ResponsesStreamConverter('hy4flash-free')
    events = converter.feed_chunk({'choices': [{'delta': {'reasoning_content': 'think', 'content': 'answer'},
                                               'finish_reason': finish}],
                                  'usage': {'prompt_tokens': 10, 'completion_tokens': 4, 'total_tokens': 14,
                                            'prompt_tokens_details': {'cached_tokens': 6},
                                            'completion_tokens_details': {'reasoning_tokens': 2}}})
    events += converter.finish()
    for _, data in events:
        if 'response' in data:
            assert data['response']['object'] == 'response'
    name, terminal = events[-1]
    assert name == ('response.incomplete' if reason else 'response.completed')
    response = terminal['response']
    assert response['model'] == 'hy4flash-free'
    assert response.get('incomplete_details') == ({'reason': reason} if reason else None)
    assert response['usage']['input_tokens_details']['cached_tokens'] == 6
    assert response['usage']['output_tokens_details']['reasoning_tokens'] == 2
    assert response['output'][0]['type'] == 'reasoning'
    assert response['output'][1]['content'][0]['type'] == 'output_text'
    nonstream = proxy.convert_nonstream({'choices': [{'message': {'content': 'answer'}, 'finish_reason': finish}],
                                        'usage': {'prompt_tokens_details': {'cached_tokens': 6}}}, 'responses', None)
    assert nonstream.get('incomplete_details') == response.get('incomplete_details')
    assert nonstream['usage']['input_tokens_details']['cached_tokens'] == 6

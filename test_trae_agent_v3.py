"""Offline tests for BuddySwitch Issue #347 agent v3 fallback."""
import asyncio
import json
import time

import httpx
import pytest

from codebuddy_proxy import trae_agent_v3 as v3
from codebuddy_proxy import trae_gateway as gateway
from codebuddy_proxy.routing_diagnostics import RouteTrace, current_trace


@pytest.fixture(autouse=True)
def _clean_preferences():
    gateway.clear_agent_v3_preferences()
    yield
    gateway.clear_agent_v3_preferences()


def _unseal_request(request):
    return json.loads(v3.unseal(request.content.decode(), request.headers['x-request-pin'],
                               request.headers['x-requested-at']))


def _sse(events):
    frames = []
    for event, data in events:
        frames.append(f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")
    return ''.join(frames)


V3_OK = _sse([
    ('output', {'response': 'Hello v3'}),
    ('token_usage', {'usage': {'input_tokens': 5, 'output_tokens': 2}}),
    ('turn_completion', {'finish_reason': 'stop'}),
])


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _run_cn(monkeypatch, handler, body):
    monkeypatch.setattr(httpx, 'AsyncClient',
                        lambda **kwargs: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(gateway, 'load_account', lambda *args: ('uid', 'jwt-token', 'device', 'machine'))
    return asyncio.run(gateway.forward_trae(body, object(), 'a'))


def _run_cn_collect(monkeypatch, handler, body):
    """Consume a streaming response on the same event loop that produced it."""
    monkeypatch.setattr(httpx, 'AsyncClient',
                        lambda **kwargs: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(gateway, 'load_account', lambda *args: ('uid', 'jwt-token', 'device', 'machine'))

    async def go():
        result = await gateway.forward_trae(body, object(), 'a')
        if hasattr(result, 'body_iterator'):
            return result, await _collect(result)
        return result, result.body.decode()

    return asyncio.run(go())


def _body(stream=True, **extra):
    return {'model': 'm', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': stream, **extra}


# ---------------------------------------------------------------------------
# Protocol module
# ---------------------------------------------------------------------------

def test_seal_known_vectors_and_tamper_rejection():
    salt = bytes(range(1, 9))
    nonce = bytes([9] * 12)
    sealed = v3.seal_with('{"hello":"v3"}', 1_700_000_000, salt, nonce)
    assert sealed.body == "CQkJCQkJCQkJCQkJfPZ7Mly1heOhm9+PIQ8QAscfQPfWFtsYs3X2S4JZ"
    assert sealed.pin == "0102030405060708"
    assert sealed.at == "1700000000"
    assert v3.unseal(sealed.body, sealed.pin, sealed.at) == '{"hello":"v3"}'
    second = v3.seal_with('{"msg":"你好，世界"}', 1_700_000_000, salt, nonce)
    assert second.body == "CQkJCQkJCQkJCQkJfPZ+JFf70ON/BAlZps90K3fRcs8u2sQvqpvOLzIOIf/65hPGdFE7AMw="
    assert v3.unseal(sealed.body, sealed.pin, '1700000001') is None
    assert v3.unseal(sealed.body, '0000000000000000', sealed.at) is None
    random_a, random_b = v3.seal('payload', 1_700_000_000), v3.seal('payload', 1_700_000_000)
    assert random_a.body != random_b.body
    assert v3.unseal(random_a.body, random_a.pin, random_a.at) == 'payload'


def test_v3_headers_carry_identity_and_pin(monkeypatch):
    sealed = v3.seal('{}', 1_700_000_000)
    headers = v3.v3_headers('jwt-a', 'uid-a', 'dev-1', 'machine-1', sealed, 1_700_000_000_123)
    assert headers['Authorization'] == 'Cloud-IDE-JWT jwt-a'
    assert headers['X-Ide-Token'] == 'jwt-a' and headers['X-Cloudide-Token'] == 'jwt-a'
    assert headers['X-Uid'] == 'uid-a' and headers['X-User-Region'] == 'CN'
    assert headers['X-Plugin-Channel'] == 'stable_cn' and headers['User-Agent'] == 'TraeClient/TTNet'
    assert headers['X-Request-Pin'] == sealed.pin
    assert headers['X-Requested-At'] == '1700000000'
    assert headers['X-Requested-At-Ms'] == '1700000000123'
    assert headers['X-Ide-Version'] == v3.v3_ide_version()
    assert headers['X-Ide-Version-Code'] == v3.v3_ide_version_code()
    trace = headers['X-Custom-Trace-Id']
    assert len(trace) == 32
    assert headers['Traceparent'].startswith(f'00-{trace}-')
    assert headers['X-Flow-Traceparent'].startswith(f'04-{trace}-')
    assert headers['X-Request-Id'].startswith('req_')


def test_flatten_messages_shapes_tool_history_and_rejects_images():
    messages = [
        {'role': 'system', 'content': 'be brief'},
        {'role': 'developer', 'content': [{'type': 'text', 'text': 'extra rule'}]},
        {'role': 'user', 'content': 'weather?'},
        {'role': 'assistant', 'content': None, 'tool_calls': [{
            'id': 'call_1', 'type': 'function',
            'function': {'name': 'get_weather', 'arguments': '{"city":"SZ"}'}}]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'sunny'},
        {'role': 'assistant', 'content': 'It is sunny.'},
    ]
    prompt, system = v3.flatten_messages(messages)
    assert system == 'be brief\n\nextra rule'
    assert prompt == (
        'User: weather?\n\nAssistant:\n'
        '[Assistant called tool get_weather (call_id=call_1) with arguments: {"city":"SZ"}]\n\n'
        'Tool result (call_id=call_1, name=get_weather):\nsunny\n\nAssistant: It is sunny.'
    )
    with pytest.raises(v3.V3Unsupported):
        v3.flatten_messages([{'role': 'user', 'content': [
            {'type': 'text', 'text': 'look'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,xxx'}}]}])
    assert v3.flatten_messages([{'role': 'system', 'content': 'only'}]) is None


def _base_prepared():
    return {'model': 'glm-5.3', 'config_name': 'glm-5.3', 'model_name': 'glm-5.3__dev',
            'function': 'solo_agent', 'stream': True,
            'conversation_id': '11111111-2222-4333-8444-555555555555'}


def test_build_v3_body_shape_tools_and_tool_choice():
    raw = {
        'model': 'glm-5.3',
        'messages': [{'role': 'system', 'content': 'be brief'}, {'role': 'user', 'content': 'hi'}],
        'tools': [
            {'type': 'function', 'function': {'name': 'get_weather', 'description': 'query',
                                              'parameters': {'type': 'object', 'properties': {'city': {'type': 'string'}}}}},
            {'type': 'function', 'function': {'name': 'unused', 'description': '', 'parameters': {'type': 'object'}}},
        ],
        'tool_choice': {'type': 'function', 'function': {'name': 'get_weather'}},
        'stream': True,
    }
    body = v3.build_v3_body(raw, _base_prepared(), 'uid-a', 'jwt-a', 'dev-1', 1_700_000_000_000)
    assert body['agent_version'] == 'v3' and body['function'] == 'solo_agent'
    assert body['agent_type'] == 'solo_agent' and body['mode_type'] == 0
    assert body['config_name'] == 'glm-5.3' and body['model_name'] == 'glm-5.3'
    assert body['conversation_id'] == '11111111-2222-4333-8444-555555555555'
    assert body['user_id'] == 'uid-a' and body['device_id'] == 'dev-1'
    assert body['extra']['auth_token'] == 'jwt-a'
    assert len(body['session_id']) == 24 and len(body['user_input']['id']) == 24
    tools = body['mcp_tool_list'][0]['tools']
    assert [tool['name'] for tool in tools] == ['get_weather']
    assert tools[0]['full_label'] == 'client_get_weather'
    assert '"city"' in tools[0]['input_schema']
    assert body['mcp_tool_name'] == {'client': ['get_weather']}
    available = body['available_tool_list']
    assert len(available) == 16 and available[0] == 'client_get_weather'
    assert available[1] == '__trae_client_tool_slot_1' and available[15] == '__trae_client_tool_slot_15'
    variables = json.loads(body['render_context']['variables'])
    prompt = variables['raw_input']
    assert 'User: hi' in prompt and 'Available tools: get_weather.' in prompt
    assert 'Do NOT call the same tool' not in prompt
    assert json.loads(body['query'])[0]['data']['content'] == prompt
    assert body['user_input']['messages'][0]['text_content'] == prompt
    assert variables['custom_agent_prompt'] == 'be brief'
    assert body['raw_rules'][0]['content'] == 'be brief'
    assert 'max_tokens' not in body


def test_build_v3_body_max_effort_and_ineligible_inputs():
    raw = {'messages': [{'role': 'user', 'content': 'hi'}],
           'tools': [{'type': 'function', 'function': {'name': 'a', 'parameters': {'type': 'object'}}}],
           'tool_choice': 'none'}
    prepared = _base_prepared()
    prepared.update(model_name='glm-5.3__max', is_max_mode=True, max_tokens=32000,
                    model_info={'reasoning_effort_level': 'high'})
    body = v3.build_v3_body(raw, prepared, 'uid-a', 'jwt-a', 'dev-1', 1_700_000_000_000)
    assert body['mode_type'] == 1 and body['reasoning_effort_level'] == 'high'
    assert body['max_tokens'] == 32000 and body['context_window_size'] == 1_000_000
    assert body['prompt_max_tokens'] == 936_000 and body['model_selection_strategy'] == 'max'
    assert body['mcp_tool_list'] == [] and body['mcp_tool_name'] == {}
    assert body['available_tool_list'] == [f'__trae_client_tool_slot_{i}' for i in range(16)]
    assert 'Available tools' not in body['query']

    plain = {'messages': [{'role': 'user', 'content': 'hi'}]}
    off = _base_prepared()
    off['model_info'] = {'reasoning_effort_level': 'off'}
    assert 'reasoning_effort_level' not in v3.build_v3_body(plain, off, 'uid', 'jwt', 'dev', 0)
    gateway_effort = _base_prepared()
    gateway_effort['reasoning_effort'] = 'low'
    assert v3.build_v3_body(plain, gateway_effort, 'uid', 'jwt', 'dev', 0)['reasoning_effort_level'] == 'low'

    with_image = {'messages': [{'role': 'user', 'content': [
        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,xxx'}}]}]}
    assert v3.build_v3_body(with_image, _base_prepared(), 'uid', 'jwt', 'dev', 0) is None
    git_ai = _base_prepared()
    git_ai['function'] = 'git_ai'
    assert v3.build_v3_body(plain, git_ai, 'uid', 'jwt', 'dev', 0) is None


def test_tool_argument_helpers():
    pieces = ['{"city"', ':"Shen', 'zhen"}']
    assert not v3._is_key_by_key_pieces(pieces)
    objects = [{'city': 'She'}, {'city': 'Shenzhen', 'unit': 'c'}, {'unit': 'c', 'days': 3}]
    assert v3._is_key_by_key_pieces(objects)
    assert v3.merge_args(objects) == {'city': 'Shenzhen', 'unit': 'c', 'days': 3}
    declared = {'get_weather'}
    assert v3.unwrap_call('run_mcp', {'tool_name': 'client_get_weather', 'args': '{"city":"SZ"}'},
                          declared) == ('get_weather', {'city': 'SZ'})
    assert v3.unwrap_call('run_mcp', {'name': 'client_get_weather', 'args': {'city': 'SZ'}},
                          declared) == ('get_weather', {'city': 'SZ'})
    assert v3.unwrap_call('mcp__client__get_weather', {'city': 'SZ'}, declared)[0] == 'mcp__client__get_weather'
    assert v3.unwrap_call('client_get_weather', {}, declared)[0] == 'get_weather'
    assert v3._declared_name('Get-Weather', declared) == 'get_weather'


def _parse(raw, declared=(), chunk=7):
    parser = v3.V3Parser(set(declared))
    events = []
    for line in raw.split('\n'):
        events.extend(parser.feed_line(line.rstrip('\r')))
    events.extend(parser.finish())
    return events


def test_parser_translates_text_reasoning_tools_usage_and_done():
    raw = (
        'event: thought\ndata: {"thought":"thinking..."}\n\n'
        'event: output\ndata: {"response":"Hi","reasoning_content":"step"}\n\n'
        'event: tool_call\ndata: {"toolcall_id":"c1","tool_name":"run_mcp","arguments":"{\\"tool_name\\":\\"client_get_weather\\",\\"args\\":"}\n\n'
        'event: tool_call\ndata: {"toolcall_id":"c1","arguments":"{\\"city\\":\\"SZ\\"}}"}\n\n'
        'event: token_usage\ndata: {"usage":{"input_tokens":7,"output_tokens":3,"cache_read_input_tokens":2}}\n\n'
        'event: turn_completion\ndata: {"finish_reason":"end_turn"}\n\n'
    )
    events = _parse(raw, {'get_weather'})
    outputs = [data for kind, data in events if kind == 'output']
    assert {'response': 'thinking...'} in outputs
    assert {'response': 'Hi', 'reasoning_content': 'step'} in outputs
    calls = next(data['tool_calls'] for data in outputs if 'tool_calls' in data)
    assert calls[0]['function']['name'] == 'get_weather'
    assert json.loads(calls[0]['function']['arguments']) == {'city': 'SZ'}
    usage = next(data for kind, data in events if kind == 'token_usage')
    assert usage['prompt_tokens'] == 7 and usage['completion_tokens'] == 3
    assert usage['total_tokens'] == 10 and usage['cache_read_input_tokens'] == 2
    assert events[-1] == ('done', {'finish_reason': 'stop'})
    assert not any(kind == 'error' for kind, _ in events)


def test_parser_errors_stop_late_output_and_missing_completion():
    raw = ('event: error\ndata: {"code":4011,"message":"access_rejected [U002]"}\n\n'
           'event: output\ndata: {"response":"late"}\n\n')
    events = _parse(raw)
    assert events[0][0] == 'error' and events[0][1]['code'] == 4011
    assert not any('late' in json.dumps(data) for _, data in events)

    partial = _parse('event: output\ndata: {"response":"partial"}\n\n')
    assert partial[-1][0] == 'error' and partial[-1][1]['code'] == 502
    assert not any(kind == 'done' for kind, _ in partial)

    free_text = _parse(
        'event: tool_call\ndata: {"id":"x1","name":"get_weather","args":"not-json-at-all"}\n\n'
        'event: turn_completion\ndata: {"stop_reason":"tool_use"}\n\n')
    call = next(data['tool_calls'][0] for kind, data in free_text if kind == 'output')
    assert call['function']['name'] == 'get_weather'
    assert call['function']['arguments'] == '{"arguments":"not-json-at-all"}'
    assert free_text[-1] == ('done', {'finish_reason': 'tool_calls'})

    unnamed = _parse('data: {"code":500,"message":"boom"}\n\n')
    assert unnamed[:1] == [('error', {'code': 500, 'message': 'boom'})]


# ---------------------------------------------------------------------------
# Gateway fallback and preference
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('stream', [True, False])
def test_cn_rejection_falls_back_to_agent_v3(monkeypatch, stream):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith('/llm_utils_chat'):
            return httpx.Response(403, json={'code': 4011, 'message': 'access_rejected [U002]'})
        assert request.headers['x-user-region'] == 'CN'
        assert request.headers['x-request-pin'] and request.headers['x-requested-at']
        payload = _unseal_request(request)
        assert payload['extra']['auth_token'] == 'jwt-token'
        assert payload['user_id'] == 'uid' and payload['agent_version'] == 'v3'
        assert payload['function'] == 'chat_v3'
        assert len(payload['available_tool_list']) == 16
        return httpx.Response(200, text=V3_OK, headers={'content-type': 'text/event-stream'})

    if stream:
        result, chunks = _run_cn_collect(monkeypatch, handler, _body(stream))
        assert result.status_code == 200
        assert 'Hello v3' in chunks and 'data: [DONE]' in chunks
    else:
        result = _run_cn(monkeypatch, handler, _body(stream))
        assert result.status_code == 200
        assert json.loads(result.body)['choices'][0]['message']['content'] == 'Hello v3'
    assert [item.url.path.rsplit('/', 1)[-1] for item in requests] == ['llm_utils_chat', 'create_agent_task']
    assert gateway.agent_v3_preferred('uid')
    with gateway._AGENT_V3_PREFERRED_LOCK:
        ttl = gateway._AGENT_V3_PREFERRED['uid'] - time.time()
    assert 3500 < ttl <= 3600


async def _collect(response):
    return b''.join([part if isinstance(part, bytes) else part.encode()
                     async for part in response.body_iterator]).decode()


def test_preferred_account_uses_v3_first_without_chat_call(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith('/llm_utils_chat'):
            pytest.fail('chat path should not be called inside the preference window')
        return httpx.Response(200, text=V3_OK, headers={'content-type': 'text/event-stream'})

    gateway.remember_agent_v3_preferred('uid')
    result = _run_cn(monkeypatch, handler, _body(stream=False))
    assert result.status_code == 200
    assert [item.url.path.rsplit('/', 1)[-1] for item in requests] == ['create_agent_task']
    assert gateway.agent_v3_preferred('uid')


def test_preferred_v3_failure_revokes_preference_and_falls_back_to_chat(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith('/create_agent_task'):
            return httpx.Response(500, json={'error': 'v3 down'})
        return httpx.Response(200, text='event: output\ndata: {"response":"chat ok"}\n\nevent: done\ndata: {}\n\n',
                              headers={'content-type': 'text/event-stream'})

    gateway.remember_agent_v3_preferred('uid')
    result = _run_cn(monkeypatch, handler, _body(stream=False))
    assert result.status_code == 200
    assert json.loads(result.body)['choices'][0]['message']['content'] == 'chat ok'
    assert [item.url.path.rsplit('/', 1)[-1] for item in requests] == ['create_agent_task', 'llm_utils_chat']
    assert not gateway.agent_v3_preferred('uid')


def test_v3_failure_keeps_original_rejection_and_does_not_remember(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith('/llm_utils_chat'):
            return httpx.Response(403, json={'code': 4011, 'message': 'access_rejected [U002]'},
                                  headers={'Retry-After': '480'})
        return httpx.Response(503, json={'error': 'v3 unavailable'})

    result = _run_cn(monkeypatch, handler, _body(stream=True))
    assert result.status_code == 403
    error = json.loads(result.body)['error']
    assert str(error['code']) == '4011' and 'U002' in error['message']
    assert error['type'] == 'permission_error'
    assert result.headers['retry-after'] == '480'
    assert not gateway.agent_v3_preferred('uid')
    assert [item.url.path.rsplit('/', 1)[-1] for item in requests] == ['llm_utils_chat', 'create_agent_task']


def test_ordinary_403_or_plain_4011_does_not_trigger_v3(monkeypatch):
    for payload in ({'code': 4011, 'message': 'rate limit exceeded'}, {'code': 403, 'message': 'forbidden'}):
        requests = []

        def handler(request, payload=payload):
            requests.append(request)
            if request.url.path.endswith('/create_agent_task'):
                pytest.fail('v3 must not be attempted without explicit U002 rejection')
            return httpx.Response(403, json=payload)

        result = _run_cn(monkeypatch, handler, _body(stream=False))
        assert result.status_code == 403
        assert len(requests) == 1
        assert not gateway.agent_v3_preferred('uid')


def test_images_and_disabled_switch_skip_v3(monkeypatch):
    body = {'model': 'm', 'stream': False, 'messages': [{'role': 'user', 'content': [
        {'type': 'text', 'text': 'look'},
        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,xxx'}}]}]}
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith('/create_agent_task'):
            pytest.fail('image request must stay on the original path')
        return httpx.Response(403, json={'code': 4011, 'message': 'access_rejected [U002]'})

    result = _run_cn(monkeypatch, handler, body)
    assert result.status_code == 403 and len(requests) == 1

    requests.clear()
    monkeypatch.setenv('TRAE_AGENT_V3_FALLBACK', '0')
    result = _run_cn(monkeypatch, handler, _body(stream=False))
    assert result.status_code == 403 and len(requests) == 1


def test_v3_stream_error_stops_late_output(monkeypatch):
    def handler(request):
        if request.url.path.endswith('/llm_utils_chat'):
            return httpx.Response(403, json={'code': 4011, 'message': 'access_rejected [U002]'})
        text = ('event: error\ndata: {"code":4011,"message":"access_rejected [U002]"}\n\n'
                'event: output\ndata: {"response":"late"}\n\n')
        return httpx.Response(200, text=text, headers={'content-type': 'text/event-stream'})

    result, body = _run_cn_collect(monkeypatch, handler, _body(stream=True))
    assert result.status_code == 403
    assert 'late' not in body and '4011' in body


def test_fallback_emits_diagnostic_trace(monkeypatch):
    events = []

    def handler(request):
        if request.url.path.endswith('/llm_utils_chat'):
            return httpx.Response(403, json={'code': 4011, 'message': 'access_rejected [U002]'})
        return httpx.Response(200, text=V3_OK, headers={'content-type': 'text/event-stream'})

    trace = RouteTrace(lambda name, **fields: events.append((name, fields)))
    token = current_trace.set(trace)
    try:
        result = _run_cn(monkeypatch, handler, _body(stream=False))
    finally:
        current_trace.reset(token)
    assert result.status_code == 200
    fallback = [fields for name, fields in events if name == 'trae_path_fallback']
    assert any(item['action'] == 'fallback' and item['outcome'] == 'success' for item in fallback)


def test_v3_connect_failure_retries_once_then_succeeds(monkeypatch):
    attempts = []

    def handler(request):
        if request.url.path.endswith('/llm_utils_chat'):
            attempts.append('chat')
            return httpx.Response(403, json={'code': 4011, 'message': 'access_rejected [U002]'})
        attempts.append('v3')
        if attempts.count('v3') == 1:
            raise httpx.ConnectError('connect failed', request=request)
        return httpx.Response(200, text=V3_OK, headers={'content-type': 'text/event-stream'})

    monkeypatch.setattr(gateway, 'AGENT_V3_RETRY_DELAY', 0)
    result = _run_cn(monkeypatch, handler, _body(stream=False))
    assert result.status_code == 200
    assert attempts == ['chat', 'v3', 'v3']
    assert gateway.agent_v3_preferred('uid')


def test_v3_connect_retry_exhausted_keeps_original_rejection(monkeypatch):
    attempts = []

    def handler(request):
        if request.url.path.endswith('/llm_utils_chat'):
            attempts.append('chat')
            return httpx.Response(403, json={'code': 4011, 'message': 'access_rejected [U002]'})
        attempts.append('v3')
        raise httpx.ConnectError('connect failed', request=request)

    monkeypatch.setattr(gateway, 'AGENT_V3_RETRY_DELAY', 0)
    result = _run_cn(monkeypatch, handler, _body(stream=False))
    assert result.status_code == 403
    assert 'U002' in json.loads(result.body)['error']['message']
    assert attempts == ['chat', 'v3', 'v3']
    assert not gateway.agent_v3_preferred('uid')

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from codebuddy_proxy import traffic
from codebuddy_proxy.local_tokens import count_request, count_text


@pytest.fixture
def meter(monkeypatch):
    value = traffic.TrafficMeter(clock=lambda: 1000.0)
    monkeypatch.setattr(traffic, 'meter', value)
    return value


def test_local_fallback_merges_sse_fragments_when_usage_is_absent(meter):
    activity = meter.start('trae', 'one', 'm')
    activity.request(5, 0)
    for part in ('he', 'llo', ' world'):
        activity.feed({'choices': [{'delta': {'content': part}}]})
    meter.clock = lambda: 1001.0
    activity.feed({'choices': [{'delta': {'content': 'hello'}}]})
    meter.clock = lambda: 1002.0
    data = meter.snapshot()
    assert [p['input_tokens'] for p in data['series']] == [5, 0]
    assert [p['output_tokens'] for p in data['series']] == [2, 1]
    assert data['tokens'] == {'input_tokens': 5, 'output_tokens': 3, 'total_tokens': 8}
    assert data['usage_sources']['estimated'] == 1
    assert data['accounts'][0]['last_output_at'] == 1001
    assert 'hello' not in json.dumps(data)
    assert activity.parts == {}
    activity.finish(); activity.finish()
    assert meter.snapshot()['active_requests'] == 0
    assert meter.snapshot()['completed_requests'] == 1
    meter.clock = lambda: 2000.0
    assert len(meter.snapshot()['series']) == 120
    assert meter.buckets == {}


def test_same_account_concurrency_and_no_usage_dependency(meter):
    a = meter.start('trae', 'one', 'a')
    b = meter.start('trae', 'one', 'b')
    c = meter.start('loomy', 'one', 'b')
    assert meter.snapshot()['active_requests'] == 3
    assert len(meter.snapshot()['accounts']) == 2
    a.finish(); b.finish(); c.finish()
    assert meter.snapshot()['completed_requests'] == 3
    assert 'reported_usage' not in meter.snapshot()
    assert 'requests_without_usage' not in meter.snapshot()


def test_account_retention_is_five_minutes_from_last_token_not_completion_or_poll():
    now=[1000.0];value=traffic.TrafficMeter(clock=lambda:now[0])
    a=value.start('loomy','one','m');a.request(5,0)
    now[0]=1002;a.feed({'choices':[{'delta':{'content':'hello'}}]})
    now[0]=1005;a.finish()
    data=value.snapshot();assert data['active_requests']==data['active_accounts']==0
    assert data['accounts'][0]['requests']==0 and data['accounts'][0]['last_token_at']==1002
    assert data['accounts'][0]['recent_models']==['m'] and data['accounts'][0]['models']=={}
    now[0]=1302;assert len(value.snapshot()['accounts'])==1
    now[0]=1302.1;assert value.snapshot()['accounts']==[]
    assert len(value.snapshot()['series'])==120 and value.recent_accounts=={} and value.account_order=={}


def test_account_continuity_order_provider_identity_and_metadata_only():
    now=[1000.0];value=traffic.TrafficMeter(clock=lambda:now[0])
    a=value.start('trae','same','old');a.request(3,0);a.finish()
    b=value.start('loomy','same','other');b.request(4,0);b.finish()
    now[0]=1100;c=value.start('trae','same','new');c.request(5,0)
    data=value.snapshot()
    assert [(r['provider'],r['account_id']) for r in data['accounts']]==[('trae','same'),('loomy','same')]
    assert data['active_accounts']==1 and data['active_requests']==1
    assert data['accounts'][0]['recent_models']==['new','old']
    assert data['accounts'][0]['models']=={'new':1}
    c.finish();now[0]=1301;data=value.snapshot()
    assert len(data['accounts'])==1 and data['accounts'][0]['recent_models']==['new']
    assert all(set(record)=={'last_token_at','last_output_at'} for record in value.recent_accounts.values())


def test_usage_heartbeats_zero_correction_and_long_wait_do_not_extend_retention():
    now=[1000.0];value=traffic.TrafficMeter(clock=lambda:now[0])
    a=value.start('trae','one','m');a.feed({'usage':{'input_tokens':5,'output_tokens':2}})
    now[0]=1200;a.feed({'usage':{'input_tokens':5,'output_tokens':2}});a.finish()
    assert value.snapshot()['accounts'][0]['last_token_at']==1000
    now[0]=1301;assert value.snapshot()['accounts']==[]
    zero=value.start('trae','zero','m');zero.request(10,0)
    zero.feed({'usage':{'input_tokens':0,'output_tokens':0}});zero.finish()
    assert value.snapshot()['accounts']==[]
    pending=value.start('loomy','pending','m')
    now[0]=2000;assert value.snapshot()['accounts'][0]['requests']==1
    pending.finish();assert value.snapshot()['accounts']==[]
    old=value.start('trae','old','m');old.request(10,0)
    now[0]=2400;assert value.snapshot()['accounts'][0]['requests']==1
    old.finish();assert value.snapshot()['accounts']==[]


def test_positive_usage_growth_renews_account_window():
    now=[1000.0];value=traffic.TrafficMeter(clock=lambda:now[0])
    a=value.start('trae','one','m');a.feed({'usage':{'input_tokens':5,'output_tokens':2}})
    now[0]=1200;a.feed({'usage':{'input_tokens':5,'output_tokens':4}});a.finish()
    now[0]=1400;assert value.snapshot()['accounts'][0]['last_token_at']==1200
    now[0]=1501;assert value.snapshot()['accounts']==[]


@pytest.mark.parametrize('provider', ['trae', 'loomy', 'workbuddy'])
def test_stream_lifecycle_cross_task_and_cancel(meter, provider):
    closed = []
    async def run():
        async def source():
            try:
                chunk = {'choices': [{'delta': {'content': 'hello world'}}]}
                if provider in ('workbuddy', 'trae'): traffic.observe_chunk(chunk)
                raw = ('data: ' + json.dumps(chunk) + '\n\n').encode()
                yield raw[:12]
                yield raw[12:]
                await asyncio.sleep(100)
            finally:
                closed.append(True)
        async def call(): return StreamingResponse(source())
        response = await traffic.track(provider, 'one', 'm', call)
        assert meter.snapshot()['active_requests'] == 1
        await asyncio.create_task(anext(response.body_iterator))
        await asyncio.create_task(anext(response.body_iterator))
        assert traffic.current_activity.get() is None
        meter.clock = lambda: 1001.0
        assert meter.snapshot()['tokens']['output_tokens'] == 2
        assert meter.snapshot()['accounts'][0]['last_output_at'] == 1000
        task = asyncio.create_task(anext(response.body_iterator))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert meter.snapshot()['active_requests'] == 0
        assert closed == [True]
    asyncio.run(run())


def test_pending_http_attempt_and_failure_cleanup(meter):
    async def run():
        async def call():
            assert meter.snapshot()['active_requests'] == 1
            raise HTTPException(429, 'limited')
        with pytest.raises(HTTPException):
            await traffic.track('trae', 'one', 'm', call)
        assert meter.snapshot()['active_requests'] == 0
        assert traffic.current_activity.get() is None
    asyncio.run(run())


@pytest.mark.parametrize('provider', ['trae', 'loomy'])
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('reported', [False, True])
def test_actual_provider_gateway_usage_priority_and_fallback(meter, monkeypatch, provider, stream, reported):
    from codebuddy_proxy import trae_gateway, loomy_gateway
    real_client = httpx.AsyncClient
    usage = {'prompt_tokens':30, 'completion_tokens':7}
    def send(request):
        if provider == 'trae':
            raw = 'event: output\ndata: {"response":"hello world"}\n\n'
            if reported: raw += 'event: token_usage\ndata: ' + json.dumps(usage) + '\n\n'
            raw += 'event: done\ndata: {}\n\n'
            return httpx.Response(200, text=raw)
        if stream:
            assert json.loads(request.content)['stream_options']['include_usage'] is True
            raw = 'data: {"choices":[{"delta":{"content":"hello world"}}]}\n\n'
            if reported: raw += 'data: ' + json.dumps({'choices':[], 'usage':usage}) + '\n\n'
            return httpx.Response(200, text=raw + 'data: [DONE]\n\n')
        return httpx.Response(200, json={'choices':[{'message':{'content':'hello world'}}], **({'usage':usage} if reported else {})})
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: real_client(transport=httpx.MockTransport(send), **kw))
    monkeypatch.setattr(trae_gateway, 'load_account', lambda *args: ('u', 'jwt', 'd', 'm'))
    class Accounts:
        async def get(self, account): return {'id':'one', 'session':'private'}
    async def run():
        body = {'model':'m', 'messages':[{'role':'user','content':'hello'}], 'stream':stream}
        forward = trae_gateway.forward_trae if provider == 'trae' else loomy_gateway.forward_loomy
        response = await forward(body, Accounts(), 'one')
        if stream:
            assert meter.snapshot()['accounts'][0]['account_id'] == 'one'
            _ = [part async for part in response.body_iterator]
        assert meter.snapshot()['active_requests'] == 0
        assert meter.snapshot()['tokens']['input_tokens'] == (30 if reported else count_request(body)[0])
        assert meter.snapshot()['tokens']['output_tokens'] == (7 if reported else 2)
        assert meter.snapshot()['usage_sources']['upstream' if reported else 'estimated'] == 1
        assert 'stream_options' not in body
    asyncio.run(run())


@pytest.mark.parametrize('protocol', ['openai', 'responses', 'anthropic'])
@pytest.mark.parametrize('stream', [False, True])
def test_workbuddy_text_before_protocol_conversion(meter, monkeypatch, protocol, stream):
    import codebuddy_proxy.__main__ as proxy
    state = SimpleNamespace(write_log=lambda *a, **k:None, write_body_log=lambda *a, **k:None,
                            verbose_llm=False, logger=None, traffic_account_id='one')
    monkeypatch.setattr(proxy, 'proxy_state', state)
    monkeypatch.setattr(proxy, 'diagnostic', lambda *a, **k:None)
    raw = 'data: ' + json.dumps({'choices':[{'index':0,'delta':{'content':'hello world'}}], 'usage':{'prompt_tokens':11000, 'completion_tokens':30000}}) + '\n\ndata: [DONE]\n\n'
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: real_client(
        transport=httpx.MockTransport(lambda request:httpx.Response(200, text=raw)), **kw))
    async def call():
        if stream:
            return StreamingResponse(proxy.stream_upstream('https://example.test', {}, {'model':'m'}, protocol, {}))
        result = await proxy.collect_upstream('https://example.test', {}, {'model':'m'}, protocol)
        return JSONResponse(proxy.convert_nonstream(result, protocol, {}))
    async def run():
        response = await traffic.track('workbuddy', 'one', 'm', call)
        if stream: _ = [part async for part in response.body_iterator]
        assert meter.snapshot()['tokens']['output_tokens'] == 30000
        assert meter.snapshot()['tokens']['input_tokens'] == 11000
        assert meter.snapshot()['active_requests'] == 0
    asyncio.run(run())


def test_admin_overview_is_local_private_and_read_only(meter):
    from codebuddy_proxy.admin_api import create_admin_router
    app = FastAPI(); app.include_router(create_admin_router(lambda:None))
    activity = meter.start('trae', 'one', 'm')
    with TestClient(app, client=('127.0.0.1',1234), base_url='http://localhost') as client:
        response = client.get('/admin/api/overview')
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        assert response.json()['accounts'][0]['account_id'] == 'one'
        assert client.put('/admin/api/overview', json={}).status_code >= 400
    with TestClient(app, client=('192.0.2.1',1234), base_url='http://localhost') as client:
        assert client.get('/admin/api/overview').status_code == 403
    activity.finish()


@pytest.mark.parametrize('explicit', [False, True])
def test_workbuddy_attempt_tracks_actual_selected_account(meter, monkeypatch, explicit):
    import codebuddy_proxy.__main__ as proxy
    state = SimpleNamespace(account_runtime=SimpleNamespace(account_id_for_client=lambda c:'fallback'), client=object())
    if explicit: state.traffic_account_id = 'selected'
    async def send(*args):
        assert meter.snapshot()['accounts'][0]['account_id'] == ('selected' if explicit else 'fallback')
        return JSONResponse({})
    monkeypatch.setattr(proxy, '_forward_chat_once_impl', send)
    asyncio.run(proxy._forward_chat_once({'model':'m'}, 'openai', {}, state))
    assert meter.snapshot()['active_requests'] == 0


def test_offline_tokenizer_and_request_scope(monkeypatch):
    from codebuddy_proxy import local_tokens
    import requests
    def network(*args, **kwargs): raise AssertionError('Tokenizer must not access the network')
    monkeypatch.setattr(requests, 'get', network)
    monkeypatch.setattr(local_tokens, '_encoding', None)
    assert local_tokens.encoding().encode_ordinary('hello world') == [15339, 1917]
    assert count_text('<|endoftext|>') > 1
    body = {'messages':[{'role':'user','content':'你好 hello'}]}
    base, excluded = count_request(body)
    assert excluded == 0
    assert count_request({**body, 'token':'private-secret', 'device_id':'private-device'})[0] == base
    image = {'type':'image_url','image_url':{'url':'data:image/png;base64,'+'A'*100000}}
    media = {'messages':[{'role':'user','content':[{'type':'text','text':'你好 hello'},image,{'type':'input_audio','data':'private'}]}]}
    assert count_request(media) == (base, 2)
    with_tools = {**body, 'tools':[{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]}
    assert count_request(with_tools)[0] > base


def test_reasoning_and_fragmented_tools_are_counted_once(meter):
    a = meter.start('workbuddy', 'one', 'm')
    a.feed({'choices':[{'delta':{'reasoning_content':'思考一下'}}]})
    a.feed({'choices':[{'delta':{'tool_calls':[{'index':0,'function':{'name':'lookup','arguments':'{"city":'}}]}}]})
    a.feed({'choices':[{'delta':{'tool_calls':[{'index':0,'function':{'name':'lookup','arguments':'"北京"}'}}]}}]})
    a.finish()
    expected = count_text('思考一下') + count_text('lookup') + count_text('{"city":"北京"}')
    assert meter.snapshot()['tokens']['output_tokens'] == expected
    assert a.parts == {} and a.tool_names == {}


@pytest.mark.parametrize('parts', [['你好，世界！'],list('你好，世界！'),['你','好，世','界！']])
def test_fragmentation_within_a_second_does_not_change_tokens(meter, parts):
    a = meter.start('loomy','one','m')
    for part in parts: a.feed({'choices':[{'delta':{'content':part}}]})
    a.finish()
    assert meter.snapshot()['tokens']['output_tokens'] == count_text('你好，世界！')


def test_late_usage_replaces_estimates_and_calibrates_without_double_counting(meter):
    a = meter.start('trae', 'one', 'm')
    a.request(100, 0)
    a.feed({'choices':[{'delta':{'content':'hello world'}}]})
    meter.clock = lambda:1001.0
    a.feed({'choices':[{'delta':{'content':'hello world'}}]})
    meter.clock = lambda:1002.0
    assert meter.snapshot()['tokens']['output_tokens'] == 4
    report = {'usage':{'prompt_tokens':80, 'completion_tokens':10}}
    a.feed(report); a.feed(report)
    data = meter.snapshot()
    assert data['tokens'] == {'input_tokens':80, 'output_tokens':10, 'total_tokens':90}
    assert [p['input_tokens'] for p in data['series']] == [80,0]
    assert [p['output_tokens'] for p in data['series']] == [5,5]
    assert data['usage_sources'] == {'upstream':1, 'estimated':0, 'mixed':0}
    a.finish()
    assert meter.snapshot()['average_output_tps'] == 5
    assert meter.snapshot()['usage_sources']['upstream'] == 1


@pytest.mark.parametrize('usage,input_count,output_count,source', [
    ({'prompt_tokens':0,'completion_tokens':0},0,0,'upstream'),
    ({'input_tokens':8,'output_tokens':3},8,3,'upstream'),
    ({'prompt_tokens':None,'input_tokens':8,'output_tokens':3},8,3,'upstream'),
    ({'prompt_tokens':9},9,2,'mixed'),
    ({'completion_tokens':7},100,7,'mixed'),
    ({'total_tokens':99},100,2,'estimated'),
    ({'prompt_tokens':True,'completion_tokens':-1},100,2,'estimated'),
    ({'prompt_tokens':'9','completion_tokens':float('nan')},100,2,'estimated'),
    ({},100,2,'estimated'),
])
def test_usage_field_presence_zero_aliases_and_invalid_fallback(meter, usage, input_count, output_count, source):
    a = meter.start('loomy','one','m'); a.request(100,0)
    a.feed({'choices':[{'delta':{'content':'hello world'}}], 'usage':usage})
    a.finish()
    assert meter.snapshot()['tokens'] == {'input_tokens':input_count, 'output_tokens':output_count, 'total_tokens':input_count+output_count}
    assert meter.snapshot()['usage_sources'][source] == 1


def test_partial_usage_then_more_text_stays_provisional_until_next_report(meter):
    a = meter.start('loomy','one','m'); a.request(10,0)
    a.feed({'choices':[{'delta':{'content':'hello world'}, 'usage':{'prompt_tokens':8,'completion_tokens':5}}]})
    meter.clock = lambda:1001.0
    a.feed({'choices':[{'delta':{'content':'hello'}}]})
    meter.clock = lambda:1002.0
    assert meter.snapshot()['tokens']['output_tokens'] == 6
    assert meter.snapshot()['usage_sources']['mixed'] == 1
    a.feed({'usage':{'completion_tokens':7}})
    assert meter.snapshot()['tokens']['output_tokens'] == 7
    assert meter.snapshot()['usage_sources']['upstream'] == 1
    a.finish()


def test_usage_correction_can_decrease_estimates_without_negative_buckets(meter):
    a = meter.start('trae','one','m'); a.request(100,0)
    b = meter.start('loomy','two','m'); b.request(20,0)
    a.feed({'choices':[{'delta':{'content':'hello world'}}]})
    b.feed({'choices':[{'delta':{'content':'hello world'}}]})
    meter.clock = lambda:1001.0
    a.feed({'choices':[{'delta':{'content':'hello'}}]})
    a.feed({'usage':{'prompt_tokens':0,'completion_tokens':1}})
    a.finish(); b.finish()
    meter.clock = lambda:1002.0
    data = meter.snapshot()
    assert data['tokens'] == {'input_tokens':20, 'output_tokens':3, 'total_tokens':23}
    assert sum(p['total_tokens'] for p in data['series']) == 23
    assert all(p[key]>=0 for p in data['series'] for key in ('input_tokens','output_tokens','total_tokens'))


def test_expired_history_correction_changes_totals_without_resurrecting_points(meter):
    a = meter.start('trae','one','m'); a.request(100,0)
    a.feed({'choices':[{'delta':{'content':'hello world'}}]})
    meter.clock = lambda:1001.0
    meter.snapshot()
    meter.clock = lambda:1201.0
    a.feed({'usage':{'prompt_tokens':80,'completion_tokens':10}})
    a.finish()
    data = meter.snapshot()
    assert data['tokens']['total_tokens'] == 90
    assert sum(p['total_tokens'] for p in data['series']) == 0
    assert len(data['series']) == 120
    assert meter.buckets == {}


def test_decode_average_excludes_ttft_and_uses_total_tokens_over_total_decode_time(meter):
    a = meter.start('trae','one','m')
    meter.clock = lambda:1002.0
    a.feed({'choices':[{'delta':{'reasoning_content':'hello'}}], 'usage':{'prompt_tokens':5,'completion_tokens':100}})
    meter.clock = lambda:1004.0
    a.finish()
    assert meter.snapshot()['average_output_tps'] == 50
    b = meter.start('trae','two','m')
    meter.clock = lambda:1009.0
    b.feed({'choices':[{'delta':{'content':'hello'}}], 'usage':{'prompt_tokens':5,'completion_tokens':300}})
    meter.clock = lambda:1013.0
    b.finish()
    assert meter.snapshot()['average_output_tps'] == pytest.approx(400/6)
    c = meter.start('loomy','three','m')
    c.feed({'choices':[{'delta':{'content':'hello world'}}]})
    meter.clock = lambda:1015.0
    c.finish()
    assert meter.snapshot()['average_output_tps'] == pytest.approx(402/8)


def test_usage_without_first_output_does_not_invent_decode_speed(meter):
    a = meter.start('trae','one','m')
    a.feed({'usage':{'prompt_tokens':100, 'completion_tokens':20}})
    meter.clock = lambda:1005.0
    a.finish()
    assert meter.snapshot()['average_output_tps'] is None
    assert meter.snapshot()['tokens']['total_tokens'] == 120


def test_long_request_ledger_is_bounded_and_correctable(meter):
    a = meter.start('trae','one','m'); a.request(10,0)
    for second in range(1000,1300):
        meter.clock = lambda second=second:float(second)
        a.feed({'choices':[{'delta':{'content':'hello'}}]})
    a.feed({'usage':{'prompt_tokens':8,'completion_tokens':200}})
    a.finish()
    assert meter.snapshot()['tokens'] == {'input_tokens':8, 'output_tokens':200, 'total_tokens':208}
    assert len(a.ledger[1]) <= meter.window+1
    assert max(a.ledger[1].values()) <= 1

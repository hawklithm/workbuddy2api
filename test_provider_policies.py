import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.provider_policies import (DEFAULT_RULES, Failure, PolicyError, PolicyRunner,
                                               PolicyRuntime, ProviderPolicies, match_rule)
from codebuddy_proxy.routing_diagnostics import RouteTrace


def document(**changes):
    rule=copy.deepcopy(DEFAULT_RULES[0]);rule.update(changes)
    return {'version':1,'revision':1,'rules':[rule]}


def test_persistence_validation_and_revision_conflicts(tmp_path):
    store=ProviderPolicies(tmp_path)
    assert store.read()['rules']==DEFAULT_RULES
    rules=document()['rules']
    assert store.save(rules,0)['revision']==1
    assert ProviderPolicies(tmp_path).read()['rules']==rules
    with pytest.raises(PolicyError):store.save([],0)
    before=store.path.read_bytes()
    bad=copy.deepcopy(rules);bad[0]['retry']['max_retries']=True
    with pytest.raises(PolicyError):store.save(bad,1)
    assert store.path.read_bytes()==before
    assert store.save([],1)['rules']==[]
    store.path.write_text('{broken')
    with pytest.raises(PolicyError):store.read()


def test_matching_preserves_confirmed_errors_and_supports_precise_overrides():
    doc=document()
    busy=Failure.build(429,{'error':{'code':429,'type':'rate_limit_error','message':'模型服务当前繁忙，请稍候'}})
    assert match_rule(doc,'loomy',busy)['id']=='loomy-429'
    assert match_rule(doc,'workbuddy',busy) is None
    exhausted=Failure.build(429,{'error':{'type':'insufficient_quota','message':'额度耗尽'}})
    assert match_rule(doc,'loomy',exhausted) is None
    precise=copy.deepcopy(doc['rules'][0]);precise.update(id='specific',match={'business_code':'custom'})
    doc['rules'].append(precise)
    assert match_rule(doc,'loomy',Failure.build(429,{'code':'custom','type':'insufficient_quota'}))['id']=='specific'


@pytest.mark.parametrize('wrapped',[False,True])
def test_workbuddy_nested_quota_code_and_request_id_are_preserved(wrapped):
    from codebuddy_proxy.model_failover import error_outcome
    from codebuddy_proxy.routing_diagnostics import error_fields
    raw={'error':{'data':{'code':14018,'msg':'额度已用尽 token=private-secret','requestId':'upstream-14018'}}}
    source={'type':'upstream_error','code':429,'message':json.dumps(raw,ensure_ascii=False)} if wrapped else raw
    failure=Failure.build(429,source)
    assert failure.code=='14018' and failure.request_id=='upstream-14018'
    assert '额度已用尽' in failure.message and 'private-secret' not in failure.message
    assert error_outcome(source,'workbuddy')=='quota'
    assert match_rule(document(provider='workbuddy'),'workbuddy',failure) is None
    precise=document(provider='workbuddy',match={'business_code':'14018','http_status':429})
    assert match_rule(precise,'workbuddy',failure)['id']=='loomy-429'
    assert error_fields({'error':{'message':'{invalid json'}})['upstream_reason']=='{invalid json'
    oversized={'error':{'message':'{"code":14018,"msg":"'+'x'*9000+'"}'}}
    assert 'upstream_code' not in error_fields(oversized)


@pytest.mark.parametrize('remaining',[100,0,None])
def test_bounded_retries_balance_unknown_or_zero_never_mean_exhaustion(tmp_path,remaining):
    async def run():
        now=[0.0];events=[];calls=[];probes=[]
        async def sleep(delay):now[0]+=delay;await asyncio.sleep(0)
        async def balance(target):
            probes.append(target)
            if remaining is None:raise TimeoutError()
            return {'remaining':remaining}
        async def send():
            calls.append(1)
            raise HTTPException(429,{'error':{'code':429,'type':'rate_limit_error','message':'busy'}})
        runner=PolicyRunner(tmp_path,document(),balance,PolicyRuntime(clock=lambda:now[0]),sleep)
        trace=RouteTrace(lambda event,**fields:events.append({'event':event,**fields}))
        target={'provider':'loomy','account_id':'a'}
        response=await runner.run(send,target,'m',trace,True)
        assert response.status_code==429 and response.policy_terminal
        assert len(calls)==4 and len(probes)==1 and 7 <= now[0] <= 8.4
        assert events[-1]['action']=='return_error' and events[-1]['cooldown_seconds']==10
        facts=next(e for e in events if e['event']=='provider_policy_balance')
        assert facts['status']==('unknown' if remaining is None else 'positive' if remaining else 'zero')
        response=await runner.run(send,target,'m',trace,True)
        assert response.status_code==429 and len(calls)==4
    asyncio.run(run())


def test_retry_after_larger_than_budget_returns_without_early_retry(tmp_path):
    async def run():
        calls=[]
        async def send():
            calls.append(1)
            return JSONResponse({'error':{'type':'rate_limit_error','message':'wait'}},status_code=429,headers={'Retry-After':'60'})
        async def balance(target):return {'remaining':5}
        response=await PolicyRunner(tmp_path,document(),balance,PolicyRuntime()).run(send,{'provider':'loomy','account_id':'a'},'m',RouteTrace(),True)
        assert len(calls)==1 and response.headers['retry-after']=='60'
    asyncio.run(run())


def test_sse_before_content_retries_and_after_content_never_replays(tmp_path):
    from codebuddy_proxy.model_failover import observe_response
    async def run():
        now=[0];calls=[];events=[]
        async def sleep(delay):now[0]+=delay
        async def balance(target):return {'remaining':5}
        async def send():
            calls.append(1)
            async def stream():
                if len(calls)==1:yield 'data: {"error":{"code":429,"type":"rate_limit_error","message":"busy"}}\n\n'
                else:
                    yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
                    yield 'data: {"error":{"type":"rate_limit_error","message":"late busy"}}\n\n'
            return StreamingResponse(stream())
        runner=PolicyRunner(tmp_path,document(),balance,PolicyRuntime(clock=lambda:now[0]),sleep)
        target={'provider':'loomy','account_id':'a'};updates=[]
        trace=RouteTrace(lambda event,**fields:events.append(fields))
        response=await runner.run(send,target,'m',trace,True)
        assert len(calls)==2
        response=observe_response(response,tmp_path,'m',target,target,[],recorder=updates.append,trace=trace,
             classifier=lambda error:runner.stream_outcome(error,target,'m',trace,lambda *args:None,True))
        result=''.join([chunk async for chunk in response.body_iterator])
        assert 'hello' in result and 'late busy' in result and len(calls)==2
        assert updates==['policy_handled']
    asyncio.run(run())


def test_preview_and_write_guards_do_not_query_upstream(tmp_path):
    app=FastAPI();app.include_router(create_admin_router(lambda:SimpleNamespace(store=SimpleNamespace(root=tmp_path))))
    with TestClient(app,base_url='http://localhost',client=('127.0.0.1',1)) as client:
        path='/admin/api/provider-error-policies';doc=client.get(path).json()
        assert doc['rules']==DEFAULT_RULES
        assert client.put(path,json={'rules':[],'revision':0}).status_code==403
        headers={'X-Account-Manager':'1'}
        preview={'rules':doc['rules'],'provider':'loomy','http_status':429,'error':{'type':'rate_limit_error','message':'busy'},'retry_after':'2'}
        result=client.post(path+'/preview',headers=headers,json=preview).json()
        assert result['rule_id']=='loomy-429' and result['preview_only'] and result['retry_after_seconds']==2
        assert not (tmp_path/'provider-error-policies.json').exists()
        assert client.put(path,headers=headers,json={'rules':[],'revision':0}).status_code==200
        assert client.put(path,headers=headers,json={'rules':[],'revision':0}).status_code==409


def test_shared_balance_query_survives_caller_cancellation_and_expires():
    async def run():
        now=[0];state=PolicyRuntime(clock=lambda:now[0]);started=asyncio.Event();finish=asyncio.Event();calls=[]
        async def fetch():
            calls.append(1);started.set();await finish.wait();return {'remaining':17,'partial':True}
        first=asyncio.create_task(state.balance('account',fetch));await started.wait()
        second=asyncio.create_task(state.balance('account',fetch));await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):await first
        finish.set();result=await second
        assert len(calls)==1 and result['shared'] and result['remaining']==17 and result['partial']
        assert (await state.balance('account',fetch))['shared']
        now[0]=6
        assert not (await state.balance('account',fetch))['shared'] and len(calls)==2
    asyncio.run(run())


def test_only_one_recovery_probe_and_rule_revision_bypasses_old_gate(tmp_path):
    async def run():
        now=[0];state=PolicyRuntime(clock=lambda:now[0]);target={'provider':'loomy','account_id':'a'}
        doc=document();rule=doc['rules'][0];rule['retry']['enabled']=False
        async def balance(target):return {'remaining':5}
        async def error():return JSONResponse({'error':{'code':429,'message':'busy'}},status_code=429)
        runner=PolicyRunner(tmp_path,doc,balance,state)
        await runner.run(error,target,'m',RouteTrace(),True);now[0]=11
        entered=asyncio.Event();finish=asyncio.Event();calls=[]
        async def recovery():
            calls.append(1);entered.set();await finish.wait();return JSONResponse({'choices':[]})
        first=asyncio.create_task(runner.run(recovery,target,'m',RouteTrace(),True));await entered.wait()
        events=[]
        trace=RouteTrace(lambda event,**fields:events.append({'event':event,**fields}))
        assert (await runner.run(recovery,target,'m',trace,True)).status_code==429
        assert events[-1]['gate_reason']=='probe_in_progress'
        assert len(calls)==1
        finish.set();assert (await first).status_code==200
        assert not state.gates
        await runner.run(error,target,'m',RouteTrace(),True)
        doc['revision']=2
        assert (await runner.run(recovery,target,'m',RouteTrace(),True)).status_code==200
    asyncio.run(run())


def test_preflight_never_replays_content_and_error_in_one_chunk(tmp_path):
    async def run():
        calls=[]
        async def send():
            calls.append(1)
            async def stream():
                yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: {"error":{"type":"rate_limit_error","message":"busy"}}\n\n'
            return StreamingResponse(stream())
        async def balance(target):raise AssertionError('content already committed')
        response=await PolicyRunner(tmp_path,document(),balance,PolicyRuntime()).run(send,{'provider':'loomy','account_id':'a'},'m',RouteTrace(),True)
        result=''.join([chunk async for chunk in response.body_iterator])
        assert len(calls)==1 and 'hello' in result
    asyncio.run(run())


def test_balance_wait_blocks_other_calls_without_premature_switch(tmp_path, monkeypatch):
    from codebuddy_proxy import traffic
    meter=traffic.TrafficMeter()
    monkeypatch.setattr(traffic,'meter',meter)
    async def run():
        started=asyncio.Event();finish=asyncio.Event();calls=[]
        async def balance(target):started.set();await finish.wait();return {'remaining':5}
        async def send():
            calls.append(1)
            return JSONResponse({'error':{'code':429,'message':'busy'}},status_code=429)
        doc=document(on_exhausted='switch');doc['rules'][0]['retry']['enabled']=False
        runner=PolicyRunner(tmp_path,doc,balance,PolicyRuntime());target={'provider':'loomy','account_id':'a'}
        first=asyncio.create_task(runner.run(send,target,'m',RouteTrace(),True));await started.wait()
        snapshot=meter.snapshot()
        assert snapshot['waiting_requests']==1 and snapshot['accounts'][0]['waiting_requests']==1
        blocked=await runner.run(send,target,'m',RouteTrace(),True)
        assert blocked.policy_terminal and not hasattr(blocked,'policy_switch_outcome') and len(calls)==1
        finish.set();assert (await first).policy_switch_outcome=='temporary'
        assert meter.snapshot()['waiting_requests']==0
        assert (await runner.run(send,target,'m',RouteTrace(),True)).policy_switch_outcome=='temporary'
    asyncio.run(run())


def test_older_success_does_not_clear_a_newer_limit(tmp_path):
    async def run():
        started=asyncio.Event();finish=asyncio.Event()
        doc=document(check_balance=False);doc['rules'][0]['retry']['enabled']=False
        async def balance(target):raise AssertionError('disabled')
        runner=PolicyRunner(tmp_path,doc,balance,PolicyRuntime());target={'provider':'loomy','account_id':'a'}
        async def old_success():started.set();await finish.wait();return JSONResponse({'choices':[]})
        async def error():return JSONResponse({'error':{'code':429,'message':'busy'}},status_code=429)
        first=asyncio.create_task(runner.run(old_success,target,'m',RouteTrace(),True));await started.wait()
        assert (await runner.run(error,target,'m',RouteTrace(),True)).policy_terminal
        finish.set();assert (await first).status_code==200
        assert (await runner.run(old_success,target,'m',RouteTrace(),True)).policy_terminal
    asyncio.run(run())


def test_fragmented_utf8_error_preserves_reason_and_retries(tmp_path):
    async def run():
        calls=[];now=[0]
        async def sleep(delay):now[0]+=delay
        async def send():
            calls.append(1)
            async def stream():
                payload='data: {"error":{"code":429,"type":"rate_limit_error","message":"模型繁忙"}}\n\n'.encode()
                for char in payload:yield bytes([char])
            return StreamingResponse(stream())
        async def balance(target):return {'remaining':5}
        response=await PolicyRunner(tmp_path,document(),balance,PolicyRuntime(clock=lambda:now[0]),sleep).run(send,{'provider':'loomy','account_id':'a'},'m',RouteTrace(),True)
        assert len(calls)==4 and json.loads(response.body)['error']['message']=='模型繁忙'
    asyncio.run(run())


@pytest.mark.parametrize('auto_assign',[False,True])
@pytest.mark.parametrize('confirmed_quota',[False,True])
def test_switch_and_confirmed_quota_use_priority_and_proper_cooldown(tmp_path,monkeypatch,auto_assign,confirmed_quota):
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    from codebuddy_proxy.session_routing import SessionRouting,session_key
    config=routing.ModelRouting(tmp_path);target={'provider':'loomy','account_id':'lm'}
    wb={'provider':'workbuddy','account_id':'wb'};trae={'provider':'trae','account_id':'tr'}
    config.set('m',target);config.set_auto_switch('m',True);config.set_auto_assign('m',auto_assign)
    config.set_switch_order('m',[trae,wb,target])
    doc=document(on_exhausted='switch',check_balance=False);doc['rules'][0]['retry']['enabled']=False
    ProviderPolicies(tmp_path).save(doc['rules'],0)
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path))
    async def candidates(*args,**kwargs):return {'m':[target,wb,trae]},0
    monkeypatch.setattr(routing,'list_candidates',candidates)
    calls=[];events=[]
    async def dispatch(body,protocol,original,state,manager,selected):
        calls.append(selected)
        if selected==target:
            if confirmed_quota:
                rejection=HTTPException(403,'generic upstream error')
                rejection.provider_failure=Failure.build(403,{'code':'CREDITS_EXHAUSTED','message':'insufficient balance'})
                raise rejection
            return JSONResponse({'error':{'code':429,'message':'busy'}},status_code=429)
        return JSONResponse({'choices':[]})
    monkeypatch.setattr(proxy,'_dispatch_routed_attempt',dispatch)
    session=session_key({'session_id':'s'},{})
    if auto_assign:SessionRouting(tmp_path).resolve(session,'m',[target])
    async def run():
        token=proxy._request_state.set(SimpleNamespace(account_runtime=manager,inbound_headers={},write_log=lambda event,**fields:events.append({'event':event,**fields})))
        try:assert (await proxy.route_model_chat({'model':'m','messages':[],'session_id':'s'},'openai')).status_code==200
        finally:proxy._request_state.reset(token)
    asyncio.run(run())
    assert calls==[target,trae]
    cooldown=next(e for e in events if e['event']=='model_route_retry_decision')
    assert cooldown['outcome']==('quota' if confirmed_quota else 'temporary') and cooldown['cooldown_seconds']==(3600 if confirmed_quota else 10)
    if auto_assign:
        db=SessionRouting(tmp_path).connect()
        assert db.execute('SELECT reason FROM availability').fetchone()[0]==('quota' if confirmed_quota else 'temporary');db.close()


def test_direct_loomy_retries_stay_on_initial_account(tmp_path,monkeypatch):
    from codebuddy_proxy import loomy_gateway as gateway
    from codebuddy_proxy import provider_policies as policies
    doc=document(check_balance=False);doc['rules'][0]['retry'].update(interval_seconds=.1,max_retries=1)
    ProviderPolicies(tmp_path).save(doc['rules'],0)
    selections=[];calls=[]
    class Accounts:
        async def get(self,account):
            selections.append(account);return {'id':account or 'initial'}
    accounts=Accounts();manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path))
    app=FastAPI();app.include_router(gateway.router)
    app.state.trae_parse_request_body=lambda request:request.json()
    app.state.trae_get_account_manager=lambda:manager
    monkeypatch.setattr(gateway,'get_accounts',lambda request:accounts)
    async def forward(body,accounts,account,*args):
        calls.append(account)
        raise HTTPException(429,{'error':{'code':'429','type':'rate_limit_error','message':'busy'}})
    monkeypatch.setattr(gateway,'forward_loomy',forward)
    monkeypatch.setattr(policies,'runtime',PolicyRuntime())
    with TestClient(app) as client:
        result=client.post('/loomy/v1/chat/completions',json={'model':'m','messages':[]})
    assert result.status_code==429 and calls==['initial','initial'] and selections==[None]


def test_trae_policy_matches_original_http_status_and_error_type(tmp_path,monkeypatch):
    import httpx
    from codebuddy_proxy import trae_gateway as gateway
    real_client=httpx.AsyncClient;calls=[]
    def upstream(request):
        calls.append(1)
        return httpx.Response(503,json={'error':{'code':'E_BUSY','type':'vendor_busy','message':'wait'}},headers={'Retry-After':'0'})
    monkeypatch.setattr(gateway.httpx,'AsyncClient',lambda **kwargs:real_client(transport=httpx.MockTransport(upstream),**kwargs))
    async def run():
        doc=document(provider='trae',match={'http_status':503,'error_type':'vendor_busy'},check_balance=False)
        doc['rules'][0]['retry'].update(interval_seconds=.1,max_retries=1)
        async def balance(target):raise AssertionError('disabled')
        response=await PolicyRunner(tmp_path,doc,balance,PolicyRuntime()).run(
            lambda:gateway._send_trae({'model':'m'},{},'jwt','device','machine'),{'provider':'trae','account_id':'a'},'m',RouteTrace(),True)
        assert response.status_code==503 and json.loads(response.body)['error']['code']=='E_BUSY' and len(calls)==2
    asyncio.run(run())


def test_trae_stream_preserves_vendor_error_type():
    from codebuddy_proxy.trae_gateway import Converter
    frames=Converter('m').event('error',{'code':'CUSTOM','type':'overloaded_error','message':'busy'})
    failure=Failure.build(200,frames[0])
    assert failure.code=='CUSTOM' and failure.error_type=='overloaded_error' and failure.status==503


@pytest.mark.parametrize('stream_error',[False,True])
def test_workbuddy_aggregation_keeps_error_metadata_for_exact_rules(monkeypatch,stream_error):
    import httpx
    import codebuddy_proxy.__main__ as proxy
    real_client=httpx.AsyncClient
    error={'code':'WB_CUSTOM','type':'rate_limit_error','message':'wait'}
    def upstream(request):
        return httpx.Response(200,content=('data: '+json.dumps({'error':error})+'\n\n').encode()) if stream_error else httpx.Response(429,json={'error':error})
    monkeypatch.setattr(proxy.httpx,'AsyncClient',lambda **kwargs:real_client(transport=httpx.MockTransport(upstream),**kwargs))
    monkeypatch.setattr(proxy,'get_state',lambda:SimpleNamespace())
    async def run():
        with pytest.raises(HTTPException) as exc:await proxy.collect_upstream('https://upstream.example/chat',{}, {'model':'m'},'openai')
        failure=Failure.from_exception(exc.value)
        assert failure.code=='WB_CUSTOM' and failure.error_type=='rate_limit_error' and failure.message=='wait'
        assert failure.transport_status==(200 if stream_error else 429)
        assert match_rule(document(provider='workbuddy',match={'business_code':'WB_CUSTOM'}),'workbuddy',failure)
    asyncio.run(run())


@pytest.mark.parametrize('auto_assign',[False,True])
def test_policy_exhaustion_never_falls_back_to_legacy_quota_or_rebinds(tmp_path,monkeypatch,auto_assign):
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    from codebuddy_proxy.session_routing import SessionRouting
    config=routing.ModelRouting(tmp_path);target={'provider':'loomy','account_id':'lm'}
    config.set('m',target);config.set_auto_switch('m',True);config.set_auto_assign('m',auto_assign)
    doc=document();doc['rules'][0]['retry'].update(interval_seconds=.1,max_retries=1)
    ProviderPolicies(tmp_path).save(doc['rules'],0)
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path,get_client=lambda account:account),
                            loomy_accounts=SimpleNamespace(credits=lambda account:None))
    events=[];calls=[]
    async def candidates(*args,**kwargs):return {'m':[target,{'provider':'workbuddy','account_id':'wb'}]},0
    monkeypatch.setattr(routing,'list_candidates',candidates)
    async def dispatch(body,protocol,original,state,manager,target):
        calls.append(target['provider'])
        raise HTTPException(429,{'error':{'code':429,'type':'rate_limit_error','message':'busy'}})
    monkeypatch.setattr(proxy,'_dispatch_routed_attempt',dispatch)
    if auto_assign:
        assert SessionRouting(tmp_path).resolve('s','m',[target])==target
    async def run():
        from codebuddy_proxy.session_routing import session_key
        if auto_assign:
            store=SessionRouting(tmp_path)
            key=session_key({'session_id':'s'},{})
            store.resolve(key,'m',[target])
        token=proxy._request_state.set(SimpleNamespace(account_runtime=manager,inbound_headers={},write_log=lambda event,**fields:events.append({'event':event,**fields})))
        try:
            response=await proxy.route_model_chat({'model':'m','messages':[],'session_id':'s'},'openai')
            assert response.status_code==429
        finally:proxy._request_state.reset(token)
    asyncio.run(run())
    assert calls==['loomy','loomy']
    assert not any(e['event'] in ('model_route_fallback','model_failover_changed') for e in events)
    if auto_assign:
        db=SessionRouting(tmp_path).connect()
        assert db.execute('SELECT COUNT(*) FROM availability').fetchone()[0]==0
        db.close()


def test_retry_backoff_is_visible_and_removed_on_cancellation(tmp_path, monkeypatch):
    from codebuddy_proxy import traffic
    meter=traffic.TrafficMeter()
    monkeypatch.setattr(traffic,'meter',meter)
    async def run():
        started=asyncio.Event()
        async def sleep(delay):
            started.set()
            await asyncio.Event().wait()
        async def send():
            return JSONResponse({'error':{'code':429,'type':'rate_limit_error','message':'busy'}},status_code=429)
        async def balance(target):return {'remaining':100}
        state=PolicyRuntime()
        runner=PolicyRunner(tmp_path,document(),balance,state,sleep)
        target={'provider':'loomy','account_id':'a'}
        job=asyncio.create_task(runner.run(send,target,'raw-model',RouteTrace(),True))
        await started.wait()
        snapshot=meter.snapshot()
        assert snapshot['active_requests']==0 and snapshot['waiting_requests']==1
        assert snapshot['accounts'][0]['waiting_requests']==1
        assert snapshot['accounts'][0]['recent_models']==['raw-model']
        assert snapshot['accounts'][0]['usage_source'] is None
        assert meter.routing_load()=={('loomy','a'):1}
        assert state.recent_limit_count(tmp_path,1,target,'raw-model')==1
        job.cancel()
        with pytest.raises(asyncio.CancelledError):await job
        assert meter.snapshot()['waiting_requests']==0 and meter.snapshot()['accounts']==[]
    asyncio.run(run())


def test_recent_limit_expires_and_is_scoped_to_account_and_model(tmp_path):
    async def run():
        now=[100.0];state=PolicyRuntime(clock=lambda:now[0]);target={'provider':'loomy','account_id':'a'}
        state.note_limit(state.key(tmp_path,1,target,'m'))
        assert state.recent_limit_count(tmp_path,1,target,'m')==1
        assert state.recent_limit_count(tmp_path,1,target,'other')==0
        assert state.recent_limit_count(tmp_path,1,{'provider':'loomy','account_id':'b'},'m')==0
        now[0]=160.0
        assert state.recent_limit_count(tmp_path,1,target,'m')==0
    asyncio.run(run())


def test_retry_wait_clears_after_success(tmp_path, monkeypatch):
    from codebuddy_proxy import traffic
    meter=traffic.TrafficMeter()
    monkeypatch.setattr(traffic,'meter',meter)
    async def run():
        started=asyncio.Event(); release=asyncio.Event(); calls=[]
        async def sleep(delay):
            started.set(); await release.wait()
        async def send():
            calls.append(1)
            if len(calls)==1:
                return JSONResponse({'error':{'code':429,'type':'rate_limit_error','message':'busy'}},status_code=429)
            return JSONResponse({'choices':[]})
        async def balance(target):return {'remaining':5}
        now=[0.0]
        async def timed_sleep(delay):
            await sleep(delay); now[0]+=delay
        runner=PolicyRunner(tmp_path,document(),balance,PolicyRuntime(clock=lambda:now[0]),timed_sleep)
        job=asyncio.create_task(runner.run(send,{'provider':'loomy','account_id':'a'},'m',RouteTrace(),True))
        await started.wait()
        assert meter.snapshot()['waiting_requests']==1
        release.set()
        assert (await job).status_code==200
        assert len(calls)==2 and meter.snapshot()['waiting_requests']==0
    asyncio.run(run())

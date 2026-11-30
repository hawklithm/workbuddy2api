import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.model_routing import FailoverState, ModelRouting, RoutingError
from codebuddy_proxy.session_routing import SessionRouting


def account(name, provider='workbuddy'):
    return {'provider':provider, 'account_id':name}


def test_order_persists_through_other_settings_and_appends_new_candidates(tmp_path):
    config = ModelRouting(tmp_path)
    a,b,c = account('a'),account('b','loomy'),account('c')
    config.set('m',b)
    assert config.order_candidates('m',[a,b,c],b)==[b,a,c]
    config.set_switch_order('m',[c,b,a])
    config.set_auto_switch('m',True); config.set_auto_assign('m',True); config.set('m',b)
    config = ModelRouting(tmp_path)
    assert config.read_switch_order()=={'m':[c,b,a]}
    assert config.order_candidates('m',[a,b,c,account('new')],b)==[c,b,a,account('new')]
    assert config.order_candidates('m',[a,b],b)==[b,a], 'missing candidates never get dispatched'
    config.set_switch_order('m',[])
    assert config.read_switch_order()=={} and config.read_auto_switch()['m']


@pytest.mark.parametrize('order', [None, {}, [account('a'),account('a')], [account('a','unknown')],
                                   [{'provider':'workbuddy','account_id':'a','token':'private'}],
                                   [account(str(i)) for i in range(101)]])
def test_invalid_order_does_not_modify_config(tmp_path,order):
    config=ModelRouting(tmp_path); config.set_switch_order('m',[account('ok')])
    before=config.path.read_bytes()
    with pytest.raises(RoutingError): config.set_switch_order('m',order)
    assert config.path.read_bytes()==before


def test_priority_endpoint_validates_model_support_and_keeps_cooldowns(tmp_path,monkeypatch):
    import codebuddy_proxy.model_routing as routing
    a,b=account('a'),account('b','loomy')
    config=ModelRouting(tmp_path); config.set('m',b)
    state=FailoverState(); state.choose(tmp_path,'m',b,[a,b]); state.record(tmp_path,'m',b,b,[a,b],'quota')
    monkeypatch.setattr(routing,'failover_state',state)
    async def candidates(*args,**kwargs): return {'m':[a,b]},0
    monkeypatch.setattr(routing,'list_candidates',candidates)
    events=[];app=FastAPI()
    app.include_router(create_admin_router(lambda:SimpleNamespace(store=SimpleNamespace(root=tmp_path)),event_logger=lambda event,**fields:events.append(fields)))
    with TestClient(app,base_url='http://localhost',client=('127.0.0.1',1111)) as client:
        path='/admin/api/model-routing/switch-order'; headers={'X-Account-Manager':'1'}
        assert client.put(path,json={'model':'m','order':[b,a]}).status_code==403
        assert client.put(path,headers=headers,json={'model':'m','order':[account('unsupported')]}).status_code==409
        assert client.put(path,headers=headers,json={'model':'m','order':[a,a]}).status_code==400
        response=client.put(path,headers=headers,json={'model':'m','order':[b,a]})
        assert response.status_code==200 and 'no-store' in response.headers['cache-control']
        assert client.get('/admin/api/model-routing').json()['default_switch_order']['m']==[b,a]
        assert state.choose(tmp_path,'m',b,[b,a])==a
        assert state.describe(tmp_path,'m')['cooldown_count']==1
        assert events[-1]['action']=='switch_order' and events[-1]['failover_reset'] is False
        assert client.put(path,headers=headers,json={'model':'m','order':[]}).status_code==200


def test_manual_failover_follows_order_skips_cold_and_rejected_accounts(tmp_path,monkeypatch):
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.model_failover as failover
    current,cold,spent,ready=[account(n) for n in ['current','cold','spent','ready']]
    config=ModelRouting(tmp_path);config.set('m',current);config.set_auto_switch('m',True)
    config.set_switch_order('m',[cold,spent,ready,current])
    options=[current,ready,spent,cold]
    state=FailoverState();state.choose(tmp_path,'m',current,options)
    state.models[(str(tmp_path),'m')]['failed'][('workbuddy','cold')]=10**12
    monkeypatch.setattr(routing,'failover_state',state)
    monkeypatch.setattr(failover,'failover_state',state)
    async def candidates(*args,**kwargs):return {'m':options},0
    monkeypatch.setattr(routing,'list_candidates',candidates)
    calls=[]
    async def forward(*args,**kwargs):
        picked=proxy.get_request_state()._client;calls.append(picked)
        if picked!='ready':return JSONResponse({'error':{'code':6004,'message':'rate limit'}},status_code=429,headers={'Retry-After':'120'})
        return JSONResponse({'selected':picked})
    monkeypatch.setattr(proxy,'forward_chat',forward)
    async def run():
        manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path,get_client=lambda name:name))
        token=proxy._request_state.set(SimpleNamespace(account_runtime=manager))
        try:
            response=await proxy.route_model_chat({'model':'m','messages':[]},'openai')
            assert json.loads(response.body)['selected']=='ready'
        finally:proxy._request_state.reset(token)
    asyncio.run(run())
    assert calls==['current','spent','ready']
    assert state.describe(tmp_path,'m')['cooldown_count']==3


def test_session_reassignment_obeys_order_and_cooldown_expiry(tmp_path,monkeypatch):
    import codebuddy_proxy.session_routing as sessions
    now=[1000];monkeypatch.setattr(sessions.time,'time',lambda:now[0])
    a,b,c=account('a'),account('b'),account('c')
    store=SessionRouting(tmp_path)
    assert store.resolve('s','m',[a,b,c])==a
    store.record('m',a,'quota',True,cooldown=200)
    store.record('m',c,'quota',True,cooldown=20)
    assert store.resolve('s','m',[a,b,c],switch_order=[c,b,a])==b
    now[0]=1021
    store.record('m',b,'quota',True,cooldown=100)
    assert store.resolve('s','m',[a,b,c],switch_order=[c,b,a])==c


def test_missing_configured_account_does_not_disable_backup_cooldown(tmp_path):
    state=FailoverState();initial=account('deleted');b,c=account('b'),account('c')
    assert state.choose(tmp_path,'m',initial,[b,c])==b
    state.record(tmp_path,'m',initial,b,[b,c],'quota')
    assert state.choose(tmp_path,'m',initial,[b,c])==c


def test_priority_never_reenables_excluded_session_accounts(tmp_path):
    a,b,c=account('a'),account('b'),account('c')
    store=SessionRouting(tmp_path)
    assert store.resolve('s','m',[a,b,c])==a
    store.record('m',a,'quota',True)
    db=store.connect()
    db.execute('INSERT INTO assignment_exclusions VALUES (?,?,?)',('m','workbuddy','b'))
    db.close()
    assert store.resolve('s','m',[a,b,c],switch_order=[b,c,a])==c

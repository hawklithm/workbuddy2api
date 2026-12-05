import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.model_routing import ModelRouting, FailoverState
from codebuddy_proxy.provider_policies import Failure, PolicyRuntime, ProviderPolicies
from codebuddy_proxy.session_routing import SessionRouting


def fixture(tmp_path,monkeypatch):
    import codebuddy_proxy.cooldown_status as status
    import codebuddy_proxy.model_routing as routing
    accounts=[{'id':'cold','nickname':'Cold','backend':'domestic','session':{'token':'PRIVATE'}},
              {'id':'ready','nickname':'Ready','backend':'global'}, {'id':'unknown','nickname':'Unknown'}]
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path,list_accounts=lambda:accounts),
                            trae_accounts=SimpleNamespace(snapshot=lambda:{'accounts':[{'id':'tr','uid':'Trae'}]}))
    options=[{'provider':'workbuddy','account_id':a['id'],'label':a['nickname'],'backend':a.get('backend')} for a in accounts[:2]]
    options.append({'provider':'trae','account_id':'tr','label':'Trae','upstream_model':'vendor-m'})
    calls=[]
    async def candidates(*args,**kwargs):calls.append(1);return {'m':options},0
    monkeypatch.setattr(routing,'list_candidates',candidates)
    state=FailoverState();monkeypatch.setattr(status,'failover_state',state)
    app=FastAPI();app.include_router(create_admin_router(lambda:manager))
    return app,manager,options,calls,state


def test_session_cooldowns_exclusions_expiry_and_local_only_refresh(tmp_path,monkeypatch):
    app,manager,options,calls,state=fixture(tmp_path,monkeypatch)
    config=ModelRouting(tmp_path);config.set_auto_assign('m',True);config.set_auto_switch('m',True)
    sessions=SessionRouting(tmp_path)
    sessions.record('m',options[0],'quota',True,cooldown=120)
    sessions.record('m',options[1],'auth',True,cooldown=-1)
    sessions.set_assignment_excluded('m','workbuddy','cold',True)
    before=sessions.path.read_bytes()
    with TestClient(app,base_url='http://localhost',client=('127.0.0.1',1)) as client:
        assert client.get('/admin/api/model-routing').status_code==200
        for _ in range(2):
            response=client.get('/admin/api/model-routing/cooldowns',params={'model':'m'})
            assert response.status_code==200 and response.headers['cache-control']=='no-store'
            data=response.json();rows={a['account_id']:a for a in data['accounts']}
            assert rows['cold']['status']=='excluded' and rows['cold']['cooling']
            assert 0<rows['cold']['remaining_seconds']<=120
            assert rows['cold']['sources'][0]['reason']=='quota'
            assert rows['ready']['can_attempt'] and rows['ready']['sources'][0]['remaining_seconds']==0
            assert rows['unknown']['status']=='unconfirmed'
            assert rows['tr']['upstream_model']=='vendor-m'
            assert 'PRIVATE' not in json.dumps(data) and 'token' not in json.dumps(data)
        assert len(calls)==1,'cooldown polling must not request upstream catalogs'
        assert client.get('/admin/api/model-routing/cooldowns',params={'model':'x'*257}).status_code==400
        assert client.get('/admin/api/model-routing/cooldowns',params={'model':'bad\nmodel'}).status_code==400
    assert sessions.path.read_bytes()==before,'reading cooldowns must not modify routing state'


def test_cached_zero_quota_and_free_model_statuses(tmp_path, monkeypatch):
    import codebuddy_proxy.cooldown_status as status
    from codebuddy_proxy.balance_cache import BalanceCache
    from codebuddy_proxy.model_mappings import ZeroBalanceModels
    app, manager, options, _, _ = fixture(tmp_path, monkeypatch)
    cache = BalanceCache()
    monkeypatch.setattr(status, 'balance_cache', cache)
    ModelRouting(tmp_path).set_auto_assign('m', True)
    ZeroBalanceModels(tmp_path).set('workbuddy-global', 'm', True)
    catalog = {'root':str(tmp_path), 'models':{'m':options}, 'at':1, 'failed':0}
    async def run():
        async def zero(): return {'remaining':0}
        async def positive(): return {'remaining':5}
        async def partial(): return {'remaining':0, 'partial':True}
        await cache.get(tmp_path, 'workbuddy', 'cold', zero)
        await cache.get(tmp_path, 'workbuddy', 'ready', zero)
        rows = {r['account_id']:r for r in (await status.model_cooldowns(manager,'m',catalog))['accounts']}
        assert rows['cold']['status'] == 'quota_exhausted' and not rows['cold']['can_attempt']
        assert rows['ready']['status'] == 'ready', 'zero-balance exemption follows provider and upstream model'
        key = (asyncio.get_running_loop(), str(tmp_path), 'workbuddy', 'cold')
        cache.entries[key]['expires'] = 0
        rows = {r['account_id']:r for r in (await status.model_cooldowns(manager,'m',catalog))['accounts']}
        assert rows['cold']['status'] == 'balance_stale' and not rows['cold']['can_attempt']
        await cache.get(tmp_path, 'workbuddy', 'cold', partial, refresh=True)
        rows = {r['account_id']:r for r in (await status.model_cooldowns(manager,'m',catalog))['accounts']}
        assert rows['cold']['can_attempt'], 'partial zero must not be treated as exhausted'
        await cache.get(tmp_path, 'workbuddy', 'cold', positive, refresh=True)
        SessionRouting(tmp_path).record('m', options[0], 'quota', True, cooldown=120)
        rows = {r['account_id']:r for r in (await status.model_cooldowns(manager,'m',catalog))['accounts']}
        assert rows['cold']['status'] == 'quota_exhausted' and not rows['cold']['can_attempt']
        SessionRouting(tmp_path).clear_quota('m', 'workbuddy', 'cold')
        rows = {r['account_id']:r for r in (await status.model_cooldowns(manager,'m',catalog))['accounts']}
        assert rows['cold']['can_attempt']
    asyncio.run(run())


def test_manual_mode_uses_process_state_and_marks_session_history_inactive(tmp_path,monkeypatch):
    app,manager,options,calls,state=fixture(tmp_path,monkeypatch)
    config=ModelRouting(tmp_path);config.set_auto_switch('m',True)
    SessionRouting(tmp_path).record('m',options[1],'quota',True,cooldown=1200)
    SessionRouting(tmp_path).set_assignment_excluded('m','workbuddy','ready',True)
    state.choose(tmp_path,'m',options[0],options)
    state.record(tmp_path,'m',options[0],options[0],options,'auth',cooldown=60)
    with TestClient(app,base_url='http://localhost',client=('127.0.0.1',1)) as client:
        client.get('/admin/api/model-routing')
        rows={a['account_id']:a for a in client.get('/admin/api/model-routing/cooldowns',params={'model':'m'}).json()['accounts']}
        assert rows['cold']['status']=='cooling' and rows['cold']['sources'][0]['reason']=='auth'
        assert rows['ready']['can_attempt'] and rows['ready']['excluded'] and not rows['ready']['exclusion_active']
        assert rows['ready']['sources'][0]['enabled'] is False
        config.set_auto_switch('m',False)
        rows={a['account_id']:a for a in client.get('/admin/api/model-routing/cooldowns',params={'model':'m'}).json()['accounts']}
        assert rows['cold']['can_attempt'] and not rows['cold']['sources'][0]['enabled']


def test_policy_cooldown_alias_probe_and_revision_are_observed_without_consuming_gate(tmp_path,monkeypatch):
    import codebuddy_proxy.cooldown_status as status
    app,manager,options,calls,state=fixture(tmp_path,monkeypatch)
    config=ModelRouting(tmp_path);config.set_auto_assign('m',True)
    runtime=PolicyRuntime();monkeypatch.setattr(status,'runtime',runtime)
    catalog={'root':str(tmp_path),'models':{'m':options},'at':1,'failed':0}
    async def run():
        key=runtime.key(tmp_path,0,options[-1],'vendor-m')
        rule=ProviderPolicies(tmp_path).read()['rules'][0]
        runtime.block(key,Failure(429,429,message='PRIVATE upstream payload'),60,rule)
        runtime.gates[key]['probe']=True
        unrelated=runtime.key(tmp_path,0,options[0],'other-model')
        runtime.block(unrelated,Failure(429,429),600,rule)
        result=await status.model_cooldowns(manager,'m',catalog)
        rows={a['account_id']:a for a in result['accounts']}
        assert rows['tr']['status']=='retrying' and rows['tr']['cooling'] and rows['tr']['probing']
        assert rows['tr']['sources'][0]['source']=='policy' and rows['tr']['sources'][0]['rule_id']=='loomy-429'
        assert rows['cold']['can_attempt'],'another model cooldown must not affect this model'
        assert runtime.gates[key]['probe'] is True and 'PRIVATE' not in json.dumps(result)
        ProviderPolicies(tmp_path).save([],0)
        rows={a['account_id']:a for a in (await status.model_cooldowns(manager,'m',catalog))['accounts']}
        assert rows['tr']['can_attempt'],'old policy revisions must not block current policy state'
    asyncio.run(run())
    assert not SessionRouting(tmp_path).path.exists(),'read-only view must not create a database'


def test_missing_catalog_is_unconfirmed_and_remote_requests_are_rejected(tmp_path,monkeypatch):
    app,manager,options,calls,state=fixture(tmp_path,monkeypatch)
    with TestClient(app,base_url='http://localhost',client=('127.0.0.1',1)) as client:
        data=client.get('/admin/api/model-routing/cooldowns',params={'model':'m'}).json()
        assert data['catalog_at'] is None and all(not a['can_attempt'] for a in data['accounts'])
        assert calls==[]
    with TestClient(app,base_url='http://localhost',client=('192.168.1.2',1)) as client:
        assert client.get('/admin/api/model-routing/cooldowns',params={'model':'m'}).status_code==403


def test_provider_circuit_is_visible_in_cooldown_details(tmp_path, monkeypatch):
    import codebuddy_proxy.cooldown_status as status
    from codebuddy_proxy.provider_health import ProviderHealth
    app, manager, options, _, _ = fixture(tmp_path, monkeypatch)
    health = ProviderHealth(clock=lambda: 1000)
    monkeypatch.setattr(status, 'provider_health', health)
    ModelRouting(tmp_path).set_auto_switch('m', True)
    for account in ('a', 'b', 'c'):
        health.record(tmp_path, 'm', 'workbuddy', account)
    catalog = {'root':str(tmp_path), 'models':{'m':options}, 'at':1, 'failed':0}
    rows = asyncio.run(status.model_cooldowns(manager, 'm', catalog))['accounts']
    workbuddy = next(row for row in rows if row['provider'] == 'workbuddy' and row['account_id'] == 'cold')
    trae = next(row for row in rows if row['provider'] == 'trae')
    assert workbuddy['cooling'] and workbuddy['sources'][0]['source'] == 'provider'
    assert trae['can_attempt']


def test_clear_quota_only_affects_selected_account_and_model(tmp_path, monkeypatch):
    app, manager, options, _, state = fixture(tmp_path, monkeypatch)
    config = ModelRouting(tmp_path)
    config.set_auto_assign('m', True)
    config.set_auto_switch('m', True)
    sessions = SessionRouting(tmp_path)
    sessions.resolve('s', 'm', options)
    sessions.record('m', options[0], 'quota', True, cooldown=600)
    sessions.record('m', options[1], 'quota_window', True, cooldown=600)
    sessions.record('other', options[0], 'quota', True, cooldown=600)
    sessions.set_assignment_excluded('m', 'workbuddy', 'cold', True)
    state.choose(tmp_path, 'm', options[0], options)
    state.record(tmp_path, 'm', options[0], options[0], options, 'quota', cooldown=600)
    target = {'model':'m', 'provider':'workbuddy', 'account_id':'cold'}
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 1)) as client:
        client.get('/admin/api/model-routing')
        assert client.post('/admin/api/model-routing/cooldowns/clear-quota', json=target).status_code == 403
        result = client.post('/admin/api/model-routing/cooldowns/clear-quota', json=target, headers={'X-Account-Manager':'1'})
        assert result.status_code == 200 and result.json()['cleared']
        rows = {a['account_id']:a for a in client.get('/admin/api/model-routing/cooldowns', params={'model':'m'}).json()['accounts']}
        assert rows['cold']['status'] == 'excluded' and not rows['cold']['cooling']
        assert rows['ready']['cooling'] and rows['ready']['sources'][0]['reason'] == 'quota_window'
    assert sessions.model_status('other')[0][0]['reason'] == 'quota'
    assert sessions.binding_counts()['m'][0]['account_id'] == 'cold'
    assert not state.model_status(tmp_path, 'm')


def test_policy_quota_clear_does_not_remove_limit_or_active_probe(tmp_path):
    runtime = PolicyRuntime()
    async def run():
        target = {'provider':'loomy', 'account_id':'a'}
        key = runtime.key(tmp_path, 1, target, 'upstream')
        runtime.block(key, Failure(429, 429), 120, {'kind':'quota'})
        assert not runtime.clear_quota(tmp_path, 1, 'loomy', 'a', 'another-model')
        runtime.gates[key]['probe'] = True
        assert not runtime.clear_quota(tmp_path, 1, 'loomy', 'a', 'upstream')
        runtime.gates[key]['probe'] = False
        assert runtime.clear_quota(tmp_path, 1, 'loomy', 'a', 'upstream')
        runtime.block(key, Failure(429, 429), 120, {'kind':'quota_window'})
        assert not runtime.clear_quota(tmp_path, 1, 'loomy', 'a', 'upstream')
    asyncio.run(run())

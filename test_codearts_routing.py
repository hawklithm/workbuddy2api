import asyncio
from types import SimpleNamespace

from fastapi.responses import JSONResponse

from codebuddy_proxy.model_mappings import ModelMappings
from codebuddy_proxy.model_routing import ModelRouting, automatic_target, list_candidates
from codebuddy_proxy.session_routing import SessionRouting


def test_codearts_mapping_catalog_and_dispatch(tmp_path, monkeypatch):
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.codearts_gateway as gateway

    class Accounts:
        async def snapshot(self):
            return {'accounts': [{'id':'c1', 'nickname':'example'}], 'active_account_id':'c1'}

    async def models(accounts, account_id, refresh=False):
        assert account_id == 'c1'
        return {'data':[{'id':'provider-model'}]}

    async def send(body, accounts, account_id):
        assert account_id == 'c1' and body['model'] == 'provider-model'
        return JSONResponse({'choices':[]})

    monkeypatch.setattr(gateway, 'models_for_account', models)
    monkeypatch.setattr(gateway, 'forward_codearts', send)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, list_accounts=lambda: []), codearts_accounts=Accounts())
    ModelMappings(tmp_path).set('codearts', 'provider-model', 'shared')
    target = {'provider':'codearts', 'account_id':'c1'}
    config = ModelRouting(tmp_path)
    config.set('shared', target)
    config.set_switch_order('shared', [target])
    assert config.read()['shared'] == target
    models, failed = asyncio.run(list_candidates(SimpleNamespace(state=SimpleNamespace()), manager))
    assert failed == 0 and automatic_target('shared', models) == target
    assert models['shared'][0]['upstream_model'] == 'provider-model'
    response = asyncio.run(proxy._dispatch_routed_attempt({'model':'provider-model'}, 'openai', {}, SimpleNamespace(), manager, target))
    assert response.status_code == 200


def test_codearts_session_quota_failover(tmp_path):
    sessions = SessionRouting(tmp_path)
    codearts = {'provider':'codearts','account_id':'c1'}
    other = {'provider':'loomy','account_id':'l1'}
    assert sessions.resolve('session','shared',[codearts,other]) == codearts
    assert sessions.resolve('session','shared',[codearts,other]) == codearts
    sessions.record('shared',codearts,'quota',True,session='session')
    assert sessions.resolve('session','shared',[codearts,other]) == other


def test_codearts_default_requires_explicit_selection_with_multiple_accounts(tmp_path):
    from codebuddy_proxy.model_routing import add_loomy_default
    class Accounts:
        async def snapshot(self):
            return {'accounts':[{'id':'one'}, {'id':'two'}], 'active_account_id':'two'}
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), codearts_accounts=Accounts())
    assert asyncio.run(add_loomy_default(manager, {}))['codearts'] == 'two'
    async def unset():
        return {'accounts':[{'id':'one'}, {'id':'two'}], 'active_account_id':None}
    manager.codearts_accounts.snapshot = unset
    assert 'codearts' not in asyncio.run(add_loomy_default(manager, {}))


def test_codearts_stream_failure_classification():
    from codebuddy_proxy.model_failover import error_outcome
    assert error_outcome({'code':'TM.00001041'}, 'codearts') == 'temporary'
    assert error_outcome({'code':'APIG.0301'}, 'codearts') == 'auth'
    assert error_outcome({'code':'STS5.0401'}, 'codearts') == 'auth'
    assert error_outcome({'code':'TM.00001041'}, 'loomy') == 'error'

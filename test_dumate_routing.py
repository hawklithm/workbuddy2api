import asyncio
from types import SimpleNamespace

from fastapi.responses import JSONResponse

from codebuddy_proxy.model_mappings import ModelMappings
from codebuddy_proxy.model_routing import ModelRouting, automatic_target, list_candidates


def test_dumate_default_uses_only_selected_or_single_account(tmp_path):
    from codebuddy_proxy.model_routing import add_loomy_default
    class Accounts:
        async def snapshot(self):
            return {'accounts': [{'id': 'one'}, {'id': 'two'}], 'active_account_id': 'two'}
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), dumate_accounts=Accounts())
    assert asyncio.run(add_loomy_default(manager, {}))['dumate'] == 'two'
    async def no_default(): return {'accounts': [{'id': 'one'}, {'id': 'two'}], 'active_account_id': None}
    manager.dumate_accounts.snapshot = no_default
    assert 'dumate' not in asyncio.run(add_loomy_default(manager, {}))


def test_dumate_session_binding_and_quota_cooldown(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting
    routing = SessionRouting(tmp_path)
    dumate = {'provider': 'dumate', 'account_id': 'd'}
    other = {'provider': 'loomy', 'account_id': 'l'}
    assert routing.resolve('session', 'm', [dumate, other]) == dumate
    assert routing.resolve('session', 'm', [dumate, other]) == dumate
    routing.record('m', dumate, 'quota', True, session='session')
    assert routing.resolve('session', 'm', [dumate, other]) == other


def test_dumate_catalog_mapping_and_dispatch(tmp_path, monkeypatch):
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.dumate_gateway as gateway

    class Accounts:
        async def snapshot(self):
            return {'accounts': [{'id': 'd1', 'nickname': 'desktop'}]}

    async def models(accounts, account_id, refresh=False):
        assert account_id == 'd1'
        return {'data': [{'id': 'vendor-model'}]}

    async def send(body, accounts, account_id):
        assert body['model'] == 'vendor-model' and account_id == 'd1'
        return JSONResponse({'choices': []})

    monkeypatch.setattr(gateway, 'models_for_account', models)
    monkeypatch.setattr(gateway, 'forward_dumate', send)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, list_accounts=lambda: []), dumate_accounts=Accounts())
    ModelMappings(tmp_path).set('dumate', 'vendor-model', 'shared')
    routing = ModelRouting(tmp_path)
    target = {'provider': 'dumate', 'account_id': 'd1'}
    routing.set('shared', target)
    routing.set_switch_order('shared', [target])
    assert routing.read()['shared'] == target
    app = SimpleNamespace(state=SimpleNamespace())
    catalogs, failed = asyncio.run(list_candidates(app, manager))
    assert failed == 0
    assert automatic_target('shared', catalogs) == target
    assert catalogs['shared'][0]['upstream_model'] == 'vendor-model'
    response = asyncio.run(proxy._dispatch_routed_attempt({'model':'vendor-model'}, 'openai', {},
                                                          SimpleNamespace(), manager, target))
    assert response.status_code == 200

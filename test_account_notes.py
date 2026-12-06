import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from codebuddy_proxy.account_notes import AccountNotes
from codebuddy_proxy.admin_api import create_admin_router


def test_notes_isolate_providers_and_survive_concurrent_updates(tmp_path):
    def save(i):
        AccountNotes(tmp_path).set('trae', str(i), f'备注 {i}')
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(save, range(12)))
    notes = AccountNotes(tmp_path)
    notes.set('workbuddy', '1', 'another provider')
    assert len(notes.list()) == 13
    notes.set('trae', '1', '')
    assert len(notes.list()) == 12
    assert next(x for x in notes.list() if x['provider'] == 'workbuddy')['note'] == 'another provider'


def test_note_api_checks_account_and_write_authorization(tmp_path, monkeypatch):
    import codebuddy_proxy.model_routing as routing
    class AsyncAccounts:
        async def snapshot(self): return {'accounts':[{'id':'shared'}]}
    class Trae:
        def snapshot(self): return {'accounts':[{'id':'shared'}]}
    manager = SimpleNamespace(_lock=threading.RLock(), trae_accounts=Trae(),
        store=SimpleNamespace(root=tmp_path, list_accounts=lambda: [{'id':'shared'}]))
    accounts = AsyncAccounts()
    monkeypatch.setattr(routing, 'get_loomy_accounts', lambda *a: accounts)
    monkeypatch.setattr(routing, 'get_dumate_accounts', lambda *a: accounts)
    monkeypatch.setattr(routing, 'get_codearts_accounts', lambda *a: accounts)
    monkeypatch.setattr(routing, 'get_qoder_accounts', lambda *a, **k: accounts)
    app = FastAPI(); app.include_router(create_admin_router(lambda: manager))
    headers = {'X-Account-Manager':'1'}
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1',1234)) as client:
        payload = {'provider':'trae','account_id':'shared','note':'家里的账号'}
        assert client.put('/admin/api/account-notes', json=payload).status_code == 403
        for provider in ('workbuddy','trae','loomy','qoder-cn','qoder-global','dumate','codearts'):
            response = client.put('/admin/api/account-notes', headers=headers, json={**payload,'provider':provider,'note':provider})
            assert response.status_code == 200
        assert len(client.get('/admin/api/account-notes').json()['notes']) == 7
        assert client.put('/admin/api/account-notes', headers=headers, json={**payload,'account_id':'missing'}).status_code == 404
        assert client.put('/admin/api/account-notes', headers=headers, json={**payload,'note':'bad\nline'}).status_code == 400
        assert client.put('/admin/api/account-notes', headers=headers, json={**payload,'note':'x'*121}).status_code == 400
        assert client.put('/admin/api/account-notes', headers=headers, json={**payload,'note':'  '}).json()['note'] == ''
        assert len(client.get('/admin/api/account-notes').json()['notes']) == 6

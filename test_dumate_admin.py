import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.account_manager import AccountManagerError


class Accounts:
    def __init__(self):
        self.calls = []

    async def snapshot(self):
        return {'accounts': [{'id': 'account', 'nickname': 'DuMate', 'profile_id': 'p1', 'cookie': 'secret'}]}

    async def list_desktop_profiles(self):
        return {'profiles': [{'profile_id': 'p1', 'nickname': 'DuMate', 'active': True,
                              'usable': True, 'linked': False, 'cookie': 'secret'}]}

    async def import_desktop(self, profile, account=None):
        self.calls.append((profile, account))
        if account == 'other':
            raise AccountManagerError('账号身份不匹配', status_code=409)
        return {'account_id': 'account', 'token': 'secret'}

    async def delete(self, account):
        self.calls.append(('delete', account))


def test_dumate_account_management_is_explicit_and_sanitized(tmp_path):
    accounts = Accounts()
    manager = SimpleNamespace(_lock=threading.Lock(), store=SimpleNamespace(root=tmp_path), dumate_accounts=accounts)
    app = FastAPI()
    app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 1234)) as client:
        listed = client.get('/admin/api/dumate/accounts')
        profiles = client.get('/admin/api/dumate/desktop-profiles')
        assert listed.json()['accounts'][0] == {'id': 'account', 'nickname': 'DuMate', 'profile_id': 'p1'}
        assert 'secret' not in profiles.text + listed.text
        assert profiles.headers['cache-control'] == 'no-store'
        assert client.post('/admin/api/dumate/import-desktop', json={'profile_id': 'p1'}).status_code == 403
        headers = {'X-Account-Manager': '1'}
        assert client.post('/admin/api/dumate/import-desktop', headers=headers, json={'profile_id': 'p1', 'cookie': 'bad'}).status_code == 400
        assert client.post('/admin/api/dumate/import-desktop', headers=headers, json={'profile_id': 'p1', 'account_id': 'other'}).status_code == 409
        linked = client.post('/admin/api/dumate/import-desktop', headers=headers, json={'profile_id': 'p1', 'account_id': 'account'})
        assert linked.json() == {'account_id': 'account'}
        assert client.delete('/admin/api/dumate/accounts/account').status_code == 403
        assert client.delete('/admin/api/dumate/accounts/account', headers=headers).json() == {'ok': True}
    assert accounts.calls == [('p1', 'other'), ('p1', 'account'), ('delete', 'account')]

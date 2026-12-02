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
        return {'accounts': [{'id': 'account', 'nickname': 'DuMate', 'profile_id': 'p1', 'cookie': 'secret',
                              'checkin': {'status': 'unknown', 'message': '尚未确认', 'token': 'secret'},
                              'credits': {'remaining': 12, 'total': 20, 'used': 8, 'partial': True,
                                          'unknown_count': 1, 'packages': [{'name': 'p', 'remaining': 12, 'token': 'secret'}], 'token': 'secret'}}],
                'settings': {'auto_checkin_enabled': False}, 'active_account_id': 'account'}

    async def list_desktop_profiles(self):
        return {'profiles': [{'profile_id': 'p1', 'nickname': 'DuMate', 'active': True,
                              'usable': True, 'linked': False, 'cookie': 'secret'}]}

    async def import_desktop(self, profile, account=None):
        self.calls.append((profile, account))
        if account == 'other':
            raise AccountManagerError('账号身份不匹配', status_code=409)
        return {'account_id': 'account', 'token': 'secret'}

    async def start_login(self, account=None):
        self.calls.append(('start_login', account))
        return {'job_id': 'job', 'cookie': 'secret'}

    async def login_job(self, job, cancel=False):
        self.calls.append(('login_job', job, cancel))
        return {'status': 'cancelled' if cancel else 'pending', 'message': 'waiting', 'cookie': 'secret'}

    async def delete(self, account):
        self.calls.append(('delete', account))

    async def set_active(self, account):
        self.calls.append(('active', account))

    async def credits(self, account):
        return (await self.snapshot())['accounts'][0]['credits']

    async def checkin_status(self, account):
        return {'status': 'unknown', 'message': '尚未确认', 'token': 'secret'}

    async def checkin(self, account):
        self.calls.append(('checkin', account))
        return {'status': 'unknown', 'message': '未能确认', 'token': 'secret'}

    async def settings(self, updates=None):
        self.calls.append(('settings', updates))
        return {**updates, 'token': 'secret'}


def test_dumate_account_management_is_explicit_and_sanitized(tmp_path):
    accounts = Accounts()
    manager = SimpleNamespace(_lock=threading.Lock(), store=SimpleNamespace(root=tmp_path), dumate_accounts=accounts)
    app = FastAPI()
    app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 1234)) as client:
        listed = client.get('/admin/api/dumate/accounts')
        profiles = client.get('/admin/api/dumate/desktop-profiles')
        row = listed.json()['accounts'][0]
        assert (row['id'], row['nickname'], row['profile_id']) == ('account', 'DuMate', 'p1')
        assert row['checkin']['status'] == 'unknown' and row['credits']['partial'] is True
        assert listed.json()['settings'] == {'auto_checkin_enabled': False}
        assert listed.json()['active_account_id'] == 'account'
        assert 'secret' not in profiles.text + listed.text
        assert profiles.headers['cache-control'] == 'no-store'
        assert client.post('/admin/api/dumate/import-desktop', json={'profile_id': 'p1'}).status_code == 403
        headers = {'X-Account-Manager': '1'}
        assert client.post('/admin/api/dumate/import-desktop', headers=headers, json={'profile_id': 'p1', 'cookie': 'bad'}).status_code == 400
        assert client.post('/admin/api/dumate/import-desktop', headers=headers, json={'profile_id': 'p1', 'account_id': 'other'}).status_code == 409
        linked = client.post('/admin/api/dumate/import-desktop', headers=headers, json={'profile_id': 'p1', 'account_id': 'account'})
        assert linked.json() == {'account_id': 'account'}
        credits = client.get('/admin/api/dumate/accounts/account/credits')
        status = client.get('/admin/api/dumate/accounts/account/checkin-status')
        assert credits.json()['unknown_count'] == 1 and status.json()['status'] == 'unknown'
        assert 'secret' not in credits.text + status.text
        assert client.post('/admin/api/dumate/accounts/account/checkin').status_code == 403
        assert client.post('/admin/api/dumate/accounts/account/checkin', headers=headers).json()['status'] == 'unknown'
        assert client.patch('/admin/api/dumate/settings', headers=headers, json={'auto_checkin_enabled': 'true'}).status_code == 400
        assert client.patch('/admin/api/dumate/settings', headers=headers, json={'auto_checkin_enabled': True}).json() == {'auto_checkin_enabled': True}
        assert client.post('/admin/api/dumate/accounts/account/active', headers=headers).json() == {'ok': True}
        assert client.delete('/admin/api/dumate/accounts/account').status_code == 403
        assert client.delete('/admin/api/dumate/accounts/account', headers=headers).json() == {'ok': True}
    assert accounts.calls == [('p1', 'other'), ('p1', 'account'), ('checkin', 'account'),
                              ('settings', {'auto_checkin_enabled': True}), ('active', 'account'), ('delete', 'account')]


def test_dumate_browser_login_requires_write_header_and_filters_secrets(tmp_path):
    accounts = Accounts()
    manager = SimpleNamespace(_lock=threading.Lock(), store=SimpleNamespace(root=tmp_path), dumate_accounts=accounts)
    app = FastAPI()
    app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 1234)) as client:
        path = '/admin/api/dumate/logins'
        assert client.post(path, json={}).status_code == 403
        headers = {'X-Account-Manager':'1'}
        assert client.post(path, headers=headers, json={'cookie':'x'}).status_code == 400
        started = client.post(path, headers=headers, json={'account_id':'account'})
        assert started.status_code == 202 and started.json() == {'job_id':'job'}
        assert client.post(path + '/job/poll').status_code == 403
        assert client.post(path + '/job/poll', headers=headers).json() == {'status':'pending', 'message':'waiting'}
        assert client.delete(path + '/job').status_code == 403
        assert client.delete(path + '/job', headers=headers).json() == {'status':'cancelled', 'message':'waiting'}
    assert accounts.calls == [('start_login', 'account'), ('login_job', 'job', False), ('login_job', 'job', True)]

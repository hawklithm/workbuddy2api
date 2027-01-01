import threading
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.account_manager import AccountManagerError


class Accounts:
    def __init__(self): self.calls = []
    async def snapshot(self):
        return {'accounts':[{'id':'account', 'nickname':'CodeArts', 'station':'international', 'token':'private',
                             'checkin':{'status':'unknown','claimable':False,'token':'private'}},
                            {'id':'legacy', 'nickname':'Legacy', 'token':'private',
                             'checkin':{'status':'unknown','claimable':False,'token':'private'}}],
                'settings':{'auto_checkin_enabled':False}, 'active_account_id':'account'}
    async def list_desktop_profiles(self):
        return {'profiles':[{'profile_id':'p1','nickname':'CodeArts','usable':True,'linked':False,'station':'international','token':'private'},
                            {'profile_id':'p2','nickname':'Legacy','usable':True,'linked':False,'token':'private'}]}
    async def start_login(self, account=None, station=None):
        self.calls.append(('login', account, station))
        return {'job_id':'job1', 'authorization_url':'https://auth.huaweicloud.com/authui/login?site=intl&locale=en-us&service=https%3A%2F%2Fcodearts.ap-southeast-1.huaweicloud.com%2Fportal%2Fauthorize', 'expires_in':600, 'token':'private'}
    async def import_desktop(self, profile, account=None):
        self.calls.append(('import', profile, account))
        if account == 'other': raise AccountManagerError('账号身份不匹配', status_code=409)
        return {'account_id':'account','token':'private'}
    async def delete(self, account): self.calls.append(('delete',account))
    async def set_active(self, account): self.calls.append(('active',account))
    async def checkin_status(self, account): return {'status':'unchecked','claimable':True,'token':'private'}
    async def checkin(self, account):
        self.calls.append(('checkin',account)); return {'status':'unknown','message':'尚未确认','token':'private'}
    async def settings(self, updates=None):
        self.calls.append(('settings',updates)); return {**updates,'token':'private'}


def test_codearts_management_requires_writes_and_masks_credentials(tmp_path, monkeypatch):
    import codebuddy_proxy.codearts_gateway as gateway
    accounts = Accounts()
    manager = SimpleNamespace(_lock=threading.RLock(), store=SimpleNamespace(root=tmp_path), codearts_accounts=accounts)
    async def models(*args, **kwargs): return {'data':[{'id':'m'}], 'source':'live'}
    async def credits(*args, **kwargs):
        return {'remaining':None, 'packages':[], 'partial':True, 'token':'private'}
    monkeypatch.setattr(gateway, 'models_for_account', models)
    monkeypatch.setattr(gateway, 'credits_for_account', credits)
    app = FastAPI(); app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1',1234)) as client:
        headers = {'X-Account-Manager':'1'}
        listed = client.get('/admin/api/codearts/accounts')
        profiles = client.get('/admin/api/codearts/desktop-profiles')
        assert 'private' not in listed.text + profiles.text
        assert listed.json()['settings'] == {'auto_checkin_enabled':False}
        accounts_by_id = {item['id']: item for item in listed.json()['accounts']}
        assert accounts_by_id['account']['station'] == 'international'
        assert accounts_by_id['legacy']['station'] == 'mainland'
        profiles_by_id = {item['profile_id']: item for item in profiles.json()['profiles']}
        assert profiles_by_id['p1']['station'] == 'international'
        assert profiles_by_id['p2']['station'] == 'mainland'
        assert client.post('/admin/api/codearts/import-desktop', json={'profile_id':'p1'}).status_code == 403
        assert client.post('/admin/api/codearts/import-desktop', headers=headers, json={'profile_id':'p1','token':'bad'}).status_code == 400
        assert client.post('/admin/api/codearts/import-desktop', headers=headers, json={'profile_id':'p1','account_id':'other'}).status_code == 409
        assert client.post('/admin/api/codearts/import-desktop', headers=headers, json={'profile_id':'p1'}).json() == {'account_id':'account'}
        assert client.get('/admin/api/codearts/accounts/account/models').json()['data'] == [{'id':'m'}]
        credits = client.get('/admin/api/codearts/accounts/account/credits')
        assert credits.json() == {'remaining':None,'partial':True,'packages':[]}
        async def upstream_error(*args, **kwargs): raise HTTPException(503, 'CodeArts 暂不可用')
        monkeypatch.setattr(gateway, 'credits_for_account', upstream_error)
        failed = client.get('/admin/api/codearts/accounts/account/credits')
        assert failed.status_code == 503 and failed.json()['detail'] == 'CodeArts 暂不可用'
        status = client.get('/admin/api/codearts/accounts/account/checkin-status')
        assert status.json() == {'status':'unchecked','claimable':True}
        assert client.post('/admin/api/codearts/accounts/account/checkin').status_code == 403
        assert client.post('/admin/api/codearts/accounts/account/checkin', headers=headers).json()['status'] == 'unknown'
        assert client.patch('/admin/api/codearts/settings', headers=headers, json={'auto_checkin_enabled':'true'}).status_code == 400
        assert client.patch('/admin/api/codearts/settings', headers=headers, json={'auto_checkin_enabled':True}).json() == {'auto_checkin_enabled':True}
        assert client.post('/admin/api/codearts/accounts/account/active', headers=headers).json() == {'ok':True}
        assert client.delete('/admin/api/codearts/accounts/account').status_code == 403
        assert client.delete('/admin/api/codearts/accounts/account', headers=headers).json() == {'ok':True}
    assert accounts.calls == [('import','p1','other'),('import','p1',None),('checkin','account'),
                              ('settings',{'auto_checkin_enabled':True}),('active','account'),('delete','account')]


def test_codearts_station_login_validation_and_token_quota(tmp_path, monkeypatch):
    import codebuddy_proxy.codearts_gateway as gateway
    accounts = Accounts()
    manager = SimpleNamespace(_lock=threading.RLock(), store=SimpleNamespace(root=tmp_path), codearts_accounts=accounts)
    async def credits(*args, **kwargs):
        return {
            'remaining': 987654321, 'total': 1000000000, 'used': 12345679,
            'unknown_count': 2, 'checked_at': 1767000000, 'partial': False,
            'status': 'ok', 'unit': 'tokens', 'plan': 'Free', 'start_date': '2026-12-01',
            'end_date': '2026-12-31T23:59:59Z',
            'packages': [{'name': 'Free tokens', 'remaining': 987654321, 'total': 1000000000,
                          'used': 12345679, 'status': 'active', 'unit': 'tokens',
                          'expires_at': '2026-12-31', 'expire_at': 1767200000, 'expired': False}],
        }
    monkeypatch.setattr(gateway, 'credits_for_account', credits)
    app = FastAPI(); app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1',1234)) as client:
        headers = {'X-Account-Manager':'1'}
        assert client.post('/admin/api/codearts/logins', json={}).status_code == 403
        for invalid in ({'station':'mars'}, {'station':''}, {'station':'International'}, {'station':1}, {'station':None}, {'station':'international','extra':1}):
            assert client.post('/admin/api/codearts/logins', headers=headers, json=invalid).status_code == 400
        assert client.post('/admin/api/codearts/logins', headers=headers, json={}).json() == {
            'job_id': 'job1',
            'authorization_url': 'https://auth.huaweicloud.com/authui/login?site=intl&locale=en-us&service=https%3A%2F%2Fcodearts.ap-southeast-1.huaweicloud.com%2Fportal%2Fauthorize',
            'expires_in': 600,
        }
        assert client.post('/admin/api/codearts/logins', headers=headers, json={'station':'international'}).status_code == 202
        assert client.post('/admin/api/codearts/logins', headers=headers, json={'account_id':'account'}).status_code == 202
        assert client.post('/admin/api/codearts/logins', headers=headers, json={'account_id':'account','station':'mainland'}).status_code == 202
        assert accounts.calls == [('login',None,None),('login',None,'international'),('login','account',None),('login','account','mainland')]
        quota = client.get('/admin/api/codearts/accounts/account/credits')
        assert quota.status_code == 200
        assert quota.json() == {
            'remaining': 987654321, 'total': 1000000000, 'used': 12345679,
            'unknown_count': 2, 'checked_at': 1767000000, 'partial': False,
            'status': 'ok', 'unit': 'tokens', 'plan': 'Free', 'start_date': '2026-12-01',
            'end_date': '2026-12-31T23:59:59Z',
            'packages': [{'name': 'Free tokens', 'remaining': 987654321, 'total': 1000000000,
                          'used': 12345679, 'status': 'active', 'unit': 'tokens',
                          'expires_at': '2026-12-31', 'expire_at': 1767200000, 'expired': False}],
        }
        async def unsupported_status(account):
            return {'status':'unsupported', 'claimable':False, 'message':'Check-in is unavailable in this region', 'token':'private'}
        accounts.checkin_status = unsupported_status
        result = client.get('/admin/api/codearts/accounts/account/checkin-status')
        assert result.json() == {'status':'unsupported', 'claimable':False, 'message':'Check-in is unavailable in this region'}
        assert 'private' not in result.text

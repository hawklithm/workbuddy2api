import threading
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.account_manager import AccountManagerError


class Accounts:
    def __init__(self): self.calls = []
    async def snapshot(self):
        return {'accounts':[{'id':'account', 'nickname':'CodeArts', 'token':'private',
                             'checkin':{'status':'unknown','claimable':False,'token':'private'}}],
                'settings':{'auto_checkin_enabled':False}, 'active_account_id':'account'}
    async def list_desktop_profiles(self):
        return {'profiles':[{'profile_id':'p1','nickname':'CodeArts','usable':True,'linked':False,'token':'private'}]}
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

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from codebuddy_proxy import loomy_protocol as protocol
from codebuddy_proxy.loomy_device_evidence import LoomyDeviceEvidence


class Accounts:
    def __init__(self):
        self.items={'a':{'id':'a','uid':'u1','session':'model-a','website_cookie':'cookie-a'},
                    'b':{'id':'b','uid':'u2','session':'model-b','website_cookie':'cookie-b'}}
    async def get(self, account_id):
        return dict(self.items[account_id])


def test_authorized_material_is_account_bound_ephemeral_and_completed(monkeypatch):
    accounts=Accounts(); evidence=LoomyDeviceEvidence(accounts); calls=[]
    rid='r'*43; ticket='t'*43; completion='c'*43
    async def workspace(client,path,body=None,*,token=None):
        calls.append((path,body))
        if path=='device-evidence/requests':
            assert body['codeChallengeMethod']=='S256' and len(body['codeChallenge'])==43
            return {'requestId':rid,'openUrl':f'https://loomy.xunfei.cn/auth/desktop/device-evidence?request_id={rid}#launch_ticket={ticket}','expiresIn':299}
        if path=='device-evidence/result':
            return {'state':'delivered','deviceToken':'private-device-token','completionToken':completion,'consentVersion':'tencent-h5-20261125-v2','sdkVersion':'2.10.0-201000-700609B5173DE3D4-20261125143138','remainingMs':60000}
        if path=='device-evidence/complete': return {}
        raise AssertionError(path)
    monkeypatch.setattr(protocol,'workspace',workspace)
    async def run():
        started=await evidence.start('a'); assert started['status']=='pending'
        assert 'private-device-token' not in str(started)
        assert await evidence.poll('a')=={'status':'ready'}
        assert evidence.headers(accounts.items['a'])['X-Loomy-Device-Token']=='private-device-token'
        assert evidence.headers(accounts.items['b'])=={}
        assert calls[-1][0]=='device-evidence/complete'
        accounts.items['a']['website_cookie']='new-cookie'
        assert evidence.headers(accounts.items['a'])=={}
        await evidence.close()
    asyncio.run(run())


def test_untrusted_evidence_url_and_invalid_material_are_rejected(monkeypatch):
    accounts=Accounts(); evidence=LoomyDeviceEvidence(accounts); rid='r'*43
    async def bad_url(client,path,body=None,*,token=None):
        return {'requestId':rid,'openUrl':f'https://evil.example/auth/desktop/device-evidence?request_id={rid}#launch_ticket={"t"*43}','expiresIn':299}
    monkeypatch.setattr(protocol,'workspace',bad_url)
    async def run():
        with pytest.raises(Exception): await evidence.start('a')
        assert not evidence.jobs and not evidence.headers(accounts.items['a'])
    asyncio.run(run())


def test_empty_delivered_device_token_is_not_cached(monkeypatch):
    accounts = Accounts(); evidence = LoomyDeviceEvidence(accounts); rid = 'r' * 43; calls = []
    async def workspace(client, path, body=None, *, token=None):
        calls.append(path)
        if path == 'device-evidence/requests':
            return {'requestId': rid, 'openUrl': f'https://loomy.xunfei.cn/auth/desktop/device-evidence?request_id={rid}#launch_ticket={"t"*43}', 'expiresIn': 299}
        if path == 'device-evidence/result':
            return {'state':'delivered', 'deviceToken':'', 'completionToken':'c'*43,
                    'consentVersion':'tencent-h5-20261125-v2',
                    'sdkVersion':'2.10.0-201000-700609B5173DE3D4-20261125143138', 'remainingMs':60000}
        if path == 'device-evidence/cancel': return {}
        raise AssertionError(path)
    monkeypatch.setattr(protocol, 'workspace', workspace)
    async def run():
        await evidence.start('a')
        with pytest.raises(Exception, match='设备资料失败'):
            await evidence.poll('a')
        assert not evidence.cache and not evidence.jobs
        assert evidence.headers(accounts.items['a']) == {}
        assert 'device-evidence/complete' not in calls and calls[-1] == 'device-evidence/cancel'
    asyncio.run(run())


def test_evidence_cancel_and_expired_cache(monkeypatch):
    accounts=Accounts(); evidence=LoomyDeviceEvidence(accounts); rid='r'*43; calls=[]
    async def workspace(client,path,body=None,*,token=None):
        calls.append(path)
        if path=='device-evidence/requests': return {'requestId':rid,'openUrl':f'https://loomy.xunfei.cn/auth/desktop/device-evidence?request_id={rid}#launch_ticket={"t"*43}','expiresIn':299}
        if path=='device-evidence/result': return {'state':'waiting'}
        if path=='device-evidence/cancel': return {}
        raise AssertionError(path)
    monkeypatch.setattr(protocol,'workspace',workspace)
    async def run():
        await evidence.start('a'); assert await evidence.poll('a')=={'status':'pending'}
        await evidence.cancel('a'); assert calls[-1]=='device-evidence/cancel' and not evidence.jobs
        evidence.cache['a']={'token':'secret','identity':__import__('hashlib').sha256(b'cookie-a').digest(),'mono':time.monotonic()-3,'wall':time.time()-3,'lifetime':2}
        assert evidence.headers(accounts.items['a'])=={}
    asyncio.run(run())


def test_workspace_sends_evidence_only_to_daily_grant():
    captured=[]
    def handle(req):
        captured.append(req)
        return httpx.Response(200,json={'success':True,'data':{}})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
            headers={'X-Loomy-Device-Token':'private','X-Loomy-Risk-Authorized':'true'}
            await protocol.workspace(c,'points/daily-check-in',{},evidence=headers)
            await protocol.workspace(c,'auth/points-summary',evidence=headers)
        assert captured[0].headers['x-loomy-device-token']=='private'
        assert 'x-loomy-device-token' not in captured[1].headers
    asyncio.run(run())


def test_evidence_rejects_account_change_before_delivery(monkeypatch):
    accounts=Accounts(); evidence=LoomyDeviceEvidence(accounts); rid='r'*43; calls=[]
    async def workspace(client,path,body=None,*,token=None):
        calls.append(path)
        if path=='device-evidence/requests': return {'requestId':rid,'openUrl':f'https://loomy.xunfei.cn/auth/desktop/device-evidence?request_id={rid}#launch_ticket={"t"*43}','expiresIn':299}
        if path=='device-evidence/result':
            accounts.items['a']['website_cookie']='different-cookie'
            return {'state':'delivered','deviceToken':'private','completionToken':'c'*43,'consentVersion':'tencent-h5-20261125-v2','sdkVersion':'2.10.0-201000-700609B5173DE3D4-20261125143138','remainingMs':60000}
        if path=='device-evidence/cancel': return {}
        raise AssertionError(path)
    monkeypatch.setattr(protocol,'workspace',workspace)
    async def run():
        await evidence.start('a')
        assert await evidence.poll('a')=={'status':'expired'}
        assert not evidence.cache and calls[-1]=='device-evidence/cancel'
    asyncio.run(run())


def test_legacy_device_request_recommends_v2_login(monkeypatch):
    accounts=Accounts(); del accounts.items['a']['website_cookie']; evidence=LoomyDeviceEvidence(accounts)
    async def workspace(client,path,body=None,*,token=None):
        raise protocol.LoomyError('rejected',400,'INVALID_REQUEST')
    monkeypatch.setattr(protocol,'workspace',workspace)
    async def run():
        from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
        with pytest.raises(AccountManagerError) as exc: await evidence.start('a')
        assert exc.value.status_code==409 and '重新登录' in exc.value.message
    asyncio.run(run())


def test_device_evidence_admin_routes_require_write_guard(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from threading import RLock
    from codebuddy_proxy.admin_api import create_admin_router
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path),_lock=RLock())
    app=FastAPI(); app.include_router(create_admin_router(lambda:manager))
    with TestClient(app,client=('127.0.0.1',12345),base_url='http://localhost') as c:
        for method,path in [('POST','/admin/api/loomy/accounts/a/device-evidence'),('POST','/admin/api/loomy/accounts/a/device-evidence/poll'),('DELETE','/admin/api/loomy/accounts/a/device-evidence')]:
            assert c.request(method,path).status_code==403


def test_reused_expired_device_token_does_not_gain_new_lifetime(monkeypatch):
    accounts=Accounts(); evidence=LoomyDeviceEvidence(accounts); rid='r'*43
    async def workspace(client,path,body=None,*,token=None):
        if path=='device-evidence/requests': return {'requestId':rid,'openUrl':f'https://loomy.xunfei.cn/auth/desktop/device-evidence?request_id={rid}#launch_ticket={"t"*43}','expiresIn':299}
        if path=='device-evidence/result': return {'state':'delivered','deviceToken':'reused','completionToken':'c'*43,'consentVersion':'tencent-h5-20261125-v2','sdkVersion':'2.10.0-201000-700609B5173DE3D4-20261125143138','remainingMs':60000}
        return {}
    monkeypatch.setattr(protocol,'workspace',workspace)
    async def run():
        import hashlib
        evidence.ages[hashlib.sha256(b'reused').digest()]=(time.monotonic()-1,time.time())
        await evidence.start('a')
        with pytest.raises(Exception): await evidence.poll('a')
        assert not evidence.headers(accounts.items['a'])
    asyncio.run(run())


def test_silent_refresh_reuses_account_consent_and_singleflight(monkeypatch):
    from codebuddy_proxy import loomy_evidence_browser
    accounts=Accounts(); evidence=LoomyDeviceEvidence(accounts); rid='r'*43; calls=[]
    class Browser:
        sandboxed = False
        async def open(self,url,*,sandbox=None): calls.append(('browser_open',sandbox))
        async def close(self): calls.append('browser_close')
    monkeypatch.setattr(loomy_evidence_browser,'EvidenceBrowser',Browser)
    async def workspace(client,path,body=None,*,token=None):
        calls.append(path)
        if path=='device-evidence/requests':
            assert body.get('silent') is True
            return {'requestId':rid,'openUrl':f'https://loomy.xunfei.cn/auth/desktop/device-evidence?request_id={rid}#launch_ticket={"t"*43}','expiresIn':299}
        if path=='device-evidence/result': return {'state':'delivered','deviceToken':'private','completionToken':'c'*43,'consentVersion':'tencent-h5-20261125-v2','sdkVersion':'2.10.0-201000-700609B5173DE3D4-20261125143138','remainingMs':60000}
        if path=='device-evidence/complete': return {}
        raise AssertionError(path)
    monkeypatch.setattr(protocol,'workspace',workspace)
    async def run():
        account=accounts.items['a']; evidence.note(account); evidence.note(account)
        headers=await evidence.for_grant(account)
        assert headers['X-Loomy-Device-Token']=='private'
        assert calls.count('device-evidence/requests')==1 and calls.count('browser_close')==1
        assert evidence.headers(accounts.items['b'])=={}
        await evidence.close()
    asyncio.run(run())


def test_silent_consent_denial_backs_off_and_never_opens_browser(monkeypatch):
    from codebuddy_proxy import loomy_evidence_browser
    accounts=Accounts(); evidence=LoomyDeviceEvidence(accounts); opened=[]
    class Browser:
        async def open(self,url): opened.append(True)
        async def close(self): pass
    monkeypatch.setattr(loomy_evidence_browser,'EvidenceBrowser',Browser)
    async def workspace(client,path,body=None,*,token=None):
        raise protocol.LoomyError('consent required',403,'DEVICE_EVIDENCE_CONSENT_REQUIRED')
    monkeypatch.setattr(protocol,'workspace',workspace)
    async def run():
        account=accounts.items['a']; await evidence.for_grant(account)
        assert not opened and evidence.retry_at['a'] > time.monotonic()+1700
        evidence.note(account); assert 'a' not in evidence.refresh_tasks
        await evidence.close()
    asyncio.run(run())


def test_silent_browser_url_allowlist():
    from codebuddy_proxy.loomy_evidence_browser import _allowed
    assert _allowed('https://loomy.xunfei.cn/auth/desktop/device-evidence','Document')
    assert _allowed('https://gatherer.m.qq.com/report','XHR')
    assert not _allowed('https://gatherer.m.qq.com/','Document')
    assert not _allowed('https://loomy.xunfei.cn.evil.test/','Document')
    assert not _allowed('https://loomy.xunfei.cn:invalid/','Document')

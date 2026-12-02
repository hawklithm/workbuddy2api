import asyncio
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlsplit

import pytest
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import codearts_oauth as oauth
from codebuddy_proxy.codearts_accounts import CodeArtsAccounts


def test_login_callback_and_independent_refresh(tmp_path, monkeypatch):
    calls = []
    async def exchange(code, verifier, private, port, refresh_token=None):
        calls.append((code, refresh_token))
        return {'accessKey': 'AK-secret', 'secretKey': 'SK-secret', 'securitytoken': 'STS-secret',
                'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                'refresh_token': 'refresh-secret', 'verifier': verifier, 'private': private}
    async def identify(credentials):
        return 'domain', 'user', 'Name'
    monkeypatch.setattr(oauth, 'exchange', exchange)
    monkeypatch.setattr(oauth, 'identify', identify)
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        assert len(flow.verifier) == 128
        async def request(target, host=None):
            reader, writer = await asyncio.open_connection('127.0.0.1', flow.port)
            writer.write(f'GET {target} HTTP/1.1\r\nHost: {host or f"127.0.0.1:{flow.port}"}\r\n\r\n'.encode())
            await writer.drain()
            result = await reader.read()
            writer.close()
            await writer.wait_closed()
            return result
        assert b'400 Bad' in await request('/oauth/callback?code=bad', 'evil.example')
        assert b'400 Bad' in await request('/oauth/callback?secret=a&redirect=https%3A%2F%2Fevil.example')
        assert b'200 OK' in await request('/oauth/callback?code=good')
        await flow.task
        result = await manager.login_job(job['job_id'])
        assert result['status'] == 'success'
        account_id = result['account_id']
        assert (await manager.credentials(account_id))['accessKey'] == 'AK-secret'
        assert 'secret' not in json.dumps(await manager.snapshot()).lower()
        record = oauth.SecretStore(tmp_path).read(account_id)
        record['expires_at'] = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
        oauth.SecretStore(tmp_path).write(account_id, record)
        assert (await manager.credentials(account_id))['domain_id'] == 'domain'
        assert calls == [('good', None), (None, 'refresh-secret')]
        assert b'refresh-secret' not in oauth.SecretStore(tmp_path)._path(account_id).read_bytes()
        await manager.close()
    asyncio.run(run())


def test_ambiguous_refresh_requires_relogin(tmp_path, monkeypatch):
    async def fail(*args, **kwargs):
        raise AccountManagerError('network error', status_code=502)
    monkeypatch.setattr(oauth, 'exchange', fail)
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        with pytest.raises(AccountManagerError, match='network error'):
            await manager.credentials(account_id)
        with pytest.raises(AccountManagerError, match='续期结果未确认'):
            await manager.credentials(account_id)
        await manager.close()
    asyncio.run(run())

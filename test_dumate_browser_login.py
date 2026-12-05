import asyncio
import json
import sys
from pathlib import Path

import pytest
import websockets

from codebuddy_proxy import dumate_browser_login as browser


def test_cloud_cookies_limit_domains():
    cookies = [{'name':'bce-sessionid','value':'s','domain':'.bce.baidu.com'},
               {'name':'x','value':'secret','domain':'evil.bce.baidu.com'},
               {'name':'x','value':'secret','domain':'bce.baidu.com.evil.example'},
               {'name':'bce-user-info','value':'c','domain':'console.bce.baidu.com'}]
    assert [c['name'] for c in browser._cloud_cookies(cookies)] == ['bce-sessionid','bce-user-info']


def test_browser_job_saves_only_cloud_cookies_and_closes(tmp_path, monkeypatch):
    class Accounts:
        received = None
        logger = None
        async def get(self, account_id): return {'id':account_id}
        async def browser_login_device(self, account_id): return 'login-device'
        async def import_browser_cookies(self, cookies, account_id, device_id):
            self.received = (cookies, account_id, device_id)
            return {'account_id':'id1'}
    class Process:
        returncode = None
        def poll(self): return self.returncode
        def wait(self, timeout=None): self.returncode = 0
        def terminate(self): self.returncode = 0
        def kill(self): self.returncode = 0
    class Socket:
        sent = []
        async def send(self, value): self.sent.append(json.loads(value))
        async def recv(self):
            return json.dumps({'id':1, 'result':{'cookies':[{'name':'bce-sessionid','value':'private','domain':'.bce.baidu.com'}, {'name':'bce-user-info','value':'private','domain':'console.bce.baidu.com'}, {'name':'notcloud','value':'private','domain':'evil.example'}]}})
        async def close(self): pass
    socket = Socket()
    async def connect(*args, **kwargs): return socket
    def spawn(args, **kwargs):
        folder = Path(next(v.split('=',1)[1] for v in args if v.startswith('--user-data-dir=')))
        (folder / 'DevToolsActivePort').write_text('12345\n/devtools/browser/test-id\n')
        return Process()
    monkeypatch.setattr(browser, '_browser_executable', lambda:'browser')
    monkeypatch.setattr(browser.subprocess, 'Popen', spawn)
    monkeypatch.setattr(websockets, 'connect', connect)
    monkeypatch.setattr(browser.tempfile, 'mkdtemp', lambda **kwargs: str(tmp_path / 'dumate-login-test'))
    (tmp_path / 'dumate-login-test').mkdir()
    monkeypatch.setattr(browser.tempfile, 'gettempdir', lambda: str(tmp_path))
    async def run():
        accounts=Accounts(); jobs=browser.DumateBrowserJobs(accounts)
        job=await jobs.start('existing'); await jobs.jobs[job['job_id']]['task']
        result=await jobs.poll(job['job_id'])
        assert result['status']=='success' and result['account_id']=='id1'
        assert [c['name'] for c in accounts.received[0]]==['bce-sessionid','bce-user-info']
        assert accounts.received[1:] == ('existing','login-device') and 'private' not in json.dumps(result)
        assert socket.sent[-1]['method']=='Browser.close'
        assert not (tmp_path / 'dumate-login-test').exists()
        await jobs.close()
    policy = asyncio.get_event_loop_policy()
    try:
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        asyncio.run(run())
    finally:
        asyncio.set_event_loop_policy(policy)


def test_cancel_before_task_starts_is_terminal(monkeypatch):
    class Accounts: pass
    monkeypatch.setattr(browser, '_browser_executable', lambda:'browser')
    async def run():
        jobs=browser.DumateBrowserJobs(Accounts()); job=await jobs.start()
        assert (await jobs.poll(job['job_id'], cancel=True))['status']=='cancelled'
        await jobs.close()
    asyncio.run(run())

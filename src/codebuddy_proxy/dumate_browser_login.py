"""Local isolated browser login for DuMate; no desktop profile is modified."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

LOGIN_URL = 'https://login.bce.baidu.com/?from=oa_dumate&redirect=https%3A%2F%2Fconsole.bce.baidu.com%2F'


def _browser_executable():
    candidates = []
    if os.name == 'nt':
        for root in (os.environ.get('PROGRAMFILES'), os.environ.get('PROGRAMFILES(X86)'), os.environ.get('LOCALAPPDATA')):
            if root:
                candidates.extend([Path(root) / 'Google/Chrome/Application/chrome.exe',
                                   Path(root) / 'Microsoft/Edge/Application/msedge.exe'])
    elif os.sys.platform == 'darwin':
        candidates.extend([Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'),
                           Path('/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge')])
    else:
        candidates.extend(Path(p) for name in ('google-chrome', 'chromium', 'chromium-browser', 'microsoft-edge')
                          if (p := shutil.which(name)))
    return next((str(p) for p in candidates if p.is_file()), None)


def _cloud_cookies(cookies):
    """Keep only cookies which can be sent to the official cloud host."""
    selected = []
    for cookie in cookies:
        if not isinstance(cookie, dict) or cookie.get('name') not in ('bce-sessionid', 'bce-user-info'):
            continue
        domain = str(cookie.get('domain') or '').lstrip('.').lower()
        if domain not in ('baidu.com', 'bce.baidu.com', 'console.bce.baidu.com'):
            continue
        if not isinstance(cookie.get('name'), str) or not isinstance(cookie.get('value'), str):
            continue
        selected.append(cookie)
    return selected


class DumateBrowserJobs:
    def __init__(self, accounts):
        self.accounts = accounts
        self.jobs = {}

    async def start(self, account_id=None):
        if account_id:
            await self.accounts.get(account_id)
        if any(job['status'] == 'pending' for job in self.jobs.values()):
            raise AccountManagerError('已有 DuMate 浏览器登录正在进行，请先完成或取消', status_code=409)
        executable = _browser_executable()
        if not executable:
            raise AccountManagerError('未找到 Chrome、Edge 或 Chromium 浏览器', status_code=503)
        try:
            import websockets  # noqa: F401
        except ImportError:
            raise AccountManagerError('DuMate 浏览器登录组件未安装，请更新代理依赖', status_code=503) from None
        ident = uuid.uuid4().hex
        job = {'status': 'pending', 'message': '', 'account_id': None, 'task': None}
        self.jobs = {k: v for k, v in self.jobs.items() if v['status'] == 'pending'}
        self.jobs[ident] = job
        job['task'] = asyncio.create_task(self._run(job, executable, account_id))
        return {'job_id': ident, 'expires_in': 300}

    async def poll(self, job_id, cancel=False):
        job = self.jobs.get(job_id)
        if job is None:
            raise AccountManagerError('DuMate 登录任务不存在或已过期', status_code=404)
        if cancel and job['status'] == 'pending':
            job['task'].cancel()
            try:
                await job['task']
            except asyncio.CancelledError:
                pass
            if job['status'] == 'pending':
                job.update(status='cancelled', message='登录已取消')
        return {key: job[key] for key in ('status', 'message', 'account_id')}

    async def close(self):
        for job in list(self.jobs.values()):
            if job['status'] == 'pending':
                job['task'].cancel()
        await asyncio.gather(*(job['task'] for job in self.jobs.values() if job['task']), return_exceptions=True)
        self.jobs.clear()

    async def _run(self, job, executable, account_id):
        import websockets
        try:
            directory = Path(tempfile.mkdtemp(prefix='dumate-login-')).resolve()
            temp_root = Path(tempfile.gettempdir()).resolve()
        except OSError:
            job.update(status='error', message='无法创建 DuMate 登录临时目录')
            return
        if directory.parent != temp_root or not directory.name.startswith('dumate-login-'):
            job.update(status='error', message='DuMate 临时目录无效')
            return
        process = socket = None
        try:
            device_id = await self.accounts.browser_login_device(account_id)
            process = subprocess.Popen([
                executable, '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
                f'--user-data-dir={directory}', '--no-first-run', '--no-default-browser-check',
                '--new-window', LOGIN_URL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 300
            port_file = directory / 'DevToolsActivePort'
            while not port_file.is_file():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError('浏览器未能启动')
                await asyncio.sleep(.25)
            parts = port_file.read_text(encoding='utf-8').splitlines()
            if len(parts) < 2 or not parts[0].isdigit() or not parts[1].startswith('/devtools/browser/'):
                raise RuntimeError('浏览器登录通道无效')
            port = int(parts[0])
            if not 0 < port < 65536 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-/' for c in parts[1]):
                raise RuntimeError('浏览器登录通道无效')
            socket = await websockets.connect(f'ws://127.0.0.1:{port}{parts[1]}', max_size=2**20, open_timeout=5)
            counter = 0
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError('登录浏览器已关闭')
                counter += 1
                await socket.send(json.dumps({'id':counter,'method':'Storage.getCookies'}))
                while True:
                    reply = json.loads(await asyncio.wait_for(socket.recv(), 10))
                    if reply.get('id') == counter:
                        break
                cookies = _cloud_cookies(reply.get('result', {}).get('cookies', []))
                if {'bce-sessionid', 'bce-user-info'} <= {c['name'] for c in cookies}:
                    try:
                        result = await self.accounts.import_browser_cookies(cookies, account_id, device_id)
                    except AccountManagerError as exc:
                        from codebuddy_proxy.dumate_accounts import BrowserLoginPending
                        # Cookies can appear before the cloud identity endpoint is ready.
                        if isinstance(exc, BrowserLoginPending) or getattr(exc, 'status_code', None) in (401, 502, 503):
                            await asyncio.sleep(3)
                            continue
                        raise
                    job.update(status='success', message='登录成功', account_id=result['account_id'])
                    return
                await asyncio.sleep(2)
            raise RuntimeError('DuMate 登录已超时，请重新发起')
        except asyncio.CancelledError:
            job.update(status='cancelled', message='登录已取消')
            raise
        except AccountManagerError as exc:
            job.update(status='error', message=getattr(exc, 'message', 'DuMate 登录失败'))
        except Exception as exc:
            if self.accounts.logger:
                self.accounts.logger('dumate_browser_login_error', error_type=type(exc).__name__)
            job.update(status='error', message='DuMate 浏览器登录失败或超时，请检查代理日志后重试')
        finally:
            if socket is not None:
                try:
                    await socket.send(json.dumps({'id': 2147483647, 'method': 'Browser.close'}))
                    await socket.close()
                except Exception:
                    pass
            if process is not None and process.poll() is None:
                try:
                    await asyncio.to_thread(process.wait, 3)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        await asyncio.to_thread(process.wait, 3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        await asyncio.to_thread(process.wait)
            try:
                shutil.rmtree(directory)
            except OSError:
                if self.accounts.logger:
                    self.accounts.logger('dumate_browser_cleanup_error', directory=str(directory))

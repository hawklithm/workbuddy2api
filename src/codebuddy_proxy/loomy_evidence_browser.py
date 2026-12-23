"""Short-lived isolated Chromium page for Loomy's consented silent collection."""
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from codebuddy_proxy import loomy_sandbox_browser as sandbox_browser

_ALLOWED = {'loomy.xunfei.cn', 'browsertdidticket.m.qq.com', 'gatherer.m.qq.com'}


def _allowed(url, resource_type):
    try:
        value = urlsplit(url)
        if value.scheme in ('data', 'blob'):
            return True
        if value.scheme != 'https' or value.username or value.password or value.port not in (None, 443):
            return False
        return value.hostname in _ALLOWED and (resource_type != 'Document' or value.hostname == 'loomy.xunfei.cn')
    except (TypeError, ValueError):
        return False


class EvidenceBrowser:
    def __init__(self):
        self.process = self.socket = self.reader = self.directory = None
        self.pending = {}
        self.sequence = 0
        self.sandboxed = False
        self.emulation = None
        self.screen_script = None
        self.emulated = []
        self.emulated_failed = None

    async def command(self, method, params=None, session=None):
        self.sequence += 1
        ident = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        message = {'id': ident, 'method': method, 'params': params or {}}
        if session:
            message['sessionId'] = session
        try:
            await self.socket.send(json.dumps(message))
            response = await asyncio.wait_for(future, 8)
            if 'error' in response:
                raise RuntimeError('设备采集浏览器控制失败')
            return response.get('result', {})
        finally:
            self.pending.pop(ident, None)

    async def _read(self):
        try:
            async for message in self.socket:
                data = json.loads(message)
                future = self.pending.get(data.get('id'))
                if future and not future.done():
                    future.set_result(data)
                elif data.get('method') == 'Fetch.requestPaused':
                    params = data.get('params', {})
                    request = params.get('request', {})
                    ok = _allowed(request.get('url', ''), params.get('resourceType'))
                    # Replies to interception events are independent of command replies.
                    self.sequence += 1
                    await self.socket.send(json.dumps({'id': self.sequence, 'sessionId': data.get('sessionId'),
                        'method': 'Fetch.continueRequest' if ok else 'Fetch.failRequest',
                        'params': {'requestId': params['requestId'], **({} if ok else {'errorReason': 'BlockedByClient'})}}))
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError('设备采集浏览器已关闭'))

    async def open(self, url, *, sandbox=None, profile_dir=None, headless=True, restrict=True):
        """Only navigate after the configured sandbox has initialized."""
        self.sandboxed = False
        if not _allowed(url, 'Document'):
            raise ValueError('设备采集地址无效')
        sandbox_bin = sandbox_browser.sandbox_path() if sandbox else None
        if not sandbox_bin:
            raise RuntimeError('Loomy 沙箱不可用，已阻止打开页面')
        if profile_dir is None:
            raise RuntimeError('Loomy 隔离配置缺失，已阻止打开页面')
        import websockets
        directory = Path(profile_dir)
        if directory.is_symlink() or not directory.is_dir() or directory.resolve() != directory:
            raise RuntimeError('Loomy 隔离配置不可用，已阻止打开页面')
        self.directory = directory
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        seed, platform = sandbox
        command = sandbox_browser.launch_args(sandbox_bin, seed, platform, directory, headless=headless)
        self.emulation = sandbox_browser.emulation_for(seed, platform, headed=not headless)
        self.screen_script = sandbox_browser.screen_script(seed, platform)
        if not self.emulation or not self.screen_script:
            raise RuntimeError('Loomy 沙箱初始化不完整，已阻止打开页面')
        self.headless = headless
        # A persistent profile may have a port file from an earlier process.
        port_file = directory / 'DevToolsActivePort'
        previous = port_file.stat().st_mtime_ns if port_file.is_file() else None
        self.process = subprocess.Popen([*command, 'about:blank'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        deadline = time.monotonic() + 10
        while True:
            if self.process.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('设备采集浏览器启动失败')
            try:
                if port_file.stat().st_mtime_ns != previous:
                    parts = port_file.read_text(encoding='utf-8').splitlines()
                    if len(parts) >= 2:
                        break
            except FileNotFoundError:
                pass
            await asyncio.sleep(.1)
        if len(parts) < 2 or not parts[0].isdigit() or not 0 < int(parts[0]) < 65536 or not re.fullmatch(r'/devtools/browser/[A-Za-z0-9-]+', parts[1]):
            raise RuntimeError('设备采集浏览器通道无效')
        self.socket = await websockets.connect(f'ws://127.0.0.1:{parts[0]}{parts[1]}', open_timeout=5, max_size=2**20)
        self.reader = asyncio.create_task(self._read())
        await self.command('Browser.setDownloadBehavior', {'behavior': 'deny'})
        target = await self.command('Target.createTarget', {'url': 'about:blank'})
        session = (await self.command('Target.attachToTarget', {'targetId': target['targetId'], 'flatten': True}))['sessionId']
        if restrict:
            await self.command('Fetch.enable', {'patterns': [{'urlPattern': '*'}]}, session)
        await self.command('Page.enable', session=session)
        await self._apply_emulation(session)
        await self.command('Page.addScriptToEvaluateOnNewDocument',
                           {'source': self.screen_script}, session)
        if restrict:
            # Only the consent page is denied popups; a login page may need them.
            await self.command('Page.addScriptToEvaluateOnNewDocument', {'source': 'window.open = () => null;'}, session)
        result = await self.command('Page.navigate', {'url': url}, session)
        if result.get('errorText'):
            raise RuntimeError('Loomy 沙箱页面加载失败')
        self.sandboxed = True

    async def _apply_emulation(self, session):
        """Abort before navigation on any initialization failure."""
        self.emulated = []
        for method, params in self.emulation:
            try:
                await self.command(method, params, session)
                self.emulated.append(method)
            except Exception:
                self.emulated_failed = method
                raise RuntimeError('Loomy 沙箱初始化失败，已阻止打开页面') from None

    async def close(self):
        self.sandboxed = False
        if self.socket:
            try:
                await self.socket.close()
            except Exception:
                pass
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                await asyncio.to_thread(self.process.wait, 3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                await asyncio.to_thread(self.process.wait)

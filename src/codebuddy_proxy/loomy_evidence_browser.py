"""Short-lived isolated Chromium page for Loomy's consented silent collection."""
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from codebuddy_proxy.dumate_browser_login import _browser_executable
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

    async def open(self, url, *, sandbox=None, headless=True, restrict=True):
        """Open a Loomy page; ``sandbox`` is an optional (seed, platform) pair.

        Without a sandbox identity the host browser is used, which exposes the
        real device. Callers that must not leak pass the account's bound identity.

        ``headless=False`` shows the window so a person can solve a challenge on
        the virtual device. ``restrict=False`` stops blocking sub-resources,
        which a verification page needs to load its own scripts.
        """
        if not _allowed(url, 'Document'):
            raise ValueError('设备采集地址无效')
        sandbox_bin = sandbox_browser.sandbox_path() if sandbox else None
        executable = str(sandbox_bin) if sandbox_bin else _browser_executable()
        if not executable:
            raise RuntimeError('未找到可用的 Chromium 浏览器')
        import websockets
        root = Path(tempfile.gettempdir()).resolve()
        directory = Path(tempfile.mkdtemp(prefix='loomy-evidence-')).resolve()
        if directory.parent != root or not directory.name.startswith('loomy-evidence-'):
            raise RuntimeError('设备采集临时目录无效')
        self.directory = directory
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        if sandbox_bin:
            seed, platform = sandbox
            command = sandbox_browser.launch_args(sandbox_bin, seed, platform, directory, headless=headless)
            # fingerprint-chromium does not spoof screen size or DPR; apply them
            # over CDP so they match the identity the seed already implies.
            self.emulation = sandbox_browser.emulation_for(seed, platform, headed=not headless)
            self.screen_script = sandbox_browser.screen_script(seed, platform)
        else:
            command = [executable, *([] if not headless else ['--headless=new']), '--remote-debugging-address=127.0.0.1',
                '--remote-debugging-port=0', f'--user-data-dir={directory}', '--no-first-run', '--no-default-browser-check',
                '--deny-permission-prompts', '--disable-background-networking', '--disable-sync', '--mute-audio']
            self.emulation = None
            self.screen_script = None
        self.sandboxed = bool(sandbox_bin)
        self.headless = headless
        self.process = subprocess.Popen([*command, 'about:blank'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        port_file = directory / 'DevToolsActivePort'
        deadline = time.monotonic() + 10
        while not port_file.is_file():
            if self.process.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('设备采集浏览器启动失败')
            await asyncio.sleep(.1)
        parts = port_file.read_text(encoding='utf-8').splitlines()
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
        if self.emulation:
            await self._apply_emulation(session)
            await self.command('Page.addScriptToEvaluateOnNewDocument',
                               {'source': self.screen_script}, session)
        if restrict:
            # Only the consent page is denied popups; a login page may need them.
            await self.command('Page.addScriptToEvaluateOnNewDocument', {'source': 'window.open = () => null;'}, session)
        await self.command('Page.navigate', {'url': url}, session)

    async def _apply_emulation(self, session):
        """Override what fingerprint-chromium leaves alone, before first paint.

        A failure here is not fatal: the page still collects, just with the host
        screen. Callers see it through ``self.emulated``.
        """
        self.emulated = []
        for method, params in self.emulation:
            try:
                await self.command(method, params, session)
                self.emulated.append(method)
            except Exception:
                self.emulated_failed = method

    async def close(self):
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
        if self.directory:
            root = Path(tempfile.gettempdir()).resolve()
            path = self.directory.resolve()
            if path.parent == root and path.name.startswith('loomy-evidence-'):
                await asyncio.to_thread(shutil.rmtree, path, True)

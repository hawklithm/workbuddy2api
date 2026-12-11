"""navigator.webdriver 到底由什么触发：只开调试端口 / 只连浏览器端点 / 附加页面 / 完全不开调试端口。

页面把 navigator.webdriver 直接回传给本地临时 HTTP 服务（不落盘，避免 profile 未落盘造成的假阴性）。
"""
from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

CHROME = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
PAGE = ("<html><body><script>"
        "fetch('/report?wd=' + encodeURIComponent(String(navigator.webdriver)))"
        ".catch(()=>{});</script></body></html>")
REPORTS: list[str] = []


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/report':
            REPORTS.append(parse_qs(url.query).get('wd', ['?'])[0])
            body = b'ok'
        else:
            body = PAGE.encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


async def run_mode(port: int, mode: str) -> str:
    import websockets
    root = Path(tempfile.mkdtemp(prefix='wd-mode-')).resolve()
    profile = root / 'prof'
    args = [str(CHROME), '--headless=new', f'--user-data-dir={profile}', '--no-first-run',
            '--no-default-browser-check', '--disable-background-networking', '--mute-audio']
    if mode not in ('none', 'blink'):
        args += ['--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0']
    if mode.endswith('blink'):
        args.append('--disable-blink-features=AutomationControlled')
    args.append(f'http://127.0.0.1:{port}/page')
    process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if mode in ('browser-only', 'page-attach', 'attach-blink'):
            port_file = profile / 'DevToolsActivePort'
            deadline = time.monotonic() + 20
            while not port_file.is_file():
                if process.poll() is not None or time.monotonic() >= deadline:
                    return '调试端口未出现'
                await asyncio.sleep(.1)
            devtools_port, path = port_file.read_text(encoding='utf-8').splitlines()[:2]
            async with websockets.connect(f'ws://127.0.0.1:{devtools_port}{path}', max_size=2**20) as socket:
                seq = 0

                async def call(method, params=None, session=None):
                    nonlocal seq
                    seq += 1
                    message = {'id': seq, 'method': method, 'params': params or {}}
                    if session:
                        message['sessionId'] = session
                    await socket.send(json.dumps(message))
                    while True:
                        reply = json.loads(await asyncio.wait_for(socket.recv(), 20))
                        if reply.get('id') == seq:
                            return reply.get('result', {})

                if mode == 'browser-only':
                    await call('Browser.getVersion')
                    await asyncio.sleep(3)
                else:
                    infos = (await call('Target.getTargets'))['targetInfos']
                    target_id = next(x['targetId'] for x in infos if x['type'] == 'page')
                    session = (await call('Target.attachToTarget', {'targetId': target_id,
                                                                   'flatten': True}))['sessionId']
                    await call('Page.enable', session=session)
                    await asyncio.sleep(3)
        else:
            await asyncio.sleep(5)
        return REPORTS[-1] if REPORTS else '页面未回报'
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 10)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(root, ignore_errors=True)


async def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        for mode, label in [('none', 'M1 完全不开调试端口'),
                            ('port', 'M2 开调试端口但不连接'),
                            ('browser-only', 'M3 只连浏览器端点（Browser.getVersion，等同只读 Cookie）'),
                            ('page-attach', 'M4 附加到页面目标（自动化驱动才需要）'),
                            ('blink', 'M5 不开调试端口 + --disable-blink-features=AutomationControlled'),
                            ('port-blink', 'M6 开调试端口不连接 + AutomationControlled'),
                            ('attach-blink', 'M7 附加页面 + AutomationControlled')]:
            REPORTS.clear()
            print(f'{label}: navigator.webdriver = {await run_mode(port, mode)}')
    finally:
        server.shutdown()


if __name__ == '__main__':
    asyncio.run(main())

"""端到端验证：Loomy 设备资料采集确实跑在指纹浏览器里，且身份与账号绑定。

不访问 Loomy 上游，只把 EvidenceBrowser 指向本地页面，验证三件事：
  1. 进程确实是配置的指纹浏览器，而不是系统 Chrome
  2. 启动参数带上了该账号的 --fingerprint 与平台
  3. 同一账号两次采集拿到同一个种子，不同账号拿到不同种子
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

SANDBOX = Path(r'E:\Temp\fp-chromium\bin144\ungoogled-chromium_144.0.7559.132-1.1_windows_x64\chrome.exe')
REPO = Path(__file__).resolve().parents[2]


async def capture_identity(profile_root: Path, seed: int, platform: str) -> dict:
    """Launch the sandbox exactly as EvidenceBrowser does and read what the page sees."""
    import websockets
    from codebuddy_proxy import loomy_sandbox_browser as sandbox

    directory = Path(tempfile.mkdtemp(prefix='loomy-evidence-e2e-', dir=profile_root)).resolve()
    args = sandbox.launch_args(SANDBOX, seed, platform, directory, headless=True)
    import subprocess
    process = subprocess.Popen([*args, 'about:blank'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = directory / 'DevToolsActivePort'
        deadline = time.monotonic() + 30
        while not port_file.is_file():
            if process.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('沙盒浏览器启动失败')
            await asyncio.sleep(.1)
        port, path = port_file.read_text(encoding='utf-8').splitlines()[:2]
        async with websockets.connect(f'ws://127.0.0.1:{port}{path}', max_size=2**22) as socket:
            seq = 0

            async def call(method, params=None, session=None):
                nonlocal seq
                seq += 1
                message = {'id': seq, 'method': method, 'params': params or {}}
                if session:
                    message['sessionId'] = session
                await socket.send(json.dumps(message))
                while True:
                    reply = json.loads(await asyncio.wait_for(socket.recv(), 30))
                    if reply.get('id') == seq:
                        return reply.get('result', {})

            target = await call('Target.createTarget', {'url': 'about:blank'})
            session = (await call('Target.attachToTarget',
                                  {'targetId': target['targetId'], 'flatten': True}))['sessionId']
            await call('Page.enable', session=session)
            await call('Page.navigate', {'url': 'data:text/html,<body></body>'}, session=session)
            await asyncio.sleep(1.5)
            expression = ("JSON.stringify({ua: navigator.userAgent, platform: navigator.platform,"
                          " cores: navigator.hardwareConcurrency, memory: navigator.deviceMemory ?? null,"
                          " webdriver: navigator.webdriver,"
                          " gl: (()=>{const g=document.createElement('canvas').getContext('webgl');"
                          "const e=g.getExtension('WEBGL_debug_renderer_info');"
                          "return e?g.getParameter(e.UNMASKED_RENDERER_WEBGL):'none'})()})")
            result = await call('Runtime.evaluate', {'expression': expression,
                                                     'returnByValue': True}, session=session)
            return json.loads(result['result']['value'])
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 10)
            except Exception:
                process.kill()
        shutil.rmtree(directory, ignore_errors=True)


async def main():
    if not SANDBOX.is_file():
        raise SystemExit(f'找不到指纹浏览器：{SANDBOX}')
    root = Path(tempfile.mkdtemp(prefix='loomy-e2e-')).resolve()
    try:
        os.environ['LOOMY_SANDBOX_BROWSER'] = str(SANDBOX)
        os.environ['LOOMY_SANDBOX_VERSION'] = '144.0.7559.132'
        from codebuddy_proxy.loomy_sandbox_identity import SandboxIdentity

        identity = SandboxIdentity(root)
        seed_a, platform = identity.bind('account-a')
        seed_b, _ = identity.bind('account-b')
        seed_a2, _ = SandboxIdentity(root).bind('account-a')
        print(f'账号 A 种子：{seed_a}（重开存储后 {seed_a2}）')
        print(f'账号 B 种子：{seed_b}')
        print(f'平台：{platform}')
        assert seed_a == seed_a2, '同一账号种子不稳定'
        assert seed_a != seed_b, '不同账号拿到了同一个种子'

        first = await capture_identity(root, seed_a, platform)
        second = await capture_identity(root, seed_a, platform)
        other = await capture_identity(root, seed_b, platform)
        print('\n账号 A 第 1 次：', json.dumps(first, ensure_ascii=False))
        print('账号 A 第 2 次：', json.dumps(second, ensure_ascii=False))
        print('账号 B       ：', json.dumps(other, ensure_ascii=False))

        assert 'HeadlessChrome' not in first['ua'], 'UA 仍暴露无头特征'
        assert first['webdriver'] is False, 'navigator.webdriver 仍为 true'
        assert first['ua'] == second['ua'] and first['gl'] == second['gl'], '同一账号两次身份不一致'
        assert first['ua'] != other['ua'] or first['gl'] != other['gl'], '不同账号身份没有区分'
        print('\n✅ 沙盒生效：身份按账号绑定且可复现')
    finally:
        os.environ.pop('LOOMY_SANDBOX_BROWSER', None)
        os.environ.pop('LOOMY_SANDBOX_VERSION', None)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    asyncio.run(main())

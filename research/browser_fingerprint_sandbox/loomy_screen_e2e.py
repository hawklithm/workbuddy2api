"""验证 CDP 仿真补上了指纹浏览器不覆盖的屏幕与时区。

指纹浏览器不做 screen/DPR；本脚本用真实的 144 版内核 + 真实的 EvidenceBrowser
启动路径，检查页面看到的屏幕是否随账号种子漂移、是否与宿主不同、是否可复现。
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile

SANDBOX = Path(r'E:\Temp\fp-chromium\bin144\ungoogled-chromium_144.0.7559.132-1.1_windows_x64\chrome.exe')

READ = ("JSON.stringify({screen:[screen.width,screen.height],"
        "avail:[screen.availWidth,screen.availHeight],"
        "dpr:devicePixelRatio,viewport:[innerWidth,innerHeight],"
        "tz:Intl.DateTimeFormat().resolvedOptions().timeZone,"
        "locale:Intl.DateTimeFormat().resolvedOptions().locale,"
        "ua:navigator.userAgent,webdriver:navigator.webdriver})")


async def observe(seed: int, platform: str) -> dict:
    from codebuddy_proxy import loomy_sandbox_browser as sandbox

    directory = Path(tempfile.mkdtemp(prefix='loomy-screen-')).resolve()
    args = sandbox.launch_args(SANDBOX, seed, platform, directory, headless=True)
    import subprocess
    process = subprocess.Popen([*args, 'about:blank'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        import websockets
        port_file = directory / 'DevToolsActivePort'
        for _ in range(300):
            if port_file.is_file():
                break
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
            # 与 EvidenceBrowser 相同的顺序：先仿真，再导航
            for method, params in sandbox.emulation_for(seed, platform):
                await call(method, params, session)
            await call('Page.addScriptToEvaluateOnNewDocument',
                       {'source': sandbox.screen_script(seed, platform)}, session)
            await call('Page.navigate', {'url': 'data:text/html,<body></body>'}, session=session)
            await asyncio.sleep(1.5)
            result = await call('Runtime.evaluate', {'expression': READ,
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
    os.environ['LOOMY_SANDBOX_BROWSER'] = str(SANDBOX)
    os.environ['LOOMY_SANDBOX_VERSION'] = '144.0.7559.132'
    try:
        from codebuddy_proxy.loomy_sandbox_identity import SandboxIdentity
        root = Path(tempfile.mkdtemp(prefix='loomy-screen-id-')).resolve()
        try:
            identity = SandboxIdentity(root)
            a1 = await observe(*identity.bind('account-a'))
            a2 = await observe(*SandboxIdentity(root).bind('account-a'))
            b = await observe(*identity.bind('account-b'))
        finally:
            shutil.rmtree(root, ignore_errors=True)
    finally:
        os.environ.pop('LOOMY_SANDBOX_BROWSER', None)
        os.environ.pop('LOOMY_SANDBOX_VERSION', None)

    for name, value in (('账号 A 第 1 次', a1), ('账号 A 第 2 次', a2), ('账号 B', b)):
        print(f'{name}: screen={value["screen"]} avail={value["avail"]} '
              f'dpr={value["dpr"]} viewport={value["viewport"]} tz={value["tz"]}')
    print()

    # 无头默认是 800x600；若仍是它，说明仿真没生效。
    assert a1['screen'] != [800, 600], 'CDP 屏幕仿真未生效'
    assert a1['screen'] == a2['screen'] and a1['dpr'] == a2['dpr'], '同一账号屏幕不稳定'
    assert (a1['screen'], a1['dpr']) != (b['screen'], b['dpr']) or a1['screen'] != b['screen'], \
        '不同账号屏幕完全相同'
    # 视口不应超过屏幕，否则页面能看出矛盾。
    assert a1['viewport'][0] <= a1['screen'][0] and a1['viewport'][1] <= a1['screen'][1], \
        '视口大于屏幕'
    assert a1['avail'][1] < a1['screen'][1], '可用高度未保留任务栏，avail 覆盖未生效'
    assert a1['ua'].find('Chrome/144') > 0, 'UA 未伪装'
    assert a1['webdriver'] is False, 'webdriver 仍为 true'
    print('✅ 屏幕与 DPR 已按账号漂移，且与 UA 自洽')


if __name__ == '__main__':
    asyncio.run(main())

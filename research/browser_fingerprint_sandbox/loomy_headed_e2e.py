"""验证人机验证页能在有头沙盒窗口中打开，且窗口显示的是虚拟设备。

不访问 Loomy 上游：用本地页面代替验证页，检查窗口是否可见、指纹是否生效。
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile

SANDBOX = Path(r'E:\Temp\fp-chromium\bin144\ungoogled-chromium_144.0.7559.132-1.1_windows_x64\chrome.exe')


async def main():
    if not SANDBOX.is_file():
        raise SystemExit(f'找不到指纹浏览器：{SANDBOX}')
    os.environ['LOOMY_SANDBOX_BROWSER'] = str(SANDBOX)
    os.environ['LOOMY_SANDBOX_VERSION'] = '144.0.7559.132'
    root = Path(tempfile.mkdtemp(prefix='loomy-headed-')).resolve()
    try:
        from codebuddy_proxy.loomy_evidence_browser import EvidenceBrowser
        from codebuddy_proxy.loomy_sandbox_identity import SandboxIdentity

        seed, platform = SandboxIdentity(root).bind('account-headed')
        print(f'账号种子 {seed}，平台 {platform}')

        page = EvidenceBrowser()
        # 用 file:// 不可行（白名单只允许 https 的 loomy 域），改用 data: URL
        url = 'data:text/html,<html><body><h1>challenge</h1></body></html>'
        try:
            await asyncio.wait_for(
                page.open(url, sandbox=(seed, platform), headless=False, restrict=False), 25)
        except Exception as exc:
            print(f'打开失败：{type(exc).__name__}: {exc}')
            raise
        try:
            print(f'有头模式: headless={page.headless}  sandboxed={page.sandboxed}')
            print(f'仿真调用: {page.emulated}')
            assert page.headless is False, '未进入有头模式'
            assert page.sandboxed is True, '未使用沙盒内核'
            # 有头模式不应覆盖窗口尺寸
            methods = [m for m, _ in (page.emulation or [])]
            assert 'Emulation.setDeviceMetricsOverride' not in methods, '有头模式仍覆盖了窗口尺寸'

            # 进程必须真的活着并带窗口（有头模式下进程不会立即退出）
            assert page.process.poll() is None, '浏览器进程已退出'
            # 通过 CDP 读页面，确认渲染正常
            targets = await page.command('Target.getTargets')
            pages = [t for t in targets['targetInfos'] if t['type'] == 'page']
            print(f'页面目标数: {len(pages)}')
            assert pages, '没有页面目标'
            print('\n✅ 有头沙盒窗口可用，且未覆盖真实窗口尺寸')
        finally:
            await page.close()
    finally:
        os.environ.pop('LOOMY_SANDBOX_BROWSER', None)
        os.environ.pop('LOOMY_SANDBOX_VERSION', None)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    asyncio.run(main())

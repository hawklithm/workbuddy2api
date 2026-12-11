"""用真实 TDID SDK 采集设备资料，对比原版 Chrome 与指纹浏览器的沙盒效果。

复用 research/loomy_tdid/probe.py 的采集能力（TDID_VM_TRACE=1，
hook 只在 VM 插桩时注入），通过 TDID_BROWSER / TDID_BROWSER_ARGS 切换内核。
每次运行的结果单独落盘，最后对比字段。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent.parent
PROBE_DIR = REPO / 'research' / 'loomy_tdid'
PYTHON = REPO / '.venv' / 'Scripts' / 'python.exe'
OUT = ROOT / 'tdid-runs'

STOCK = r'C:\Program Files\Google\Chrome\Application\chrome.exe'
FP150 = r'E:\Temp\fp-chromium\bin\ungoogled-chromium_150.0.7871.186-1.1_windows_x64\chrome.exe'
FP144 = r'E:\Temp\fp-chromium\bin144\ungoogled-chromium_144.0.7559.132-1.1_windows_x64\chrome.exe'

CASES = [
    ('A-stock', STOCK, []),
    ('B-fp150-windows', FP150, ['--fingerprint=20231211', '--fingerprint-platform=windows']),
    ('C-fp144-windows', FP144, ['--fingerprint=20231211', '--fingerprint-platform=windows']),
    ('D-fp144-macos', FP144, ['--fingerprint=20231211', '--fingerprint-platform=macos']),
]

WATCH = {
    '3': 'UA', '4': 'platform', '34': 'webdriver', '54': 'cores', '56': 'memory',
    '10': 'screen', '22': 'availScreen', '50': 'colorDepth', '49': 'DPR',
    '6': 'timezoneOffset', '60': 'languages', '8': 'plugins', '9': 'fonts',
    '7': 'canvasHash', '13': 'glVendor', '14': 'glRenderer', '4008': 'audio',
    '70': 'uaCH', '53': 'touch', '21': 'language', '33': 'canvasDataURL',
    '15': 'webglDetails', '57': 'layout', '4020': 'intl',
}


def run_case(name: str, browser: str, args: list[str]) -> dict:
    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['TDID_VM_TRACE'] = '1'
    env['TDID_BROWSER'] = browser
    env['TDID_BROWSER_ARGS'] = '|'.join(args)
    dom = PROBE_DIR / 'probe-dom.html'
    if dom.exists():
        dom.unlink()
    try:
        result = subprocess.run([str(PYTHON), 'probe.py'], cwd=PROBE_DIR, env=env,
                                capture_output=True, text=True, encoding='utf-8',
                                errors='replace', timeout=180)
    except subprocess.TimeoutExpired:
        return {'name': name, 'status': 'frozen', 'note': 'probe 超时（浏览器卡死）'}
    stdout = result.stdout or ''
    print(f'  {name}: exit={result.returncode} out={stdout.strip()[:120]}')
    if not dom.exists():
        return {'name': name, 'status': 'frozen',
                'note': '没有产出 probe-dom.html，浏览器在采集阶段无响应',
                'stderr': (result.stderr or '')[:300]}
    raw = dom.read_text(encoding='utf-8')
    match = re.search(r'<pre id="result">(.*?)</pre>', raw, re.S)
    if not match:
        return {'name': name, 'status': 'frozen', 'note': '页面结果为空（采集未完成）'}
    import html as html_module
    try:
        data = json.loads(html_module.unescape(match.group(1)))
    except json.JSONDecodeError:
        return {'name': name, 'status': 'error', 'note': '结果不是合法 JSON'}
    snapshots = data.get('device_obj_snapshots') or []
    if not snapshots:
        return {'name': name, 'status': 'error', 'note': '未截获 deviceObj',
                'events': data.get('events')}
    (OUT / f'{name}.json').write_text(json.dumps(snapshots[0], ensure_ascii=False, indent=1),
                                      encoding='utf-8')
    return {'name': name, 'status': 'ok', 'fields': snapshots[0]}


def short(value, limit=34) -> str:
    if value is None:
        return '(缺失)'
    text = str(value).replace('\n', ' ')
    return text if len(text) <= limit else text[:limit - 1] + '…'


def main() -> int:
    if not PROBE_DIR.is_dir():
        raise SystemExit(f'找不到 probe 目录：{PROBE_DIR}')
    OUT.mkdir(exist_ok=True)
    runs = {}
    for name, browser, args in CASES:
        if not Path(browser).is_file():
            runs[name] = {'name': name, 'status': 'missing', 'note': f'找不到内核 {browser}'}
            print(f'  {name}: 跳过（找不到 {browser}）')
            continue
        print(f'采集 {name} …')
        runs[name] = run_case(name, browser, args)

    print()
    for run in runs.values():
        mark = {'ok': '✅', 'frozen': '❌ 卡死', 'error': '⚠️ 失败', 'missing': '跳过'}[run['status']]
        note = f"  {run['note']}" if run.get('note') else ''
        print(f'{run["name"]:20s} {mark}{note}')

    usable = [r for r in runs.values() if r['status'] == 'ok']
    if len(usable) < 2:
        print('\n可用结果不足两个，无法对比。')
        return 1
    base = usable[0]['fields']
    keys = [k for k in WATCH if k in base]
    width = max(len(WATCH[k]) for k in keys)
    cols = {r['name']: 34 for r in usable}
    print('\n' + '信号'.ljust(width) + ''.join(f'  {n.ljust(c)[:c]}' for n, c in cols.items()))
    print('-' * (width + sum(c + 2 for c in cols.values())))
    for key in keys:
        row = WATCH[key].ljust(width)
        for run in usable:
            row += f'  {short(run["fields"].get(key)).ljust(cols[run["name"]])}'
        print(row)

    print('\n=== 相对原版 Chrome 仍未变化的字段（= 仍会泄露真实设备信息）===')
    for run in usable[1:]:
        same = [WATCH[k] for k in keys if run['fields'].get(k) == base.get(k)]
        print(f'  {run["name"]}: {len(same)}/{len(keys)} 项未变')
        print(f'    {same}')
    return 0


if __name__ == '__main__':
    sys.exit(main())


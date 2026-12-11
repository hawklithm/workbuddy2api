"""同一台机器上，原版 Chrome 与 fingerprint-chromium 各自暴露给页面的设备信息。

D 原版 Chrome（对照）
E fingerprint-chromium，同一个 --fingerprint 种子（身份应稳定）
F fingerprint-chromium，另一个种子（身份应不同）
G fingerprint-chromium 同种子重启（验证"同种子=同身份"，即产品需要的可复现性）

只在本机临时 profile 中运行，页面是 data: URL，不访问网络、不上报任何值。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

CHROME = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
FP_CHROME = Path(r'E:\\Temp\\fp-chromium\\bin144\\ungoogled-chromium_144.0.7559.132-1.1_windows_x64\\chrome.exe')
PAGE = 'data:text/html,<html><body></body></html>'

# 与上一轮 probe.py 相同的采集面，便于直接对比。
COLLECT = r"""
(async () => {
  const out = {};
  const n = navigator;
  out.ua = n.userAgent;
  out.platform = n.platform;
  out.webdriver = n.webdriver;
  out.cores = n.hardwareConcurrency;
  out.memory = n.deviceMemory ?? null;
  out.languages = n.languages.join(',');
  out.plugins = n.plugins.length;
  out.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  out.locale = Intl.DateTimeFormat().resolvedOptions().locale;
  out.screen = `${screen.width}x${screen.height}/${screen.availWidth}x${screen.availHeight}`;
  out.dpr = devicePixelRatio;
  out.touch = n.maxTouchPoints;

  const c = document.createElement('canvas');
  c.width = 240; c.height = 60;
  const ctx = c.getContext('2d');
  ctx.textBaseline = 'top';
  ctx.font = '16px Arial';
  ctx.fillStyle = '#f60';
  ctx.fillRect(0, 0, 240, 20);
  ctx.fillStyle = '#069';
  ctx.fillText('fingerprint-probe \u2601\ufe0f', 4, 24);
  const data = c.toDataURL();
  let h = 0x811c9dc5;
  for (let i = 0; i < data.length; i++) { h ^= data.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
  out.canvas = h.toString(16) + ':' + data.length;

  const gl = document.createElement('canvas').getContext('webgl');
  if (gl) {
    const ext = gl.getExtension('WEBGL_debug_renderer_info');
    out.glVendor = ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
    out.glRenderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
    out.glParams = gl.getParameter(gl.MAX_TEXTURE_SIZE) + '/' + gl.getParameter(gl.MAX_RENDERBUFFER_SIZE);
  } else { out.glVendor = out.glRenderer = 'none'; }

  try {
    const ac = new OfflineAudioContext(1, 44100, 44100);
    const osc = ac.createOscillator();
    osc.type = 'triangle';
    osc.frequency.value = 10000;
    const comp = ac.createDynamicsCompressor();
    osc.connect(comp); comp.connect(ac.destination);
    osc.start(0);
    const buf = await ac.startRendering();
    const samples = buf.getChannelData(0);
    let sum = 0;
    for (let i = 4500; i < 5000; i++) sum += Math.abs(samples[i]);
    out.audio = sum.toFixed(6);
  } catch (e) { out.audio = 'error'; }

  try {
    const pc = new RTCPeerConnection({iceServers: []});
    pc.createDataChannel('x');
    const candidates = [];
    pc.onicecandidate = e => { if (e.candidate) candidates.push(e.candidate.candidate); };
    await pc.setLocalDescription(await pc.createOffer());
    await new Promise(r => setTimeout(r, 800));
    out.webrtc = candidates.map(c => c.split(' ')[4]).filter((v, i, a) => a.indexOf(v) === i).join('|') || 'none';
    pc.close();
  } catch (e) { out.webrtc = 'error'; }

  const measure = (font) => {
    const s = document.createElement('span');
    s.style.cssText = `position:absolute;font-size:48px;font-family:${font}`;
    s.textContent = 'mmmmmmmmmmlli';
    document.body.appendChild(s);
    const w = s.offsetWidth;
    s.remove();
    return w;
  };
  const base = {monospace: measure('monospace'), serif: measure('serif'), 'sans-serif': measure('sans-serif')};
  const probeFonts = ['Microsoft YaHei', 'SimSun', 'Segoe UI', 'Arial', 'Calibri', 'Cambria',
                      'PingFang SC', 'Hiragino Sans GB', 'Menlo', 'Consolas', 'Courier New', 'Tahoma'];
  out.fonts = probeFonts.filter(f =>
    ['monospace', 'serif', 'sans-serif'].some(g => measure(`"${f}",${g}`) !== base[g])).join(',');
  return out;
})()
"""


def launch(executable: Path, extra: list[str]):
    directory = Path(tempfile.mkdtemp(prefix='fp2-probe-')).resolve()
    args = [str(executable), '--headless=new', '--remote-debugging-address=127.0.0.1',
            '--remote-debugging-port=0', f'--user-data-dir={directory}', '--no-first-run',
            '--no-default-browser-check', '--disable-background-networking', '--mute-audio',
            *extra, 'about:blank']
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), directory


async def collect(executable: Path, extra: list[str]) -> dict:
    import websockets
    process, directory = launch(executable, extra)
    try:
        port_file = directory / 'DevToolsActivePort'
        deadline = time.monotonic() + 30
        while not port_file.is_file():
            if process.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('浏览器启动失败')
            await asyncio.sleep(.1)
        port, path = port_file.read_text(encoding='utf-8').splitlines()[:2]
        if not port.isdigit() or not re.fullmatch(r'/devtools/browser/[A-Za-z0-9-]+', path):
            raise RuntimeError('调试通道无效')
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
                    reply = json.loads(await asyncio.wait_for(socket.recv(), 120))
                    if reply.get('id') == seq:
                        if 'error' in reply:
                            raise RuntimeError(reply['error'].get('message', 'CDP 失败'))
                        return reply.get('result', {})

            target = await call('Target.createTarget', {'url': 'about:blank'})
            session = (await call('Target.attachToTarget', {'targetId': target['targetId'],
                                                           'flatten': True}))['sessionId']
            await call('Page.enable', session=session)
            await call('Runtime.enable', session=session)
            await call('Page.navigate', {'url': PAGE}, session)
            await asyncio.sleep(2.5)
            result = await call('Runtime.evaluate', {'expression': COLLECT, 'awaitPromise': True,
                                                     'returnByValue': True}, session)
            return result['result']['value']
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 8)
            except subprocess.TimeoutExpired:
                process.kill()
        for _ in range(60):
            try:
                shutil.rmtree(directory)
                break
            except OSError:
                await asyncio.sleep(.25)


SEED_A = ['--fingerprint=20231211', '--fingerprint-platform=windows', '--timezone=Asia/Shanghai']
SEED_B = ['--fingerprint=77777777', '--fingerprint-platform=windows', '--timezone=Asia/Shanghai']


async def main():
    runs = {
        'D 原版 Chrome': await collect(CHROME, []),
        'E 指纹浏览器 种子A': await collect(FP_CHROME, SEED_A),
        'F 指纹浏览器 种子B': await collect(FP_CHROME, SEED_B),
        'G 指纹浏览器 种子A 重启': await collect(FP_CHROME, SEED_A),
    }
    keys = list(runs['D 原版 Chrome'])
    width = max(len(k) for k in keys)
    columns = {name: max(len(str(runs[name][k])) for k in keys) for name in runs}
    header = '信号'.ljust(width) + ''.join(f'  {name.ljust(columns[name])}' for name in runs)
    print(header)
    print('-' * len(header))
    for key in keys:
        print(key.ljust(width) + ''.join(f'  {str(runs[n][key]).ljust(columns[n])}' for n in runs))

    real = runs['D 原版 Chrome']
    a1, b, a2 = runs['E 指纹浏览器 种子A'], runs['F 指纹浏览器 种子B'], runs['G 指纹浏览器 种子A 重启']
    changed = [k for k in keys if a1[k] != real[k]]
    leaked = [k for k in keys if a1[k] == real[k]]
    print(f'\n相对原版 Chrome 被改写的信号：{len(changed)}/{len(keys)} -> {changed}')
    print(f'仍是原机真实值的信号：{leaked}')
    print(f'种子A vs 种子B 不同的信号：{sum(1 for k in keys if a1[k] != b[k])}/{len(keys)}')
    print(f'种子A 重启后保持一致：{sum(1 for k in keys if a1[k] == a2[k])}/{len(keys)}')
    print(f'  不一致项：{[k for k in keys if a1[k] != a2[k]]}')

    out = Path(__file__).with_name('probe-fingerprint-chromium.json')
    out.write_text(json.dumps({'runs': runs}, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'\n结果已写入 {out}')

    # 自检：指纹浏览器必须真的改掉了原版会暴露的强标识，否则说明参数没生效。
    assert a1['ua'] != real['ua'], 'UA 未被改写'
    assert a1['canvas'] != real['canvas'], 'Canvas 未被改写'
    assert a1['audio'] != real['audio'], 'Audio 未被改写'
    assert a1['webdriver'] is False, 'navigator.webdriver 仍为 true'
    assert a1['cores'] != real['cores'] or a1['memory'] != real['memory'], '硬件参数未被改写'
    assert a1 != b, '不同种子产生了相同身份'


if __name__ == '__main__':
    asyncio.run(main())



"""对比同一台机器上三种 Chromium 会话被页面采集到的设备信息。

A 原样启动 / B 页面级 JS 覆盖（CDP addScriptToEvaluateOnNewDocument）/ C 浏览器级 CDP 仿真覆盖。
只在本机临时 profile 中运行，页面是 data: URL，不访问网络、不上报任何值。
用途：给 docs/browser-device-sandbox-research.md 提供可复现的实测依据。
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
PAGE = 'data:text/html,<html><body></body></html>'

# 页面侧采集器：尽量贴近真实风控 SDK 的取样面。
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
  out.mimes = n.mimeTypes.length;
  out.chromeRuntime = typeof window.chrome?.runtime?.id;
  out.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  out.locale = Intl.DateTimeFormat().resolvedOptions().locale;
  out.screen = `${screen.width}x${screen.height}/${screen.availWidth}x${screen.availHeight}`;
  out.dpr = devicePixelRatio;
  out.viewport = `${innerWidth}x${innerHeight}`;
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

  // WebRTC 本地候选：profile 隔离与 JS 伪装都改不动它。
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

  // 字体枚举（宽度对比法）：反映真实操作系统装了哪些字体。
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

# 一份「自洽的虚拟设备资料」：Windows + NVIDIA + 时区/语言/屏幕成组对齐。
FAKE_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'

JS_OVERRIDE = r"""
(() => {
  const profile = {
    ua: '%s',
    platform: 'Win32', cores: 8, memory: 8, languages: ['zh-CN', 'zh'],
    screen: [1920, 1080, 1920, 1040], dpr: 1,
    vendor: 'Google Inc. (NVIDIA)',
    renderer: 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)'
  };
  const def = (obj, key, value) => Object.defineProperty(obj, key, {get: () => value, configurable: true});
  def(Navigator.prototype, 'userAgent', profile.ua);
  def(Navigator.prototype, 'platform', profile.platform);
  def(Navigator.prototype, 'hardwareConcurrency', profile.cores);
  def(Navigator.prototype, 'deviceMemory', profile.memory);
  def(Navigator.prototype, 'languages', profile.languages);
  def(Navigator.prototype, 'webdriver', false);
  def(Navigator.prototype, 'plugins', []);
  def(Screen.prototype, 'width', profile.screen[0]);
  def(Screen.prototype, 'height', profile.screen[1]);
  def(Screen.prototype, 'availWidth', profile.screen[2]);
  def(Screen.prototype, 'availHeight', profile.screen[3]);
  def(window, 'devicePixelRatio', profile.dpr);
  const realGL = WebGLRenderingContext.prototype.getParameter;
  WebGLRenderingContext.prototype.getParameter = function (p) {
    if (p === 0x9245) return profile.vendor;
    if (p === 0x9246) return profile.renderer;
    return realGL.call(this, p);
  };
  // 只覆盖 navigator/screen/WebGL；Canvas、Audio、字体、WebRTC 仍是真机值，用来暴露「半套伪装」的破绽。
  // 这就是 addScriptToEvaluateOnNewDocument 能做的上限：越接近原生，越要改浏览器本体。
  window.__overridden = ['navigator.*', 'screen.*', 'devicePixelRatio', 'WebGL getParameter'];
})()
""" % FAKE_UA

EMULATION = {
    'ua': {'userAgent': FAKE_UA, 'platform': 'Win32', 'acceptLanguage': 'zh-CN,zh;q=0.9'},
    'metrics': {'width': 1280, 'height': 720, 'deviceScaleFactor': 1, 'mobile': False,
                'screenWidth': 1920, 'screenHeight': 1080},
    'timezone': 'Asia/Shanghai', 'locale': 'zh-CN',
}


def launch():
    directory = Path(tempfile.mkdtemp(prefix='fp-probe-')).resolve()
    args = [str(CHROME), '--headless=new', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
            f'--user-data-dir={directory}', '--no-first-run', '--no-default-browser-check',
            '--disable-background-networking', '--disable-sync', '--mute-audio', 'about:blank']
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), directory


async def collect(script=None, emulation=False) -> dict:
    import websockets
    process, directory = launch()
    try:
        port_file = directory / 'DevToolsActivePort'
        deadline = time.monotonic() + 20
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
                    reply = json.loads(await asyncio.wait_for(socket.recv(), 20))
                    if reply.get('id') == seq:
                        if 'error' in reply:
                            raise RuntimeError(reply['error'].get('message', 'CDP 失败'))
                        return reply.get('result', {})

            target = await call('Target.createTarget', {'url': 'about:blank'})
            session = (await call('Target.attachToTarget', {'targetId': target['targetId'], 'flatten': True}))['sessionId']
            await call('Page.enable', session=session)
            await call('Runtime.enable', session=session)
            if emulation:
                await call('Network.enable', session=session)
                await call('Network.setUserAgentOverride', EMULATION['ua'], session)
                await call('Emulation.setDeviceMetricsOverride', EMULATION['metrics'], session)
                await call('Emulation.setTimezoneOverride', {'timezoneId': EMULATION['timezone']}, session)
                await call('Emulation.setLocaleOverride', {'locale': EMULATION['locale']}, session)
            if script:
                await call('Page.addScriptToEvaluateOnNewDocument', {'source': script}, session)
            await call('Page.navigate', {'url': PAGE}, session)
            await asyncio.sleep(1)
            result = await call('Runtime.evaluate', {'expression': COLLECT, 'awaitPromise': True,
                                                     'returnByValue': True}, session)
            return result['result']['value']
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 5)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(directory, ignore_errors=True)


def contradictions(values: dict, baseline: dict) -> list[str]:
    """页面侧一秒钟就能做完的一致性检查；用来量化「半套伪装」的破绽。

    baseline 是同一台机器原样启动的结果，用来判断「声称换了设备，像素却没变」。
    """
    found = []
    if values['webdriver']:
        found.append('navigator.webdriver=true（自动化标志）')
    if 'Windows' in values['ua'] and values['platform'] != 'Win32':
        found.append(f"UA 声称 Windows，platform 却是 {values['platform']}")
    screen_w, screen_h = (int(x) for x in values['screen'].split('/')[0].split('x'))
    view_w, view_h = (int(x) for x in values['viewport'].split('x'))
    if screen_w - view_w > 600 or screen_h - view_h > 400:
        found.append(f'屏幕 {screen_w}x{screen_h} 与视口 {view_w}x{view_h} 不成比例（无头窗口特征）')
    if values['canvas'] == baseline['canvas'] and values['screen'] != baseline['screen']:
        found.append(f"屏幕改成 {values['screen']}，Canvas 渲染结果仍与真机完全一致")
    if values['fonts'] == baseline['fonts'] and 'Windows' in values['ua'] and 'Windows' not in baseline['ua']:
        found.append('UA 声称换了系统，字体列表仍是本机的')
    return found


async def main():
    runs = {'A 原样启动': await collect(),
            'B 页面 JS 覆盖': await collect(JS_OVERRIDE),
            'C CDP 仿真覆盖': await collect(emulation=True)}
    keys = list(runs['A 原样启动'])
    width = max(len(k) for k in keys)
    columns = {name: max(len(str(runs[name][k])) for k in keys) for name in runs}
    header = '信号'.ljust(width) + ''.join(f'  {name.ljust(columns[name])}' for name in runs)
    print(header)
    print('-' * len(header))
    for key in keys:
        print(key.ljust(width) + ''.join(f'  {str(runs[n][key]).ljust(columns[n])}' for n in runs))
    baseline = runs['A 原样启动']
    for name, values in runs.items():
        print(f'\n{name} 的一致性破绽：')
        for item in contradictions(values, baseline) or ['（无）']:
            print('  -', item)
    out = Path(__file__).with_name('probe-results.json')
    out.write_text(json.dumps({'runs': runs,
                               'contradictions': {n: contradictions(v, baseline) for n, v in runs.items()}},
                              ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'\n结果已写入 {out}')
    real, js = runs['A 原样启动'], runs['B 页面 JS 覆盖']
    # 自检：JS 覆盖必须生效，且必须留下未覆盖的真机信号，否则说明探针本身没测到东西。
    assert js['ua'] != real['ua'] and js['ua'].startswith('Mozilla/5.0 (Windows NT 10.0'), 'JS 覆盖未生效'
    assert js['canvas'] == real['canvas'] and js['audio'] == real['audio'], '预期 Canvas/Audio 未被 JS 覆盖'
    assert js['timezone'] == real['timezone'], '预期时区未被 JS 覆盖'
    assert js['fonts'] == real['fonts'], '预期字体未被 JS 覆盖'
    print('\nJS 覆盖的范围：navigator.*、screen.*、devicePixelRatio、WebGL getParameter')
    print('仍是真机值的信号（本机实测）：', ', '.join(k for k in keys if k in (
        'canvas', 'audio', 'fonts', 'timezone', 'locale', 'webrtc', 'glParams', 'mimes', 'chromeRuntime')))


if __name__ == '__main__':
    asyncio.run(main())

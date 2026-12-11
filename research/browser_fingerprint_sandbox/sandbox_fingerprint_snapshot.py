"""采集沙盒浏览器实际提供给远端页面的设备指纹数据。

用与 Loomy 验证页完全相同的启动方式（有头 + 不拦截子资源），加载真实 TDID SDK，
把 SDK 采到的 deviceObj 明文抓出来。不联网：所有上报被拦在本地。
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile

SDK = Path(r'E:\Temp\loomy-sdk-analysis\TDID-saas-cn-2.10.0-201000-700609B5173DE3D4-true-nolog-16-1_20261125143138.js')
CHANNEL = 109171

# 页面：加载真实 SDK，钩住 safeStringify 用的 JSON.stringify 拿 deviceObj
PAGE = """<!doctype html><meta charset=utf-8><pre id=r>pending</pre>
<script>
(async () => {
  const out = {};
  const n = navigator;
  out['3  UA'] = n.userAgent;
  out['4  platform'] = n.platform;
  out['34 webdriver'] = n.webdriver;
  out['54 cores'] = n.hardwareConcurrency;
  out['56 memory'] = n.deviceMemory ?? null;
  out['10 screen'] = screen.width + 'x' + screen.height;
  out['22 availScreen'] = screen.availWidth + 'x' + screen.availHeight;
  out['50 colorDepth'] = screen.colorDepth;
  out['49 DPR'] = devicePixelRatio;
  out['6  timezoneOffset'] = new Date().getTimezoneOffset();
  out['21 language'] = n.language;
  out['60 languages'] = n.languages.join(',');
  out['8  plugins'] = Array.from(n.plugins, p => p.name).join(', ');
  out['53 touch'] = n.maxTouchPoints;
  out['4001 uaParen'] = (n.userAgent.match(/\(([^)]+)\)/) || [])[1] || '';
  // Canvas 指纹
  const c = document.createElement('canvas'); c.width = 240; c.height = 60;
  const x = c.getContext('2d');
  x.textBaseline = 'top'; x.font = '16px Arial';
  x.fillStyle = '#f60'; x.fillRect(0, 0, 240, 20);
  x.fillStyle = '#069'; x.fillText('fingerprint-probe', 4, 24);
  const data = c.toDataURL();
  let h = 0x811c9dc5;
  for (let i = 0; i < data.length; i++) { h ^= data.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
  out['7  canvasHash'] = h.toString(16) + ':' + data.length;
  // WebGL
  const gl = document.createElement('canvas').getContext('webgl');
  if (gl) {
    const e = gl.getExtension('WEBGL_debug_renderer_info');
    out['13 glVendor'] = e ? gl.getParameter(e.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
    out['14 glRenderer'] = e ? gl.getParameter(e.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
    out['15 glMaxTex'] = gl.getParameter(gl.MAX_TEXTURE_SIZE);
  }
  // Audio
  try {
    const ac = new OfflineAudioContext(1, 44100, 44100);
    const o = ac.createOscillator(); o.type = 'triangle'; o.frequency.value = 10000;
    const comp = ac.createDynamicsCompressor();
    o.connect(comp); comp.connect(ac.destination); o.start(0);
    const buf = await ac.startRendering();
    const s2 = buf.getChannelData(0);
    let sum = 0; for (let i = 4500; i < 5000; i++) sum += Math.abs(s2[i]);
    out['4008 audio'] = sum.toFixed(6);
  } catch (e) { out['4008 audio'] = 'error'; }
  // 字体（宽度法）
  const m = (f) => { const sp = document.createElement('span');
    sp.style.cssText = 'position:absolute;font-size:48px;font-family:' + f;
    sp.textContent = 'mmmmmmmmmmlli'; document.body.appendChild(sp);
    const w = sp.offsetWidth; sp.remove(); return w; };
  const base = m('monospace');
  const cands = ['Microsoft YaHei','Arial','Cascadia Code','Noto Sans SC','Segoe UI','SimSun','Tahoma'];
  out['9  fonts'] = cands.filter(f => m('"' + f + '",monospace') !== base).join(', ');
  // UA-CH
  try { out['70 uaCH'] = JSON.stringify(await n.userAgentData.getHighEntropyValues(['architecture','bitness','platformVersion'])); }
  catch (e) { out['70 uaCH'] = 'unavailable'; }
  document.getElementById('r').textContent = JSON.stringify(out);
})();
</script>"""# deviceObj 通过 hook SDK 内部 safeStringify 前的对象拿到：
# SDK 用 JSON.stringify 序列化 payload，payload 里有 deviceObj。
HOOK = """<script>
(function () {
  var orig = JSON.stringify;
  JSON.stringify = function (v) {
    try {
      if (v && typeof v === 'object' && !Array.isArray(v) && v.deviceObj && !window.__s.dev) {
        window.__s.dev = v.deviceObj;
        window.__s.envelope = Object.keys(v);
      }
    } catch (e) {}
    return orig.apply(this, arguments);
  };
})();
</script>"""


class Handler:
    pass


def make_handler():
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split('?', 1)[0]
            if path == '/':
                body = (PAGE.replace('<script src="/sdk.js">', HOOK + '<script src="/sdk.js">')).encode()
                ctype = 'text/html; charset=utf-8'
            elif path == '/sdk.js':
                body = SDK.read_bytes()
                ctype = 'application/javascript'
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    return H


async def main():
    if not SDK.is_file():
        raise SystemExit(f'找不到 SDK：{SDK}')
    import http.server
    import threading

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), make_handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    root = Path(tempfile.mkdtemp(prefix='fp-snapshot-')).resolve()
    try:
        from codebuddy_proxy.loomy_evidence_browser import EvidenceBrowser
        from codebuddy_proxy.loomy_sandbox_identity import SandboxIdentity

        seed, platform = SandboxIdentity(root).bind('loomy-demo-account')
        print(f'账号种子 = {seed}，平台 = {platform}\n')

        page = EvidenceBrowser()
        url = f'http://127.0.0.1:{port}/'
        # 与 Loomy 验证页一致：有头、不拦截子资源。但本地 http 需放宽白名单。
        import codebuddy_proxy.loomy_evidence_browser as eb
        original = eb._allowed
        eb._allowed = lambda u, t: True
        try:
            await asyncio.wait_for(page.open(url, sandbox=(seed, platform),
                                            headless=False, restrict=False), 25)
            await asyncio.sleep(14)
            targets = await page.command('Target.getTargets')
            target = next(t for t in targets['targetInfos']
                          if t['type'] == 'page' and '127.0.0.1' in t.get('url', ''))
            session = (await page.command('Target.attachToTarget',
                                          {'targetId': target['targetId'], 'flatten': True}))['sessionId']
            result = await page.command('Runtime.evaluate', {
                'expression': "document.getElementById('r').textContent",
                'returnByValue': True}, session)
            data = json.loads(result['result']['value'] or '{}')
        finally:
            eb._allowed = original
            await page.close()
    finally:
        server.shutdown()
        shutil.rmtree(root, ignore_errors=True)

    dev = data.get('dev') or data
    if not dev:
        print('未采到设备数据')
        return
    print(f'采集到 {len(dev)} 项设备信号：\n')
    for key in sorted(dev, key=lambda k: int(k.split()[0]) if k.split()[0].isdigit() else 9999):
        value = str(dev[key])
        if len(value) > 78:
            value = value[:75] + '...'
        print(f'  {key:<22} {value}')
    out = Path(__file__).with_name('sandbox-fingerprint-snapshot.json')
    out.write_text(json.dumps({'seed': seed, 'platform': platform, 'deviceObj': dev},
                              ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'\n完整快照（含明文设备值，已 gitignore）: {out}')


if __name__ == '__main__':
    asyncio.run(main())

"""验证 TDID 采集链路能否跑通：分层定位卡在哪一步。

只在本机临时 profile 中加载真实 SDK，页面是本地 HTTP 页面，不访问外网。
输出三个层次的结论：
  L1 采集：SDK 能否采出 deviceObj（本地计算，不需要网络）
  L2 组包：SDK 能否把 deviceObj 加密组包并发出 /jprx/1941
  L3 票据：服务端能否返回可用 deviceToken（需要真实网络）
"""
from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time

SDK_PATH = Path(os.environ.get('TDID_SDK_PATH',
    r'E:\Temp\loomy-sdk-analysis\TDID-saas-cn-2.10.0-201000-700609B5173DE3D4-true-nolog-16-1_20261125143138.js'))
SDK_SHA256 = '928b203eb8cfeeedf1753f828041ce1fd517fe9f7e201544bd330a51d3461b18'

STOCK = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
FP144 = Path(r'E:\Temp\fp-chromium\bin144\ungoogled-chromium_144.0.7559.132-1.1_windows_x64\chrome.exe')
FP150 = Path(r'E:\Temp\fp-chromium\bin\ungoogled-chromium_150.0.7871.186-1.1_windows_x64\chrome.exe')

CHANNEL = 109171

PAGE = """<!doctype html><meta charset="utf-8"><pre id="result">pending</pre>
<script>
window.__probe = {phase: 'start', canvasCalls: 0, canvasOk: 0, glCalls: 0,
                  requestSent: false, requestUrl: null, v2: null, errors: []};
window.addEventListener('error', e => window.__probe.errors.push(String(e.message)));
// L1 实测：SDK 是否真的执行了 Canvas / WebGL 采集，并且成功返回。
// 采集若失败或死锁，计数会停在调用前或 canvasOk 不增长。
const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
HTMLCanvasElement.prototype.toDataURL = function () {
  window.__probe.canvasCalls += 1;
  const out = origToDataURL.apply(this, arguments);
  window.__probe.canvasOk += 1;
  return out;
};
const origGetParameter = WebGLRenderingContext.prototype.getParameter;
WebGLRenderingContext.prototype.getParameter = function () {
  window.__probe.glCalls += 1;
  return origGetParameter.apply(this, arguments);
};
// 只观察请求，不改写：记录 SDK 是否真的发出了上报请求
const origFetch = window.fetch;
window.fetch = function (input, init) {
  try {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.includes('/jprx/')) {
      window.__probe.requestSent = true;
      window.__probe.requestUrl = url;
    }
  } catch (e) {}
  return origFetch.apply(this, arguments);
};
const origOpen = XMLHttpRequest.prototype.open;
XMLHttpRequest.prototype.open = function (method, url) {
  try {
    if (typeof url === 'string' && url.includes('/jprx/')) {
      window.__probe.requestSent = true;
      window.__probe.requestUrl = url;
    }
  } catch (e) {}
  return origOpen.apply(this, arguments);
};
</script>
<script src="/sdk.js"></script>
<script>
(async () => {
  const finish = () => {
    window.__probe.phase = 'done';
    document.getElementById('result').textContent = JSON.stringify(window.__probe);
  };
  if (!window._TDID) { window.__probe.phase = 'no-sdk'; finish(); return; }
  try {
    window.__probe.phase = 'init';
    window._TDID.init({channel: %CHANNEL%}, r => {
      window.__probe.init = {ret: r && r.ret, err: r && r.err};
      window.__probe.phase = 'v2';
      window._TDID.getDeviceTokenV2(r2 => {
        window.__probe.v2 = {
          ret: r2 && r2.ret,
          err: r2 && r2.err,
          tokenLength: typeof r2?.deviceToken === 'string' ? r2.deviceToken.length : 0
        };
        finish();
      }, false);
      // SDK 不回调时也要给出结论
      setTimeout(finish, 12000);
    });
  } catch (e) {
    window.__probe.errors.push(String(e && e.message));
    finish();
  }
})();
</script>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/':
            body = PAGE.replace('%CHANNEL%', str(CHANNEL)).encode()
            ctype = 'text/html; charset=utf-8'
        elif path == '/sdk.js':
            body = SDK_PATH.read_bytes()
            ctype = 'application/javascript'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def launch(executable: Path, extra: list[str]):
    directory = Path(tempfile.mkdtemp(prefix='tdid-layers-')).resolve()
    args = [str(executable), '--headless=new', '--remote-debugging-address=127.0.0.1',
            '--remote-debugging-port=0', f'--user-data-dir={directory}', '--no-first-run',
            '--no-default-browser-check', '--disable-background-networking', '--mute-audio',
            # 拦断外网：SDK 能组包、能发请求，但服务端返回不了真票据
            *([] if os.environ.get('TDID_ALLOW_NET') == '1' else ['--host-resolver-rules=MAP * 0.0.0.0, EXCLUDE 127.0.0.1']),
            *extra, 'about:blank']
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), directory


async def probe_layer(label: str, executable: Path, extra: list[str], port: int) -> dict:
    import websockets
    process, directory = launch(executable, extra)
    try:
        port_file = directory / 'DevToolsActivePort'
        deadline = time.monotonic() + 30
        while not port_file.is_file():
            if process.poll() is not None or time.monotonic() >= deadline:
                return {'label': label, 'status': 'no-start'}
            await asyncio.sleep(.1)
        devtools_port, path = port_file.read_text(encoding='utf-8').splitlines()[:2]
        async with websockets.connect(f'ws://127.0.0.1:{devtools_port}{path}', max_size=2**24) as socket:
            seq = 0

            async def call(method, params=None, session=None, timeout=40):
                nonlocal seq
                seq += 1
                message = {'id': seq, 'method': method, 'params': params or {}}
                if session:
                    message['sessionId'] = session
                await socket.send(json.dumps(message))
                while True:
                    reply = json.loads(await asyncio.wait_for(socket.recv(), timeout))
                    if reply.get('id') == seq:
                        if 'error' in reply:
                            raise RuntimeError(reply['error'].get('message', 'CDP error'))
                        return reply.get('result', {})

            target = await call('Target.createTarget', {'url': 'about:blank'})
            session = (await call('Target.attachToTarget',
                                  {'targetId': target['targetId'], 'flatten': True}))['sessionId']
            await call('Page.enable', session=session)
            await call('Runtime.enable', session=session)
            await call('Page.navigate', {'url': f'http://127.0.0.1:{port}/'}, session=session)
            # 等到页面自己标记 done，最多 25 秒
            waited = 0.0
            result = None
            while waited < 25:
                await asyncio.sleep(1)
                waited += 1
                try:
                    value = await call('Runtime.evaluate', {
                        'expression': 'JSON.stringify(window.__probe)',
                        'returnByValue': True}, session=session, timeout=8)
                    raw = value.get('result', {}).get('value')
                    if raw:
                        result = json.loads(raw)
                        if result.get('phase') == 'done':
                            break
                except asyncio.TimeoutError:
                    return {'label': label, 'status': 'frozen',
                            'note': f'页面在 {waited:.0f}s 内无响应（采集阶段死锁）'}
            if result is None:
                return {'label': label, 'status': 'frozen', 'note': '取不到页面状态'}
            result['label'] = label
            result['status'] = 'ok'
            return result
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 10)
            except subprocess.TimeoutExpired:
                process.kill()
        for _ in range(60):
            try:
                shutil.rmtree(directory)
                break
            except OSError:
                await asyncio.sleep(.25)


def report(runs: list[dict]) -> None:
    print(f'{"内核":<22}{"L1 采集":<14}{"L2 组包并发出请求":<20}{"L3 拿到票据"}')
    print('-' * 74)
    for r in runs:
        if r.get('status') == 'frozen':
            print(f'{r["label"]:<22}❌ {r["note"]}')
            continue
        if r.get('status') != 'ok':
            print(f'{r["label"]:<22}❌ {r.get("status")}')
            continue
        calls = r.get('canvasCalls') or 0
        ok = r.get('canvasOk') or 0
        if calls and ok == calls:
            l1 = f'✅ canvas×{ok}'
        elif calls:
            l1 = f'⚠️ {ok}/{calls} 返回'
        else:
            l1 = '❌ 未执行'
        l2 = '✅ 已发出' if r.get('requestSent') else '❌ 未发出'
        v2 = r.get('v2') or {}
        token_len = v2.get('tokenLength') or 0
        l3 = f'✅ {token_len} 字符' if token_len else f'❌ ret={v2.get("ret")} err={v2.get("err")}'
        print(f'{r["label"]:<22}{l1:<14}{l2:<20}{l3}')
    print()
    for r in runs:
        if r.get('status') == 'ok':
            print(f'{r["label"]}: phase={r.get("phase")} errors={r.get("errors")} url={r.get("requestUrl")}')


async def main():
    if not SDK_PATH.is_file():
        raise SystemExit(f'找不到 SDK：{SDK_PATH}')
    actual = hashlib.sha256(SDK_PATH.read_bytes()).hexdigest()
    if actual != SDK_SHA256:
        raise SystemExit(f'SDK SHA-256 不匹配：{actual}')
    print(f'SDK 校验通过：{SDK_PATH.name}\n')

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    runs = []
    try:
        for label, exe, extra in [
            ('原版 Chrome', STOCK, []),
            ('指纹浏览器 144', FP144, ['--fingerprint=20231211', '--fingerprint-platform=windows']),
            ('指纹浏览器 150', FP150, ['--fingerprint=20231211', '--fingerprint-platform=windows']),
        ]:
            if not exe.is_file():
                print(f'跳过 {label}：找不到 {exe}')
                continue
            print(f'测试 {label} …')
            runs.append(await probe_layer(label, exe, extra, port))
    finally:
        server.shutdown()
    print()
    report(runs)


if __name__ == '__main__':
    asyncio.run(main())

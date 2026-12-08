"""Replay the observed SDK canvas drawing in a caller-selected browser."""

import http.client
import json
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


def canvas_expression(draw: dict) -> str:
    """Render a validated recorded drawing as an isolated JavaScript expression."""
    if draw.get('width') != 300 or draw.get('height') != 150 or not isinstance(draw.get('ops'), list):
        raise ValueError('unsupported canvas dimensions or operations')
    for op in draw['ops']:
        if not isinstance(op, dict):
            raise ValueError('invalid canvas operation')
        if set(op) == {'property', 'value'}:
            if op['property'] not in ('textBaseline', 'fillStyle', 'font') or not isinstance(op['value'], str):
                raise ValueError('unsupported canvas property')
        elif set(op) == {'method', 'args'}:
            args = op['args']
            if (op['method'] != 'fillText' or not isinstance(args, list) or len(args) != 3 or
                    not isinstance(args[0], str) or not all(type(v) in (int, float) for v in args[1:])):
                raise ValueError('unsupported canvas method')
        else:
            raise ValueError('invalid canvas operation')
    spec = json.dumps(draw, ensure_ascii=True, separators=(',', ':')).replace('<', '\\u003c')
    return ("(()=>{const d=" + spec + ";const c=document.createElement('canvas');"
            "c.width=d.width;c.height=d.height;const x=c.getContext('2d');"
            "if(!x)throw Error('canvas 2d unavailable');"
            "for(const op of d.ops){if(op.property)x[op.property]=op.value;"
            "else x[op.method](...op.args)}return c.toDataURL()})()")


@contextmanager
def temporary_browser_directory(prefix: str):
    """Wait briefly for Windows browser subprocesses to release profile files."""
    folder = tempfile.mkdtemp(prefix=prefix)
    try:
        yield folder
    finally:
        # Chrome's Windows child processes or file scanners can retain profile
        # handles briefly after the browser process exits.
        for attempt in range(120):
            try:
                shutil.rmtree(folder)
                break
            except FileNotFoundError:
                break
            except OSError:
                if attempt == 119:
                    raise RuntimeError('temporary browser profile could not be cleaned')
                time.sleep(0.25)


def run_browser_url(browser: Path, url: str, profile: Path, *, timeout: int = 35) -> str:
    """Read a local page result through a loopback-only browser debugging port."""
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    parsed = urlsplit(url)
    if not (parsed.scheme == 'file' and not parsed.netloc or
            parsed.scheme == 'http' and parsed.hostname == '127.0.0.1'):
        raise ValueError('browser probe URL must be local')
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    deadline = time.monotonic() + timeout
    command = [str(browser), '--headless=new', '--disable-gpu', '--disable-extensions',
               '--disable-background-networking', '--no-first-run', '--remote-debugging-port=0',
               '--host-resolver-rules=MAP * 0.0.0.0, EXCLUDE 127.0.0.1',
               '--user-data-dir=' + str(profile), url]
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        target = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError('browser exited before returning a result')
            try:
                port = int((profile / 'DevToolsActivePort').read_text(encoding='utf-8').splitlines()[0])
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                try:
                    conn.request('GET', '/json/list')
                    targets = json.loads(conn.getresponse().read())
                finally:
                    conn.close()
                target = next((x['webSocketDebuggerUrl'] for x in targets
                               if x.get('type') == 'page' and x.get('url') == url), None)
                if target:
                    break
            except (OSError, ValueError, KeyError, json.JSONDecodeError, http.client.HTTPException):
                pass
            time.sleep(0.1)
        if not target:
            raise TimeoutError('browser debugging endpoint did not become ready')
        with connect(target, open_timeout=max(0.1, deadline - time.monotonic()),
                     close_timeout=1, max_size=None) as ws:
            command_id = 0
            try:
                while time.monotonic() < deadline:
                    command_id += 1
                    ws.send(json.dumps({'id': command_id, 'method': 'Runtime.evaluate', 'params': {
                        'expression': "document.getElementById('result')?.textContent ?? 'pending'",
                        'returnByValue': True}}))
                    while True:
                        message = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
                        if message.get('id') == command_id:
                            break
                    value = message.get('result', {}).get('result', {}).get('value')
                    if isinstance(value, str) and value != 'pending':
                        return value
                    time.sleep(0.1)
            finally:
                try:
                    ws.send(json.dumps({'id': command_id + 1, 'method': 'Browser.close'}))
                    process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired, ConnectionClosed):
                    pass
        raise TimeoutError('browser task did not complete in time')
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)



def run_browser_expression(browser: Path, script: str, *, timeout: int = 35,
                           virtual_time_ms: int = 5000) -> str:
    """Run a local expression with a real-time deadline in a temporary profile."""
    page = ("<!doctype html><meta charset=utf-8><pre id=result>pending</pre><script>"
            "(async()=>{try{document.getElementById('result').textContent=await (" + script + ")}"
            "catch(e){document.getElementById('result').textContent='error:'+String(e.message)}})()"
            "</script>")
    with temporary_browser_directory('tdid-canvas-') as folder:
        root = Path(folder)
        source = root / 'index.html'
        source.write_text(page, encoding='utf-8')
        return run_browser_url(browser, source.as_uri(), root / 'profile', timeout=timeout)


def collect_canvas_data_url(browser: Path, draw: dict, *, timeout: int = 35) -> str:
    """Run the drawing in a temporary headless browser profile without network access."""
    value = run_browser_expression(browser, canvas_expression(draw), timeout=timeout)
    if not value.startswith('data:image/png;base64,'):
        raise RuntimeError('browser canvas rendering failed')
    return value

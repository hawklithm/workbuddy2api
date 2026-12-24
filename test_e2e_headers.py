#!/usr/bin/env python3
"""实时测试：启动代理并发送请求，验证实际headers"""

import subprocess
import time
import httpx
import os
import pytest
import sys


@pytest.mark.skipif(
    os.environ.get("WORKBUDDY_RUN_PROXY_INTEGRATION") != "1",
    reason="starts a proxy and sends an authenticated upstream request",
)
def test_live_proxy():
    """测试实际运行的代理"""
    # 1. Launch with the active interpreter on a dedicated loopback port.
    import socket
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [sys.executable, "-m", "codebuddy_proxy", "--host", "127.0.0.1",
         "--port", str(port), "--no-browser"],
        cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"),
    )
    try:
        # 2. Wait for this process before sending one request. Do not log the body.
        with httpx.Client(base_url=base, trust_env=False, timeout=30) as client:
            deadline = time.monotonic() + 20
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    client.get("/health", timeout=1).raise_for_status()
                    break
                except httpx.TransportError:
                    time.sleep(0.2)
            else:
                pytest.fail("Local proxy did not become ready")
            response = client.post("/v1/chat/completions", json={
                "model": "gpt-4", "messages": [{"role": "user", "content": "测试IDE识别headers"}],
                "stream": False, "max_tokens": 5,
            })
            assert response.status_code == 200
            assert response.json()["choices"]
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    test_live_proxy()

#!/usr/bin/env python3
"""拦截并打印实际发送到CodeBuddy的headers"""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))

from unittest.mock import patch

import httpx

from codebuddy_proxy.__main__ import main
from codebuddy_proxy.routing_diagnostics import safe_headers


def run():
    """仅在运行调试代理时观察请求，不替换 HTTPX 的流式上下文管理器。"""
    original_send = httpx.AsyncClient.send

    async def send(client, request, **kwargs):
        # 1. 仅输出 CodeBuddy 请求头，不记录 URL、查询参数或正文。
        if request.headers.get("X-Product-Code") == "codebuddy":
            print("CodeBuddy", request.method)
            for key, value in sorted(safe_headers(request.headers).items()):
                print(f"  {key}: {value}")
        # 2. 保留原始发送行为和响应生命周期。
        return await original_send(client, request, **kwargs)

    with patch.object(httpx.AsyncClient, "send", send):
        return main()


if __name__ == "__main__":
    raise SystemExit(run())

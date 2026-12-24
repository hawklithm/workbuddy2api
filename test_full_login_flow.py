#!/usr/bin/env python3
"""模拟完整的登录流程以验证所有 headers"""

import json
from unittest.mock import patch, Mock
from codebuddy_proxy.codebuddy_client_demo import CodeBuddyClient

def test_full_login_flow(tmp_path):
    """模拟完整登录流程，验证每个请求的 headers"""
    print("=" * 70)
    print("完整登录流程 Headers 验证")
    print("=" * 70)
    
    client = CodeBuddyClient(session_file=tmp_path / "login-session.json")
    
    # 捕获所有 HTTP 请求
    requests_made = []
    
    def mock_urlopen(request, timeout=None):
        # 记录请求
        requests_made.append({
            'url': request.full_url,
            'method': request.get_method(),
            'headers': dict(request.headers),
        })
        
        # 根据 URL 返回不同的响应
        response = Mock()
        response.headers.get.return_value = "application/json"
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        
        if '/auth/state' in request.full_url:
            # 第1步：获取登录 state
            response.read.return_value = json.dumps({
                "data": {
                    "data": {
                        "authUrl": "https://copilot.tencent.com/login?state=test-state",
                        "state": "test-state-123"
                    }
                }
            }).encode()
        elif '/auth/token' in request.full_url:
            # 第2步：获取 token
            response.read.return_value = json.dumps({
                "data": {
                    "data": {
                        "accessToken": "test_access_token_xyz",
                        "refreshToken": "test_refresh_token_xyz",
                        "expiresIn": 3600
                    }
                }
            }).encode()
        elif '/login/account' in request.full_url:
            # 第3步：获取账户信息
            response.read.return_value = json.dumps({
                "data": {
                    "data": {
                        "uid": "12345",
                        "nickname": "Test User",
                        "pluginEnabled": True
                    }
                }
            }).encode()
        else:
            response.read.return_value = b'{}'
        
        return response
    
    # 1. Mock only external I/O. Let login and persistence failures fail pytest.
    with patch("urllib.request.urlopen", side_effect=mock_urlopen), patch("webbrowser.open"):
        client.login(open_browser=False, timeout=5)

    saved = json.loads(client.session_file.read_text(encoding="utf-8"))
    assert saved["backend"] == "domestic"
    assert saved["endpoint"] == "https://copilot.tencent.com"
    assert saved["auth"]["expiresAt"] > 0

    # 2. Inspect the actual request without printing its bearer token.
    headers, = [req["headers"] for req in requests_made if "/login/account" in req["url"]]
    assert headers["X-product-code"] == "codebuddy"
    assert headers["X-domain"] == "copilot.tencent.com"
    assert headers["Authorization"] == "Bearer test_access_token_xyz"
    assert headers["X-no-user-id"] == "true"
    assert headers["X-no-enterprise-id"] == "true"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))

"""Explicit links to DuMate desktop profiles; credentials remain in the desktop store."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

CLOUD = 'https://console.bce.baidu.com'


def desktop_dir():
    explicit = os.environ.get('DUMATE_USER_DATA')
    if explicit:
        return Path(explicit).expanduser()
    if sys.platform == 'win32':
        roots = [os.environ.get('APPDATA'), os.environ.get('LOCALAPPDATA')]
    elif sys.platform == 'darwin':
        roots = [Path.home() / 'Library' / 'Application Support']
    else:
        roots = [os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config']
    for root in filter(None, roots):
        for name in ('qianfan-desktop-app', 'DuMate', 'qianfan_desk_xdg'):
            path = Path(root) / name
            if (path / 'auth.json').is_file():
                return path
    raise AccountManagerError('未找到 DuMate 桌面登录数据，请先登录或设置 DUMATE_USER_DATA', status_code=404)


def _read_desktop(path):
    try:
        data = json.loads((path / 'auth.json').read_text(encoding='utf-8-sig'))
        if not isinstance(data, dict):
            raise ValueError()
        profiles = data.get('accountProfiles')
        if not isinstance(profiles, list) or not profiles:
            profiles = [{'profileId': 'default', 'encryptedCookies': data['cookies']}] if data.get('cookies') else []
        if any(not isinstance(p, dict) or not isinstance(p.get('profileId'), str) or not p['profileId'] for p in profiles):
            raise ValueError()
        return data, profiles
    except (OSError, ValueError, TypeError, KeyError):
        raise AccountManagerError('DuMate 桌面登录数据不存在或无法读取，请重新登录', status_code=409) from None


def _identity(profile):
    value = profile.get('bceUserId') or profile.get('bceAccountId')
    return str(value) if value is not None and str(value) else None


def _cookies(path, data, profile):
    cipher = profile.get('encryptedCookies')
    if not cipher and profile['profileId'] == data.get('activeProfileId'):
        cipher = data.get('cookies')
    try:
        key = (path / '.cookie-key').read_bytes()
        raw = base64.b64decode(cipher, validate=True)
        if len(key) != 32 or len(raw) < 29:
            raise ValueError()
        cookies = json.loads(AESGCM(key).decrypt(raw[:12], raw[28:] + raw[12:28], None))
        if not isinstance(cookies, list):
            raise ValueError()
        return cookies
    except Exception:
        raise AccountManagerError('DuMate 登录凭据无法读取，请在桌面客户端重新登录', status_code=409) from None


def _cloud_headers(cookies, path):
    selected = []
    csrf = None
    now = time.time()
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name, value = cookie.get('name'), cookie.get('value')
        domain = str(cookie.get('domain') or '').lstrip('.').lower()
        expires = cookie.get('expirationDate')
        if not isinstance(name, str) or not re.fullmatch(r"[\w!#$%&'*+.^`|~-]+", name) or not isinstance(value, str):
            continue
        if domain and not (domain == 'console.bce.baidu.com' or 'console.bce.baidu.com'.endswith('.' + domain)):
            continue
        if isinstance(expires, (int, float)) and expires > 0 and expires <= now:
            continue
        value = value.strip('"\'')
        if any(c in value for c in '\r\n'):
            continue
        if name == 'bce-user-info':
            csrf = value
        if re.search(r'[:|;=\s]', value):
            value = '"' + value + '"'
        selected.append(f'{name}={value}')
    if not csrf or not any(x.startswith('bce-sessionid=') for x in selected):
        raise AccountManagerError('DuMate 登录凭据不完整或已过期，请重新登录', status_code=409)
    headers = {'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest',
               'Origin': CLOUD, 'Referer': CLOUD + '/', 'X-Dumate-Client-Type': 'desktop',
               'Cookie': '; '.join(selected), 'csrftoken': csrf}
    for base in [path] + ([p for p in path.iterdir() if p.is_dir()] if path.is_dir() else []):
        try:
            meta = json.loads((base / 'data' / 'sts' / 'device_id.json').read_text(encoding='utf-8'))
            device = meta.get('device_id')
            if isinstance(device, str) and device and '\n' not in device and '\r' not in device:
                headers['X-Dumate-Device-Id'] = device
                break
        except (OSError, ValueError, TypeError):
            pass
    try:
        channel = (path / 'channel_distributor').read_text(encoding='utf-8').strip()
        if channel and '\n' not in channel and '\r' not in channel:
            headers['X-Dumate-Channel'] = channel
    except OSError:
        pass
    return headers


async def _fetch_token(path, data, profile):
    headers = _cloud_headers(_cookies(path, data, profile), path)
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            response = await client.get(CLOUD + '/api/dumate/app/token/get', headers=headers)
        if response.status_code in (301, 302, 401, 403):
            raise AccountManagerError('DuMate 登录状态已失效，请在客户端重新登录', status_code=409)
        response.raise_for_status()
        result = response.json()['result']
        token = result['token']
        if not isinstance(token, str) or not token or '\n' in token or '\r' in token:
            raise ValueError()
        try:
            expiry = datetime.fromisoformat(result['expired_at'].replace('Z', '+00:00'))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            expires_at = expiry.timestamp()
        except (KeyError, ValueError, TypeError, OverflowError):
            expires_at = time.time() + 1800
        return token, expires_at
    except AccountManagerError:
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise AccountManagerError('DuMate 网关认证失败，请检查登录状态或网络', status_code=502) from None


class DumateAccounts:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / 'dumate' / 'accounts.json'
        self.lock = asyncio.Lock()
        self.tokens = {}
        self.model_cache = {}

    def _load(self):
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(data, list) or any(not isinstance(a, dict) or not all(isinstance(a.get(k), str) and a[k] for k in ('id', 'profile_id', 'source_dir')) for a in data):
                raise ValueError()
            return data
        except (OSError, ValueError, TypeError):
            raise AccountManagerError('DuMate 账号数据损坏', status_code=503) from None

    async def snapshot(self):
        async with self.lock:
            return {'accounts': [{k: a.get(k) for k in ('id', 'nickname', 'profile_id')} for a in self._load()]}

    async def list_desktop_profiles(self):
        async with self.lock:
            path = desktop_dir()
            data, profiles = _read_desktop(path)
            linked = {(a['source_dir'], a['profile_id']) for a in self._load()}
            return {'profiles': [{'profile_id': p['profileId'], 'nickname': p.get('displayName') or 'DuMate',
                'active': p['profileId'] == data.get('activeProfileId'),
                'linked': (str(path.resolve()), p['profileId']) in linked,
                'usable': bool(p.get('encryptedCookies') or (p['profileId'] == data.get('activeProfileId') and data.get('cookies'))) and (path / '.cookie-key').is_file()}
                for p in profiles]}

    async def import_desktop(self, profile_id, account_id=None):
        async with self.lock:
            path = desktop_dir().resolve()
            data, profiles = _read_desktop(path)
            profile = next((p for p in profiles if p['profileId'] == profile_id), None)
            if profile is None:
                raise AccountManagerError('未找到 DuMate 登录账号', status_code=404)
            identity = _identity(profile)
            if not identity:
                raise AccountManagerError('DuMate 登录档缺少账号身份，无法安全关联；请在客户端重新登录', status_code=409)
            records = self._load()
            existing = next((a for a in records if a['id'] == account_id), None) if account_id else None
            if account_id and existing is None:
                raise AccountManagerError('未找到已关联账号', status_code=404)
            if account_id and (not identity or not existing.get('identity') or existing['identity'] != identity):
                raise AccountManagerError('无法确认是同一 DuMate 账号，请选择原账号登录', status_code=409)
            duplicate = next((a for a in records if a['id'] != account_id and
                              (a.get('identity') == identity or (a['source_dir'] == str(path) and a['profile_id'] == profile_id))), None)
            if duplicate:
                raise AccountManagerError('该 DuMate 账号已关联，请使用重新登录', status_code=409)
            token, expiry = await _fetch_token(path, data, profile)
            ident = account_id or hashlib.sha256((str(path) + '\0' + profile_id).encode()).hexdigest()
            record = {'id': ident, 'profile_id': profile_id, 'source_dir': str(path), 'identity': identity,
                      'nickname': str(profile.get('displayName') or 'DuMate')[:100]}
            _atomic_json(self.path, [a for a in records if a['id'] != ident] + [record])
            self.tokens[ident] = (token, expiry)
            self.model_cache.pop(ident, None)
            return {'account_id': ident}

    async def get(self, account_id):
        async with self.lock:
            records = self._load()
            account = records[0] if not account_id and len(records) == 1 else next((a for a in records if a['id'] == account_id), None)
            if not account:
                raise AccountManagerError('请选择 DuMate 账号', status_code=404)
            return {k: account.get(k) for k in ('id', 'nickname', 'profile_id')}

    async def token(self, account_id, force=False):
        async with self.lock:
            records = self._load()
            account = records[0] if not account_id and len(records) == 1 else next((a for a in records if a['id'] == account_id), None)
            if not account:
                raise AccountManagerError('请选择 DuMate 账号', status_code=404)
            ident = account['id']
            path = Path(account['source_dir'])
            data, profiles = _read_desktop(path)
            profile = next((p for p in profiles if p['profileId'] == account['profile_id']), None)
            if not profile or (account.get('identity') and _identity(profile) != account['identity']):
                self.tokens.pop(ident, None)
                raise AccountManagerError('DuMate 登录账号发生变化，请重新关联原账号', status_code=409)
            if not profile.get('encryptedCookies') and not (profile['profileId'] == data.get('activeProfileId') and data.get('cookies')):
                self.tokens.pop(ident, None)
                raise AccountManagerError('DuMate 账号已退出登录，请重新登录', status_code=409)
            cached = self.tokens.get(ident)
            if not force and cached and cached[1] - 180 > time.time():
                return cached[0]
            token, expiry = await _fetch_token(path, data, profile)
            self.tokens[ident] = (token, expiry)
            return token

    async def delete(self, account_id):
        async with self.lock:
            records = self._load()
            remaining = [a for a in records if a['id'] != account_id]
            if len(remaining) == len(records):
                raise AccountManagerError('未找到该账号', status_code=404)
            _atomic_json(self.path, remaining)
            self.tokens.pop(account_id, None)
            self.model_cache.pop(account_id, None)

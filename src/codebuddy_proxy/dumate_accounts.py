"""Explicit links to DuMate desktop profiles; credentials remain in the desktop store."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

CLOUD = 'https://console.bce.baidu.com'
BEIJING = timezone(timedelta(hours=8))


def _today(now=None):
    return datetime.fromtimestamp(time.time() if now is None else now, BEIJING).date().isoformat()


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError()
    value = float(re.sub(r'[,，\s]', '', value) if isinstance(value, str) else value)
    if not math.isfinite(value) or value < 0:
        raise ValueError()
    return value


def summarize_credits(result, now=None):
    if not isinstance(result, dict) or not isinstance(result.get('packages'), list):
        raise ValueError('invalid package list')
    rows = result['packages']
    count = result.get('totalCount')
    partial = type(count) is not int or count < 0 or count > len(rows)
    unknown, packages = 0, []
    total = used = remaining = 0.0
    now = time.time() if now is None else now
    for row in rows:
        if not isinstance(row, dict):
            unknown += 1
            continue
        status = str(row.get('status') or '').strip().lower()
        if status in ('expired', 'usedup', 'used_up', 'exhausted', 'invalid', 'disabled', 'finished', '0', '2', 'false'):
            continue
        if status not in ('active', 'usable', 'valid', 'available', 'inuse', 'in_use', 'normal', '1', 'true'):
            unknown += 1
            continue
        try:
            granted, spent, expires = _number(row.get('totalPoints')), _number(row.get('usedPoints')), _number(row.get('expireDate'))
            if spent > granted:
                raise ValueError()
        except (ValueError, TypeError, OverflowError):
            unknown += 1
            continue
        if expires and expires <= now:
            continue
        available = granted - spent
        total += granted
        used += spent
        remaining += available
        packages.append({'name': str(row.get('packageType') or row.get('source') or '积分包')[:100],
                         'remaining': available, 'total': granted, 'used': spent,
                         'expires_at': expires or None, 'status': 'active'})
    partial = partial or unknown > 0
    return {'remaining': remaining if packages or not partial else None, 'total': total if packages or not partial else None,
            'used': used if packages or not partial else None, 'packages': packages,
            'partial': partial, 'unknown_count': unknown, 'checked_at': time.time()}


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
        self.runtime_path = self.root / 'dumate' / 'runtime.json'
        self.checkin_lock = asyncio.Lock()
        self.task = None
        self.logger = None

    def _runtime(self):
        if not self.runtime_path.exists():
            return {'settings': {'auto_checkin_enabled': False}, 'active_account_id': None, 'accounts': {}, 'attempts': {}}
        try:
            state = json.loads(self.runtime_path.read_text(encoding='utf-8'))
            if (not isinstance(state, dict) or not isinstance(state.get('settings'), dict)
                    or type(state['settings'].get('auto_checkin_enabled')) is not bool
                    or not isinstance(state.get('accounts'), dict) or not isinstance(state.get('attempts'), dict)):
                raise ValueError()
            return state
        except (OSError, ValueError, TypeError):
            raise AccountManagerError('DuMate 运行状态文件损坏，不能静默清空', status_code=503) from None

    async def settings(self, updates=None):
        async with self.lock:
            state = self._runtime()
            if updates is not None:
                if not isinstance(updates, dict) or set(updates) != {'auto_checkin_enabled'} or type(updates['auto_checkin_enabled']) is not bool:
                    raise AccountManagerError('自动签到设置必须为布尔开关', status_code=400)
                state['settings'].update(updates)
                _atomic_json(self.runtime_path, state)
            return dict(state['settings'])

    async def set_active(self, account_id):
        async with self.lock:
            if not any(a['id'] == account_id for a in self._load()):
                raise AccountManagerError('未找到 DuMate 账号', status_code=404)
            state = self._runtime()
            state['active_account_id'] = account_id
            _atomic_json(self.runtime_path, state)

    def configure_logging(self, logger):
        self.logger = logger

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
            state = self._runtime()
            return {'accounts': [{**{k: a.get(k) for k in ('id', 'nickname', 'profile_id')},
                                  'credits': state['accounts'].get(a['id'], {}).get('credits'),
                                  'checkin': state['accounts'].get(a['id'], {}).get('checkin')} for a in self._load()],
                    'settings': dict(state['settings']), 'active_account_id': state.get('active_account_id')}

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
            from codebuddy_proxy.dumate_gateway import CATALOGS
            CATALOGS.pop((str(self.root), ident), None)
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
            state = self._runtime()
            state['accounts'].pop(account_id, None)
            state['attempts'].pop(account_id, None)
            if state.get('active_account_id') == account_id:
                state['active_account_id'] = None
            _atomic_json(self.runtime_path, state)
            _atomic_json(self.path, remaining)
            self.tokens.pop(account_id, None)
            self.model_cache.pop(account_id, None)
            from codebuddy_proxy.dumate_gateway import CATALOGS
            CATALOGS.pop((str(self.root), account_id), None)

    async def _cloud_request(self, account_id, suffix, method='GET'):
        async with self.lock:
            account = next((a for a in self._load() if a['id'] == account_id), None)
            if not account:
                raise AccountManagerError('未找到 DuMate 账号', status_code=404)
            path = Path(account['source_dir'])
            data, profiles = _read_desktop(path)
            profile = next((p for p in profiles if p['profileId'] == account['profile_id']), None)
            if not profile or not account.get('identity') or _identity(profile) != account['identity']:
                raise AccountManagerError('DuMate 登录账号发生变化，请重新关联原账号', status_code=409)
            headers = _cloud_headers(_cookies(path, data, profile), path)
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                response = await client.request(method, CLOUD + suffix, headers=headers,
                                                **({'json': {}} if method == 'POST' else {}))
            if response.status_code in (301, 302, 401, 403):
                raise AccountManagerError('DuMate 登录状态已失效，请重新登录', status_code=409)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get('success') is not True or payload.get('code') not in (0, '0') or 'result' not in payload:
                raise ValueError('invalid DuMate result')
            return payload['result']
        except AccountManagerError:
            raise
        except (httpx.HTTPError, ValueError, TypeError):
            raise AccountManagerError('DuMate 请求失败或上游返回数据不完整', status_code=502) from None

    async def _record(self, account_id, kind, result):
        async with self.lock:
            if not any(a['id'] == account_id for a in self._load()):
                raise AccountManagerError('操作期间账号已被删除', status_code=404)
            state = self._runtime()
            state['accounts'].setdefault(account_id, {})[kind] = result
            _atomic_json(self.runtime_path, state)
        if self.logger:
            self.logger('dumate_account_operation', account_id=account_id, operation=kind, status=result.get('status'))

    def _reserve_checkin(self, account_id, day):
        self.runtime_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with sqlite3.connect(self.runtime_path.parent / 'checkin-attempts.sqlite3', timeout=10) as db:
                db.execute('CREATE TABLE IF NOT EXISTS attempts (account_id TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY (account_id, day))')
                cursor = db.execute('INSERT OR IGNORE INTO attempts(account_id, day) VALUES (?, ?)', (account_id, day))
                return cursor.rowcount == 1
        except sqlite3.Error:
            raise AccountManagerError('无法安全记录签到尝试，请稍后重试', status_code=503) from None

    async def credits(self, account_id):
        try:
            value = summarize_credits(await self._cloud_request(account_id, '/api/dumate/points/package/list?page=1&limit=100'))
        except (ValueError, TypeError):
            raise AccountManagerError('DuMate 积分响应格式不完整', status_code=502) from None
        await self._record(account_id, 'credits', value)
        return value

    async def checkin_status(self, account_id):
        value = await self._cloud_request(account_id, '/api/dumate/points/loginBonusInfo')
        days = value.get('signInDays') if isinstance(value, dict) else None
        try:
            valid_days = isinstance(days, list) and all(isinstance(day, str) and datetime.strptime(day, '%Y-%m-%d').date().isoformat() == day for day in days)
        except ValueError:
            valid_days = False
        if not valid_days:
            result = {'status': 'unknown', 'message': '上游签到状态不完整', 'checked_at': time.time()}
        else:
            result = {'status': 'checked' if _today() in days else 'unchecked', 'checked_at': time.time()}
        await self._record(account_id, 'checkin', result)
        return result

    async def checkin(self, account_id, auto=False):
        async with self.checkin_lock:
            before = await self.checkin_status(account_id)
            if before['status'] != 'unchecked':
                return before
            today = _today()
            async with self.lock:
                state = self._runtime()
                if auto and not state['settings']['auto_checkin_enabled']:
                    return {'status': 'unknown', 'message': '自动签到已关闭', 'checked_at': time.time()}
                if state['attempts'].get(account_id) == today:
                    return {'status': 'unknown', 'message': '今日已尝试签到但结果未确认，请稍后查询状态', 'checked_at': time.time()}
                if not await asyncio.to_thread(self._reserve_checkin, account_id, today):
                    return {'status': 'unknown', 'message': '今日已尝试签到但结果未确认，请稍后查询状态', 'checked_at': time.time()}
                # Persist before network I/O: an uncertain POST must not be replayed after restart.
                state['attempts'][account_id] = today
                state['accounts'].setdefault(account_id, {}).pop('credits', None)
                _atomic_json(self.runtime_path, state)
            try:
                accepted = await self._cloud_request(account_id, '/api/dumate/points/loginBonus', 'POST')
                after = await self.checkin_status(account_id)
                if accepted is True and after['status'] == 'checked':
                    return {**after, 'message': '签到成功，上游已确认'}
            except AccountManagerError:
                pass
            result = {'status': 'unknown', 'message': '签到结果未确认，请稍后查询状态', 'checked_at': time.time()}
            await self._record(account_id, 'checkin', result)
            return result

    async def run_pending(self):
        snapshot = await self.snapshot()
        if not snapshot['settings']['auto_checkin_enabled']:
            return
        for account in snapshot['accounts']:
            if not (await self.settings())['auto_checkin_enabled']:
                return
            previous = account.get('checkin') or {}
            checked_at = previous.get('checked_at', 0)
            if isinstance(checked_at, (int, float)) and checked_at > 0:
                if previous.get('status') == 'checked' and _today(checked_at) == _today():
                    continue
                if time.time() - checked_at < 300:
                    continue
            try:
                await self.checkin(account['id'], auto=True)
            except AccountManagerError as exc:
                if self.logger:
                    self.logger('dumate_auto_checkin_error', account_id=account['id'], error_type=type(exc).__name__)

    async def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._loop())

    async def _loop(self):
        while True:
            try:
                await self.run_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self.logger:
                    self.logger('dumate_scheduler_error', error_type=type(exc).__name__)
            await asyncio.sleep(60)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None

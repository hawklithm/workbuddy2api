"""Explicit links to a CodeArts Agent desktop account; credentials stay in the IDE."""
from __future__ import annotations

import asyncio
import base64
import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy.codearts_regions import (
    MAINLAND, STATIONS, identity_for, normalize_station, station_of_desktop_session, station_of_record,
)

BEIJING = timezone(timedelta(hours=8))


def _today(now=None):
    return datetime.fromtimestamp(time.time() if now is None else now, BEIJING).date().isoformat()

SECRET_KEY = 'secret://{"extensionId":"huaweicloud.authentication","key":"HuaweiCloudSession"}'


def desktop_dir():
    explicit = os.environ.get('CODEARTS_USER_DATA')
    if explicit:
        return Path(explicit).expanduser()
    if sys.platform != 'win32' or not os.environ.get('APPDATA'):
        raise AccountManagerError('当前平台暂不支持读取 CodeArts 桌面登录态', status_code=409)
    return Path(os.environ['APPDATA']) / 'codearts-agent'


def _unprotect(data):
    if sys.platform != 'win32':
        raise AccountManagerError('当前平台暂不支持解密 CodeArts 桌面登录态', status_code=409)
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    crypt = ctypes.windll.crypt32.CryptUnprotectData
    crypt.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                      ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    crypt.restype = wintypes.BOOL
    if not crypt(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result)):
        raise AccountManagerError('无法解密 CodeArts 桌面登录态，请使用登录桌面的系统账号', status_code=409)
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))


def _read_desktop(path):
    try:
        path = Path(path)
        state = json.loads((path / 'Local State').read_text(encoding='utf-8-sig'))
        encrypted_key = base64.b64decode(state['os_crypt']['encrypted_key'], validate=True)
        if not encrypted_key.startswith(b'DPAPI'):
            raise ValueError('unsupported key format')
        key = _unprotect(encrypted_key[5:])
        db_path = path / 'User' / 'globalStorage' / 'state.vscdb'
        with sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5) as db:
            row = db.execute('SELECT value FROM ItemTable WHERE key=?', (SECRET_KEY,)).fetchone()
        if row is None:
            raise ValueError('missing session')
        wrapped = json.loads(row[0])
        raw = bytes(wrapped['data'])
        if wrapped.get('type') != 'Buffer' or raw[:3] != b'v10' or len(raw) < 31 or len(key) != 32:
            raise ValueError('unsupported secret format')
        session = json.loads(AESGCM(key).decrypt(raw[3:15], raw[15:], None))
        if not isinstance(session, dict):
            raise ValueError('invalid session')
        return session
    except AccountManagerError:
        raise
    except Exception:
        raise AccountManagerError('无法读取 CodeArts 桌面登录态，请在官方客户端登录后重试', status_code=409) from None


def _row_station(account):
    value = account.get('station')
    if value is None:
        return MAINLAND
    if not isinstance(value, str) or value not in STATIONS:
        raise AccountManagerError('CodeArts 账号数据损坏', status_code=503)
    return value


def _credential_station(session):
    value = session.get('station')
    if value is None:
        return MAINLAND
    if not isinstance(value, str) or value not in STATIONS:
        raise AccountManagerError('CodeArts 登录凭据站点无效，请重新登录', status_code=409)
    return value


def _identity(session, station=MAINLAND):
    domain = session.get('domainId')
    account = session.get('account')
    user = account.get('id') if isinstance(account, dict) else None
    if not isinstance(domain, str) or not domain.strip() or not isinstance(user, str) or not user.strip():
        raise AccountManagerError('CodeArts 登录态缺少稳定账号身份，请重新登录', status_code=409)
    return identity_for(station, domain, user)


def _validated_session(session, station=MAINLAND):
    identity = _identity(session, station)
    if any(not isinstance(session.get(k), str) or not session[k] for k in ('accessKey', 'secretKey', 'securitytoken')):
        raise AccountManagerError('CodeArts 登录凭据不完整，请重新登录', status_code=409)
    try:
        expiry = datetime.fromisoformat(session['expires_at'].replace('Z', '+00:00'))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        if expiry.timestamp() <= time.time():
            raise ValueError()
    except (KeyError, ValueError, TypeError, OverflowError):
        raise AccountManagerError('CodeArts 登录凭据已过期或有效期未知，请在官方客户端重新登录', status_code=409) from None
    return identity


@contextmanager
def _oauth_storage_lock(root):
    directory = Path(root) / 'codearts' / 'oauth'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(directory / 'refresh-lock.sqlite', timeout=0)
    try:
        try:
            db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError:
            raise AccountManagerError('CodeArts 凭据正在使用，请稍后重试', status_code=503) from None
        yield
    finally:
        db.close()


class CodeArtsAccounts:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / 'codearts' / 'accounts.json'
        self.lock = asyncio.Lock()
        self.checkin_lock = asyncio.Lock()
        self.runtime_path = self.root / 'codearts' / 'runtime.json'
        self.task = None
        self.renewal_task = None
        self.logger = None
        self._next_check = {}
        self._renew_schedule = {}
        self._renew_retry = {}
        self._pending_notices = set()
        self.login_jobs = {}

    def _runtime(self):
        if not self.runtime_path.exists():
            return {'settings': {'auto_checkin_enabled': False}, 'accounts': {}}
        try:
            state = json.loads(self.runtime_path.read_text(encoding='utf-8'))
            if (not isinstance(state, dict) or not isinstance(state.get('settings'), dict)
                    or type(state['settings'].get('auto_checkin_enabled')) is not bool
                    or not isinstance(state.get('accounts'), dict)):
                raise ValueError()
            return state
        except (OSError, ValueError, TypeError):
            raise AccountManagerError('CodeArts 自动签到状态文件损坏', status_code=503) from None

    async def settings(self, updates=None):
        async with self.lock:
            state = self._runtime()
            if updates is not None:
                if (not isinstance(updates, dict) or set(updates) != {'auto_checkin_enabled'}
                        or type(updates['auto_checkin_enabled']) is not bool):
                    raise AccountManagerError('自动签到设置必须为布尔开关', status_code=400)
                state['settings'].update(updates)
                _atomic_json(self.runtime_path, state)
            return dict(state['settings'])

    def configure_logging(self, logger):
        self.logger = logger

    def _log_auth(self, stage, account_id, **fields):
        if self.logger:
            try:
                self.logger('codearts_credentials', stage=stage, account_id=account_id, **fields)
            except Exception:
                pass

    def _load(self):
        if not self.path.exists():
            return {'accounts': [], 'active_account_id': None}
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(value, dict) or not isinstance(value.get('accounts'), list):
                raise ValueError()
            if any(not isinstance(a, dict) or not all(isinstance(a.get(k), str) and a[k] for k in ('id', 'identity')) or (a.get('source') != 'oauth' and not a.get('source_dir')) for a in value['accounts']):
                raise ValueError()
            for a in value['accounts']:
                if a.get('station') is not None and (not isinstance(a['station'], str) or a['station'] not in STATIONS):
                    raise ValueError()
            return value
        except (OSError, ValueError, TypeError):
            raise AccountManagerError('CodeArts 账号数据损坏', status_code=503) from None

    def _auth_summary(self, account):
        source = 'oauth' if account.get('source') == 'oauth' else 'desktop'
        result = {'source': source, 'status': 'unavailable', 'expires_at': None}
        try:
            if source == 'oauth':
                from codebuddy_proxy.codearts_oauth import SecretStore
                session = SecretStore(self.root).read(account['identity'])
                station = _credential_station(session)
            else:
                session = _read_desktop(Path(account['source_dir']))
                station = station_of_desktop_session(session)
            if station != _row_station(account) or _identity(session, station) != account['identity']:
                return result
            expiry = datetime.fromisoformat(session['expires_at'].replace('Z', '+00:00'))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            result['expires_at'] = expiry.isoformat()
            if source == 'oauth' and session.get('refresh_pending'):
                rejected = session.get('refresh_error') == 'rejected'
                result['status'] = 'valid' if not rejected and expiry.timestamp() > time.time() else 'reauthorize'
                result['reason'] = 'rejected' if rejected else 'unconfirmed'
            elif expiry.timestamp() <= time.time():
                result['status'] = 'renewal_due' if source == 'oauth' else 'expired'
            else:
                result['status'] = 'valid'
            if source == 'oauth' and not session.get('refresh_pending') and time.monotonic() < self._renew_retry.get(account['id'], 0):
                result['reason'] = 'connection_retry'
        except (AccountManagerError, OSError, ValueError, TypeError, KeyError, OverflowError):
            pass
        return result

    async def snapshot(self):
        async with self.lock:
            state = self._load()
            runtime = self._runtime()
            return {'accounts': [{**{k: a.get(k) for k in ('id', 'nickname')},
                                  'station': _row_station(a),
                                  'checkin': runtime['accounts'].get(a['id'], {}).get('checkin'),
                                  'auth': self._auth_summary(a)}
                                 for a in state['accounts']],
                    'active_account_id': state.get('active_account_id'), 'settings': dict(runtime['settings'])}

    async def list_desktop_profiles(self):
        async with self.lock:
            path = desktop_dir()
            session = await asyncio.to_thread(_read_desktop, path)
            station = station_of_desktop_session(session)
            identity = _identity(session, station)
            account = session.get('account') if isinstance(session.get('account'), dict) else {}
            try:
                _validated_session(session, station)
                usable = True
            except AccountManagerError:
                usable = False
            linked_account = next((a for a in self._load()['accounts']
                                   if a['identity'] == identity and _row_station(a) == station), None)
            return {'profiles': [{'profile_id': identity, 'nickname': str(account.get('label') or 'CodeArts')[:100],
                                  'station': station,
                                  'usable': usable, 'linked': linked_account is not None,
                                  'linked_account_id': linked_account['id'] if linked_account else None}]}

    async def import_desktop(self, profile_id, account_id=None):
        async with self.lock:
            path = desktop_dir().resolve()
            session = await asyncio.to_thread(_read_desktop, path)
            station = station_of_desktop_session(session)
            identity = _validated_session(session, station)
            if profile_id != identity:
                raise AccountManagerError('CodeArts 桌面账号已变化，请刷新账号列表', status_code=409)
            state = self._load()
            existing = next((a for a in state['accounts'] if a['id'] == account_id), None) if account_id else None
            if account_id and (not existing or existing['identity'] != identity):
                raise AccountManagerError('CodeArts 登录账号与已关联账号不一致', status_code=409)
            if any(a['identity'] == identity and a['id'] != account_id for a in state['accounts']):
                raise AccountManagerError('该 CodeArts 账号已关联，请使用重新关联', status_code=409)
            record_id = account_id or identity
            account = session.get('account') if isinstance(session.get('account'), dict) else {}
            row = {'id': record_id, 'identity': identity, 'source_dir': str(path), 'station': station,
                   'nickname': str(account.get('label') or 'CodeArts')[:100]}
            state['accounts'] = [a for a in state['accounts'] if a['id'] != record_id] + [row]
            _atomic_json(self.path, state)
            from codebuddy_proxy.codearts_gateway import CATALOGS
            CATALOGS.pop((str(self.root), record_id), None)
            return {'account_id': record_id}

    async def start_login(self, account_id=None, station=None):
        from codebuddy_proxy.codearts_oauth import LoginFlow, SecretStore
        if station is not None:
            station = normalize_station(station)
        async with self.lock:
            state = self._load()
            if account_id:
                existing = next((a for a in state['accounts'] if a['id'] == account_id), None)
                if not existing:
                    raise AccountManagerError('未找到 CodeArts 账号', status_code=404)
                selected = station if station is not None else _row_station(existing)
            else:
                selected = station if station is not None else MAINLAND
            async def save(credentials, domain, user, label):
                identity = identity_for(selected, domain, user)
                async with self.lock:
                    state = self._load()
                    old = next((a for a in state['accounts'] if a['id'] == account_id), None) if account_id else None
                    if account_id and not old:
                        raise AccountManagerError('原账号已删除，请重新发起登录', status_code=404)
                    matched = next((a for a in state['accounts'] if a['identity'] == identity), None)
                    record_id = matched['id'] if matched else identity
                    if account_id and record_id != account_id:
                        self._log_auth('authorized_different_account', account_id,
                                       existing_account=matched is not None)
                    credentials.update(domainId=domain, account={'id': user}, station=selected)
                    with _oauth_storage_lock(self.root):
                        SecretStore(self.root).write(identity, credentials)
                        row = {'id': record_id, 'identity': identity, 'source': 'oauth', 'nickname': label,
                               'station': selected}
                        state['accounts'] = [a for a in state['accounts'] if a['id'] != record_id] + [row]
                        _atomic_json(self.path, state)
                    self._pending_notices = {n for n in self._pending_notices if n[0] != record_id}
                    from codebuddy_proxy.codearts_gateway import CATALOGS
                    CATALOGS.pop((str(self.root), record_id), None)
                    return record_id
            flow = LoginFlow(save, logger=self.logger, station=selected)
            await flow.start()
            self.login_jobs = {k: v for k, v in self.login_jobs.items() if v.status == 'pending'}
            self.login_jobs[flow.id] = flow
            return {'job_id': flow.id, 'authorization_url': flow.authorization_url, 'expires_in': 300}

    async def login_job(self, job_id, cancel=False):
        flow = self.login_jobs.get(job_id)
        if flow is None:
            raise AccountManagerError('登录任务不存在或已过期', status_code=404)
        if cancel:
            await flow.finish('cancelled', '登录已取消')
        return flow.snapshot()

    async def _oauth_credentials(self, account, force=False, expected_expiry=None):
        from codebuddy_proxy.codearts_oauth import SecretStore, exchange
        store = SecretStore(self.root)
        # SQLite's exclusive writer lock serializes token rotation across proxy processes.
        with _oauth_storage_lock(self.root):
            session = store.read(account['identity'])
            station = _credential_station(session)
            if station != _row_station(account):
                raise AccountManagerError('CodeArts 登录账号站点与已关联账号不一致，请重新登录', status_code=409)
            if _identity(session, station) != account['identity']:
                raise AccountManagerError('CodeArts 登录账号身份不一致，请重新登录', status_code=409)
            if session.get('refresh_pending'):
                rejected = session.get('refresh_error') == 'rejected'
                if not rejected:
                    try:
                        _validated_session(session, station)
                    except AccountManagerError:
                        pass
                    else:
                        notice = (account['id'], session.get('expires_at'), 'usable')
                        if notice not in self._pending_notices:
                            self._pending_notices.add(notice)
                            self._log_auth('renewal_unconfirmed_usable', account['id'], expires_at=session.get('expires_at'))
                        return {k: session[k] for k in ('accessKey', 'secretKey', 'securitytoken', 'domainId', 'expires_at')} | {'domain_id': session['domainId'], 'station': station}
                notice = (account['id'], session.get('expires_at'), 'rejected' if rejected else 'expired')
                if notice not in self._pending_notices:
                    self._pending_notices.add(notice)
                    self._log_auth('renewal_rejected' if rejected else 'renewal_unconfirmed', account['id'])
                raise AccountManagerError('CodeArts 刷新令牌已被授权服务拒绝，请重新登录' if rejected else 'CodeArts 续期结果未确认，请重新登录', status_code=409)
            if force and expected_expiry != session.get('expires_at'):
                force = False
                self._renew_schedule.pop(account['id'], None)
                self._log_auth('renewal_already_updated', account['id'])
            try:
                expiry = datetime.fromisoformat(session['expires_at'].replace('Z', '+00:00')).timestamp()
            except (KeyError, ValueError, TypeError, OverflowError):
                raise AccountManagerError('CodeArts 凭据有效期无效，请重新登录', status_code=409) from None
            if (force or expiry <= time.time() + 60) and time.monotonic() >= self._renew_retry.get(account['id'], 0):
                self._log_auth('renewal_started', account['id'], trigger='background' if force else 'request')
                session['refresh_pending'] = True
                session['station'] = station
                store.write(account['identity'], session)
                try:
                    refreshed = await exchange(None, session['verifier'], session['private'], 0, refresh_token=session['refresh_token'])
                    refreshed.update(domainId=session['domainId'], account=session['account'], station=station)
                    store.write(account['identity'], refreshed)
                except BaseException as exc:
                    retryable = getattr(exc, 'safe_to_retry', False) is True
                    rejected = (getattr(exc, 'upstream_status', None) in (400, 401, 403)
                                and getattr(exc, 'upstream_code', None) in ('invalid_grant', 'STS5.1806'))
                    if retryable:
                        session.pop('refresh_pending', None)
                        store.write(account['identity'], session)
                        self._renew_retry[account['id']] = time.monotonic() + 60
                    elif rejected:
                        session['refresh_error'] = 'rejected'
                        store.write(account['identity'], session)
                    self._log_auth('renewal_failed', account['id'], error_type=type(exc).__name__, cause_type=getattr(exc, 'cause_type', None), failure_phase=getattr(exc, 'failure_phase', None), upstream_status=getattr(exc, 'upstream_status', None), upstream_code=getattr(exc, 'upstream_code', None), retryable=retryable, result_uncertain=not (retryable or rejected), rejected=rejected)
                    if not isinstance(exc, Exception) or rejected or expiry <= time.time():
                        raise
                    if retryable:
                        self._log_auth('renewal_retry_scheduled', account['id'], retry_seconds=60)
                    else:
                        self._pending_notices.add((account['id'], session.get('expires_at'), 'usable'))
                        self._log_auth('renewal_unconfirmed_usable', account['id'], expires_at=session.get('expires_at'))
                    _validated_session(session, station)
                    return {k: session[k] for k in ('accessKey', 'secretKey', 'securitytoken', 'domainId', 'expires_at')} | {'domain_id': session['domainId'], 'station': station}
                self._log_auth('renewal_succeeded', account['id'])
                self._renew_retry.pop(account['id'], None)
                self._renew_schedule.pop(account['id'], None)
                self._pending_notices = {n for n in self._pending_notices if n[0] != account['id']}
                session = refreshed
            elif expiry <= time.time():
                raise AccountManagerError('CodeArts 凭据已过期，正在等待安全重试续期', status_code=503)
            _validated_session(session, station)
            return {k: session[k] for k in ('accessKey', 'secretKey', 'securitytoken', 'domainId', 'expires_at')} | {'domain_id': session['domainId'], 'station': station}

    async def get(self, account_id):
        async with self.lock:
            records = self._load()['accounts']
            account = records[0] if not account_id and len(records) == 1 else next((a for a in records if a['id'] == account_id), None)
            if not account:
                raise AccountManagerError('请选择 CodeArts 账号', status_code=404)
            return {k: account.get(k) for k in ('id', 'nickname')} | {'station': _row_station(account)}

    async def credentials(self, account_id):
        async with self.lock:
            records = self._load()['accounts']
            account = records[0] if not account_id and len(records) == 1 else next((a for a in records if a['id'] == account_id), None)
            if not account:
                raise AccountManagerError('请选择 CodeArts 账号', status_code=404)
            if account.get('source') == 'oauth':
                return await self._oauth_credentials(account)
            session = await asyncio.to_thread(_read_desktop, Path(account['source_dir']))
            station = station_of_desktop_session(session)
            if station != _row_station(account):
                raise AccountManagerError('CodeArts 桌面账号站点与已关联账号不一致，请重新关联原账号', status_code=409)
            if _validated_session(session, station) != account['identity']:
                raise AccountManagerError('CodeArts 桌面账号已变化，请重新关联原账号', status_code=409)
            return {k: session[k] for k in ('accessKey', 'secretKey', 'securitytoken', 'domainId', 'expires_at')} | {'domain_id': session['domainId'], 'station': station}

    async def delete(self, account_id):
        async with self.lock:
            state = self._load()
            remaining = [a for a in state['accounts'] if a['id'] != account_id]
            if len(remaining) == len(state['accounts']):
                raise AccountManagerError('未找到 CodeArts 账号', status_code=404)
            removed = next(a for a in state['accounts'] if a['id'] == account_id)
            state['accounts'] = remaining
            if state.get('active_account_id') == account_id:
                state['active_account_id'] = None
            if removed.get('source') == 'oauth':
                from codebuddy_proxy.codearts_oauth import SecretStore
                with _oauth_storage_lock(self.root):
                    _atomic_json(self.path, state)
                    SecretStore(self.root).delete(removed['identity'])
            else:
                _atomic_json(self.path, state)
            from codebuddy_proxy.codearts_gateway import CATALOGS
            CATALOGS.pop((str(self.root), account_id), None)

    async def set_active(self, account_id):
        async with self.lock:
            state = self._load()
            if not any(a['id'] == account_id for a in state['accounts']):
                raise AccountManagerError('未找到 CodeArts 账号', status_code=404)
            state['active_account_id'] = account_id
            _atomic_json(self.path, state)

    async def _record_checkin(self, account_id, result):
        async with self.lock:
            if not any(a['id'] == account_id for a in self._load()['accounts']):
                raise AccountManagerError('操作期间账号已被删除', status_code=404)
            runtime = self._runtime()
            runtime['accounts'].setdefault(account_id, {})['checkin'] = result
            _atomic_json(self.runtime_path, runtime)
        if self.logger:
            try:
                self.logger('codearts_account_checkin', account_id=account_id, status=result.get('status'))
            except Exception:
                pass

    async def checkin_status(self, account_id):
        from fastapi import HTTPException
        from codebuddy_proxy.codearts_gateway import checkin_status_for_account
        try:
            result = await checkin_status_for_account(self, account_id)
        except HTTPException as exc:
            raise AccountManagerError('CodeArts 签到状态查询失败，请检查登录或网络', status_code=exc.status_code) from None
        await self._record_checkin(account_id, result)
        return result

    def _reserve_checkin(self, account_id, campaign_id, day):
        self.runtime_path.parent.mkdir(parents=True, exist_ok=True)
        key = uuid.uuid4().hex
        try:
            with sqlite3.connect(self.runtime_path.parent / 'checkin-attempts.sqlite3', timeout=10) as db:
                db.execute('CREATE TABLE IF NOT EXISTS attempts (account_id TEXT NOT NULL, campaign_id INTEGER NOT NULL, day TEXT NOT NULL, idempotency_key TEXT NOT NULL, PRIMARY KEY(account_id, campaign_id, day))')
                cursor = db.execute('INSERT OR IGNORE INTO attempts(account_id,campaign_id,day,idempotency_key) VALUES(?,?,?,?)',
                                    (account_id, campaign_id, day, key))
                return key if cursor.rowcount == 1 else None
        except sqlite3.Error:
            raise AccountManagerError('无法安全记录 CodeArts 签到尝试', status_code=503) from None

    async def checkin(self, account_id, auto=False):
        from codebuddy_proxy.codearts_gateway import _open
        async with self.checkin_lock:
            async with self.lock:
                records = self._load()['accounts']
                account = records[0] if not account_id and len(records) == 1 else next((a for a in records if a['id'] == account_id), None)
                station = _row_station(account) if account else MAINLAND
            if station != MAINLAND:
                result = {'status': 'unsupported', 'message': '国际站暂不支持每日签到',
                          'checked_at': time.time(), 'campaign_id': None, 'claimable': False}
                await self._record_checkin(account_id, result)
                return result
            before = await self.checkin_status(account_id)
            campaign = before.get('campaign_id')
            if (before.get('status') != 'unchecked' or before.get('claimable') is not True
                    or type(campaign) is not int or campaign <= 0):
                return before
            day = _today()
            checked_at = before.get('checked_at')
            if type(checked_at) not in (int, float) or not 0 < checked_at < float('inf') or _today(checked_at) != day:
                return {'status': 'unknown', 'message': '签到状态已过期，请重新查询', 'checked_at': time.time()}
            async with self.lock:
                if auto and not self._runtime()['settings']['auto_checkin_enabled']:
                    return {'status': 'unknown', 'message': '自动签到已关闭', 'checked_at': time.time()}
                key = await asyncio.to_thread(self._reserve_checkin, account_id, campaign, day)
            if key is None:
                return {'status': 'unknown', 'message': '今日已尝试领取，结果未确认；请查询状态', 'checked_at': time.time()}
            try:
                credentials = await self.credentials(account_id)
                client, response = await _open(credentials, 'POST', '/v1/ops/claim',
                                               {'campaignId': campaign, 'idempotentKey': key, 'channel': 'IDE'},
                                               extra={'agent-type': 'PromptCenter'})
                try:
                    await response.aread()
                finally:
                    await response.aclose()
                    await client.aclose()
                after = await self.checkin_status(account_id)
                if after.get('status') == 'checked' and after.get('campaign_id') == campaign:
                    return after
            except Exception:
                pass
            result = {'status': 'unknown', 'message': '领取结果未确认，请稍后查询状态', 'checked_at': time.time()}
            await self._record_checkin(account_id, result)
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
            if time.monotonic() < self._next_check.get(account['id'], 0):
                continue
            self._next_check[account['id']] = time.monotonic() + 300
            try:
                await self.checkin(account['id'], auto=True)
            except AccountManagerError as exc:
                if self.logger:
                    try:
                        self.logger('codearts_auto_checkin_error', account_id=account['id'], error_type=type(exc).__name__)
                    except Exception:
                        pass

    async def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._loop())
        if self.renewal_task is None:
            self.renewal_task = asyncio.create_task(self._renewal_loop())

    async def run_renewals(self):
        from codebuddy_proxy.codearts_oauth import SecretStore
        async with self.lock:
            accounts = [a for a in self._load()['accounts'] if a.get('source') == 'oauth']
        active_ids = {a['id'] for a in accounts}
        self._renew_schedule = {k: v for k, v in self._renew_schedule.items() if k in active_ids}
        self._renew_retry = {k: v for k, v in self._renew_retry.items() if k in active_ids}
        self._pending_notices = {n for n in self._pending_notices if n[0] in active_ids}
        for account in accounts:
            try:
                async with self.lock:
                    current = next((a for a in self._load()['accounts'] if a['id'] == account['id'] and a.get('source') == 'oauth' and a['identity'] == account['identity']), None)
                    if not current:
                        continue
                    session = SecretStore(self.root).read(current['identity'])
                    if session.get('refresh_pending'):
                        continue
                    expiry_text = session['expires_at']
                    expiry = datetime.fromisoformat(expiry_text.replace('Z', '+00:00')).timestamp()
                    scheduled = self._renew_schedule.get(current['id'])
                    if not scheduled or scheduled[0] != expiry_text:
                        remaining = expiry - time.time()
                        delay = max(0, min(max(1800, min(7200, remaining / 2)), remaining - 60))
                        scheduled = (expiry_text, time.monotonic() + delay)
                        self._renew_schedule[current['id']] = scheduled
                        self._log_auth('renewal_scheduled', current['id'], delay_seconds=round(delay), expires_at=expiry_text)
                    if time.monotonic() >= max(scheduled[1], self._renew_retry.get(current['id'], 0)):
                        await self._oauth_credentials(current, force=True, expected_expiry=expiry_text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._renew_retry[account['id']] = time.monotonic() + 60
                self._log_auth('renewal_scheduler_error', account['id'], error_type=type(exc).__name__, retry_seconds=60)

    async def _renewal_loop(self):
        while True:
            try:
                await self.run_renewals()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log_auth('renewal_scheduler_error', None, error_type=type(exc).__name__, retry_seconds=60)
            await asyncio.sleep(60)

    async def _loop(self):
        while True:
            try:
                await self.run_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self.logger:
                    try:
                        self.logger('codearts_scheduler_error', error_type=type(exc).__name__)
                    except Exception:
                        pass
            await asyncio.sleep(60)

    async def close(self):
        for flow in self.login_jobs.values():
            await flow.finish('cancelled', '服务已关闭')
        self.login_jobs.clear()
        if self.renewal_task is not None:
            self.renewal_task.cancel()
            try:
                await self.renewal_task
            except asyncio.CancelledError:
                pass
            self.renewal_task = None
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None

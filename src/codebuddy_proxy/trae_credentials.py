"""Renew only proxy-owned Trae credentials, preserving device identity."""
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import httpx
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json

logger = logging.getLogger(__name__)


class TraeAccountUnavailable(ValueError):
    pass


def validate_host(accounts, auth):
    """每次读盘后校验区域，续期前也不能信任被替换的凭据文件。"""
    # 1. 仅允许本区域账号服务接收令牌。
    expected = getattr(accounts, 'account_host', None)
    host = getattr(auth.creds, 'host', None)
    region = str(getattr(auth.creds, 'region', '')).upper()
    if (expected and (host != expected or region == 'CN')) or (not expected and host == 'https://grow-normal.trae.ai'):
        raise TraeAccountUnavailable('Trae account region mismatch')


def clear_auth_state(accounts, account_id):
    from codebuddy_proxy.session_routing import SessionRouting
    from codebuddy_proxy.model_routing import failover_state
    # 1. 国际账号独立选路，无国内冷却状态需要恢复。
    if getattr(accounts, 'directory', None) == 'trae-global':
        return
    SessionRouting(accounts.root.parent).clear_auth('trae', account_id)
    failover_state.clear_auth(accounts.root.parent, 'trae', account_id)


def _expired(value):
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.timestamp() <= time.time()
    except (AttributeError, ValueError, TypeError, OverflowError):
        return True


def access_refresh_due(auth):
    try:
        expiry = datetime.fromisoformat(auth.creds.expired_at.replace('Z', '+00:00')).timestamp()
        remaining = expiry - time.time()
        if remaining <= 86400:
            return True
        if auth.creds.token_release_at:
            released = datetime.fromisoformat(auth.creds.token_release_at.replace('Z', '+00:00')).timestamp()
            return remaining < (expiry - released) / 3
        return False
    except (AttributeError, ValueError, TypeError, OverflowError):
        return True


def renew_owned_account(accounts, record, auth):
    """Serialize rotation across processes and retain an uncertain-result marker."""
    path = accounts._path(record['id']) / 'credentials.json'
    marker = path.with_name('refresh-pending.json')
    lock_path = accounts.root / 'refresh-lock.sqlite3'
    with sqlite3.connect(lock_path, timeout=10) as db:
        db.execute('CREATE TABLE IF NOT EXISTS refresh_lock (id INTEGER PRIMARY KEY)')
        db.execute('BEGIN IMMEDIATE')
        auth.load()
        validate_host(accounts, auth)
        if auth.creds.user_id != record['uid']:
            raise TraeAccountUnavailable('账号身份不一致，请重新登录')
        if marker.exists():
            if auth.token_valid(margin_sec=0):
                return auth.creds.jwt
            raise TraeAccountUnavailable('Trae 续期结果未确认，请重新登录')
        if auth.token_valid() and not access_refresh_due(auth):
            return auth.creds.jwt
        if not access_refresh_due(auth):
            try:
                token = auth.get_jwt()
                current = json.loads(path.read_text(encoding='utf-8'))
                current['auth'].update(jwt=auth.creds.jwt, jwt_exp=auth.creds.jwt_exp)
                _atomic_json(path, current)
                try:
                    clear_auth_state(accounts, record['id'])
                except Exception as exc:
                    logger.warning('Trae routing recovery failed: account_id=%.8s error_type=%s', record['id'], type(exc).__name__)
                return token
            except Exception as exc:
                logger.warning('Trae JWT renewal failed: account_id=%.8s error_type=%s', record['id'], type(exc).__name__)
                if auth.token_valid(margin_sec=0):
                    return auth.creds.jwt
                raise TraeAccountUnavailable('Trae JWT 暂时不可用') from None
        if not auth.creds.refresh_token or _expired(auth.creds.refresh_expired_at):
            if auth.token_valid(margin_sec=0):
                return auth.creds.jwt
            raise TraeAccountUnavailable('Trae 登录态已过期，请重新登录')
        if not auth.private_key:
            if auth.token_valid(margin_sec=0):
                return auth.creds.jwt
            raise TraeAccountUnavailable('Trae 设备密钥缺失，请重新登录')
        original = json.loads(path.read_text(encoding='utf-8'))
        _atomic_json(marker, {'status': 'pending'})
        try:
            auth.http.headers['x-cloudide-token'] = auth.creds.token
            result = auth.exchange_refresh_token()
            from buddy_agent_auth.providers.trae.login import _iso_from_ms_or_iso
            auth.creds.expired_at = _iso_from_ms_or_iso(result.get('TokenExpireAt'), result.get('TokenExpireDuration'))
            duration = result.get('TokenExpireDuration')
            if _expired(auth.creds.expired_at) and type(duration) in (int, float) and 0 < duration <= 366 * 86400 * 1000:
                auth.creds.expired_at = (datetime.now(timezone.utc) + timedelta(milliseconds=duration)).isoformat()
            if not result.get('Token') or not result.get('RefreshToken') or _expired(auth.creds.expired_at) or _expired(auth.creds.refresh_expired_at):
                raise ValueError('incomplete renewal result')
            if not auth.creds.jwt_exp:
                auth.creds.jwt_exp = datetime.fromisoformat(auth.creds.expired_at.replace('Z', '+00:00')).timestamp()
            current = json.loads(path.read_text(encoding='utf-8'))
            if current != original:
                raise ValueError('credentials changed during renewal')
            current_auth = current.setdefault('auth', {})
            current_auth.update(token=auth.creds.token, refreshToken=auth.creds.refresh_token,
                                expiredAt=auth.creds.expired_at, refreshExpiredAt=auth.creds.refresh_expired_at,
                                tokenReleaseAt=datetime.now(timezone.utc).isoformat(),
                                jwt=auth.creds.jwt, jwt_exp=auth.creds.jwt_exp)
            _atomic_json(path, current)
            marker.unlink()
            try:
                clear_auth_state(accounts, record['id'])
            except Exception as exc:
                logger.warning('Trae routing recovery failed: account_id=%.8s error_type=%s', record['id'], type(exc).__name__)
            logger.info('Trae credentials renewed: account_id=%.8s', record['id'])
            return auth.creds.jwt
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            marker.unlink(missing_ok=True)
            logger.warning('Trae renewal connection failed: account_id=%.8s', record['id'])
            if auth.token_valid(margin_sec=0):
                return auth.creds.jwt
            raise TraeAccountUnavailable('Trae 续期连接失败，暂时无法使用该账号') from None
        except Exception as exc:
            logger.warning('Trae renewal result uncertain: account_id=%.8s error_type=%s', record['id'], type(exc).__name__)
            raise TraeAccountUnavailable('Trae 续期结果未确认，请重新登录') from None

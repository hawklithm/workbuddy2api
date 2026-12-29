"""Isolated CodeArts browser OAuth credentials; never mutates the desktop client.

Protocol informed by CodeArts2API (Apache-2.0), see THIRD_PARTY_NOTICES.txt.
"""
from __future__ import annotations

import asyncio
import base64
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

from codebuddy_proxy.codearts_regions import (
    IDENTITY_URL, MAINLAND, TOKEN_URL, config as station_config, login_url, normalize_station,
)

PORTAL = station_config(MAINLAND)['portal']
CALLBACK = '/oauth/callback'


def _b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode('ascii')


def _compact(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode()


def new_material():
    verifier = secrets.token_hex(64)
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode('ascii')
    return verifier, _b64(hashlib.sha256(verifier.encode()).digest()), private


def dpop(private, token_url=TOKEN_URL):
    key = serialization.load_pem_private_key(private.encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError('invalid DPoP key')
    pub = key.public_key().public_numbers()
    jwk = {'kty':'EC','crv':'P-256','x':_b64(pub.x.to_bytes(32,'big')),'y':_b64(pub.y.to_bytes(32,'big'))}
    header = {'alg':'ES256','typ':'dpop+jwt','jwk':jwk}
    payload = {'htm':'POST','htu':token_url,'iat':int(time.time()),'jti':secrets.token_hex(32)}
    text = _b64(_compact(header)) + '.' + _b64(_compact(payload))
    signature = key.sign(text.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(signature)
    return text + '.' + _b64(r.to_bytes(32,'big') + s.to_bytes(32,'big'))


def _protect_windows(raw):
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buf = ctypes.create_string_buffer(raw)
    source, result = Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), Blob()
    api = ctypes.windll.crypt32.CryptProtectData
    api.argtypes = [ctypes.POINTER(Blob), ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
                    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    api.restype = wintypes.BOOL
    if not api(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise AccountManagerError('无法保护 CodeArts 登录凭据', status_code=503)
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))


class SecretStore:
    def __init__(self, root):
        self.directory = Path(root) / 'codearts' / 'oauth'

    def _key(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.directory / '.key'
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'wb') as file:
                file.write(os.urandom(32))
        key = path.read_bytes()
        if len(key) != 32:
            raise AccountManagerError('CodeArts 本地加密密钥无效，请重新登录', status_code=503)
        return key

    def _path(self, ident):
        if not isinstance(ident, str) or len(ident) != 64 or any(c not in '0123456789abcdef' for c in ident):
            raise AccountManagerError('CodeArts 账号标识无效', status_code=400)
        return self.directory / (ident + '.json')

    def write(self, ident, value):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        raw = _compact(value)
        if sys.platform == 'win32':
            wrapped = {'format':'dpapi', 'ciphertext':base64.b64encode(_protect_windows(raw)).decode()}
        else:
            nonce = os.urandom(12)
            wrapped = {'format':'aesgcm', 'ciphertext':base64.b64encode(nonce + AESGCM(self._key()).encrypt(nonce, raw, ident.encode())).decode()}
        _atomic_json(self._path(ident), wrapped)
        if sys.platform != 'win32':
            os.chmod(self._path(ident), 0o600)

    def read(self, ident):
        try:
            obj = json.loads(self._path(ident).read_text(encoding='utf-8'))
            raw = base64.b64decode(obj['ciphertext'], validate=True)
            if obj['format'] == 'dpapi' and sys.platform == 'win32':
                from codebuddy_proxy.codearts_accounts import _unprotect
                plaintext = _unprotect(raw)
            elif obj['format'] == 'aesgcm' and sys.platform != 'win32':
                plaintext = AESGCM(self._key()).decrypt(raw[:12], raw[12:], ident.encode())
            else:
                raise ValueError('unsupported format')
            value = json.loads(plaintext)
            if not isinstance(value, dict):
                raise ValueError('invalid data')
            return value
        except AccountManagerError:
            raise
        except Exception:
            raise AccountManagerError('CodeArts 独立登录凭据无法解密，请重新登录', status_code=409) from None

    def delete(self, ident):
        try:
            self._path(ident).unlink()
        except FileNotFoundError:
            pass


async def exchange(code, verifier, private, port, refresh_token=None):
    form = {'client_id':'codearts-agent', 'code_verifier':verifier,
            'grant_type':'refresh_token' if refresh_token is not None else 'authorization_code'}
    if refresh_token is None:
        form.update(code=code, redirect_uri=f'http://127.0.0.1:{port}{CALLBACK}')
    else:
        form['refresh_token'] = refresh_token
    phase = 'prepare'
    response = None
    try:
        proof = dpop(private)
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            phase = 'request'
            response = await client.post(TOKEN_URL, data=form, headers={'DPoP':proof})
        response.raise_for_status()
        phase = 'response_parse'
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError('invalid token response')
        node = payload if isinstance(payload.get('credentials'), dict) else payload.get('result', {})
        if not isinstance(node, dict):
            raise ValueError('invalid token response')
        creds = node['credentials']
        result = {'accessKey':creds['access_key_id'], 'secretKey':creds['secret_access_key'],
                  'securitytoken':creds['security_token'], 'expires_at':creds['expiration'],
                  'refresh_token':node.get('refresh_token') or payload.get('refresh_token') or refresh_token,
                  'verifier':verifier, 'private':private}
        if any(not isinstance(result[k], str) or not result[k] for k in result):
            raise ValueError()
        expires = datetime.fromisoformat(result['expires_at'].replace('Z','+00:00'))
        if expires.tzinfo is None or expires.timestamp() <= time.time():
            raise ValueError()
        return result
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        error = AccountManagerError('无法连接 CodeArts 授权服务，将稍后重试', status_code=502)
        error.safe_to_retry = True
        error.cause_type, error.failure_phase = type(exc).__name__, 'connect'
        raise error from None
    except httpx.HTTPStatusError as exc:
        code = None
        try:
            data = exc.response.json()
            value = data.get('error_code') or data.get('error') if isinstance(data, dict) else None
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value):
                code = value
        except (ValueError, TypeError):
            pass
        status = exc.response.status_code
        error = AccountManagerError(f'CodeArts 授权服务返回 HTTP {status}' + (f' ({code})' if code else ''), status_code=502)
        error.upstream_status, error.upstream_code = status, code
        error.cause_type, error.failure_phase = type(exc).__name__, 'http_response'
        raise error from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        error = AccountManagerError('CodeArts 授权或续期结果未确认', status_code=502)
        error.cause_type = type(exc).__name__
        error.failure_phase = 'transport' if isinstance(exc, httpx.HTTPError) else phase
        error.upstream_status = response.status_code if response is not None else None
        raise error from None


async def identify(credentials, station=MAINLAND):
    from codebuddy_proxy.codearts_gateway import sign_request, base_headers
    station = normalize_station(station)
    try:
        if station != MAINLAND:
            # International credentials are only ever sent to their own station's signed endpoint.
            url = station_config(station)['snap'] + '/snap-manager/v1/current/user'
            headers = sign_request(credentials, 'GET', url, headers=base_headers(credentials))
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                response = await client.get(url, headers=headers)
            response.raise_for_status()
            data = response.json()
            user = data.get('data') if isinstance(data, dict) and isinstance(data.get('data'), dict) else data
            if not isinstance(user, dict):
                raise ValueError()
            domain, uid = user.get('domain_id'), user.get('user_id')
            label = user.get('user_name') or 'CodeArts'
        else:
            headers = sign_request(credentials, 'GET', IDENTITY_URL, headers=base_headers(credentials))
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                response = await client.get(IDENTITY_URL, headers=headers)
            response.raise_for_status()
            data = response.json()
            user = data.get('user')
            if isinstance(user, dict):
                domain, uid = user['domain_id'], user['id']
                label = user.get('name') or 'CodeArts'
            else:
                domain, uid, urn = data['account_id'], data['principal_id'], data['principal_urn']
                if not isinstance(urn, str) or not urn:
                    raise ValueError()
                label = urn.rsplit(':', 1)[-1].split('/', 1)[-1] or 'CodeArts'
                if isinstance(uid, str) and ':' in uid:
                    url = station_config(station)['snap'] + '/snap-manager/v1/current/user'
                    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                        extra = await client.get(url, headers=sign_request(credentials, 'GET', url, headers=base_headers(credentials)))
                    extra.raise_for_status()
                    uid = extra.json()['user_id']
        if not isinstance(domain, str) or not domain.strip() or not isinstance(uid, str) or not uid.strip():
            raise ValueError()
        return domain.strip(), uid.strip(), str(label)[:100]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise AccountManagerError('无法确认 CodeArts 账号身份，登录未保存', status_code=502) from None


class LoginFlow:
    def __init__(self, on_success, logger=None, station=MAINLAND):
        self.on_success = on_success
        self.logger = logger
        self.station = normalize_station(station)
        self.id = secrets.token_hex(16)
        self.verifier, self.challenge, self.private = new_material()
        self.status, self.message = 'pending', ''
        self.account_id = None
        self.server = self.task = self.watchdog = None
        self.accepted = False
        self.started = time.monotonic()

    def _log(self, event, **fields):
        if self.logger:
            try:
                self.logger(event, job_id=self.id, **fields)
            except Exception:
                pass

    async def start(self):
        self.server = await asyncio.start_server(self._handle, '127.0.0.1', 0, limit=8192)
        self.port = self.server.sockets[0].getsockname()[1]
        q = {'theme':'2','locale':station_config(self.station)['locale'],'uri_scheme':'codearts-agent','client_id':'codearts-agent',
             'port':str(self.port),'code_challenge':self.challenge,'code_challenge_method':'SHA-256',
             'ticket_id':secrets.token_hex(32),'plugin-name':'snap_AIIDE','plugin-version':'26.11.300'}
        self.authorization_url = login_url(self.station, self.port, self.challenge, q['ticket_id'], q['plugin-name'], q['plugin-version'])
        self.watchdog = asyncio.create_task(self._expire())
        self._log('codearts_login', stage='started', listen_host='127.0.0.1', listen_port=self.port,
                  authorization_port=int(q['port']), timeout_seconds=300)

    async def _expire(self):
        await asyncio.sleep(300)
        if self.status == 'pending':
            await self.finish('error', '登录已超时，请重新发起')

    async def _handle(self, reader, writer):
        response = b'HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
        reason = 'malformed_request'
        try:
            raw = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
            lines = raw.decode('iso-8859-1').split('\r\n')
            method, target, version = lines[0].split(' ')
            fields = [x.split(':',1) for x in lines[1:] if ':' in x]
            hosts = [v.strip().lower() for k,v in fields if k.lower() == 'host']
            uri = urlsplit(target)
            if (method != 'GET' or version not in ('HTTP/1.1','HTTP/1.0') or uri.scheme or uri.netloc
                    or uri.path != CALLBACK or hosts != [f'127.0.0.1:{self.port}']
                    or self.status != 'pending' or self.accepted):
                reason = ('invalid_method' if method != 'GET' else 'invalid_target' if uri.scheme or uri.netloc or uri.path != CALLBACK
                          else 'host_mismatch' if hosts != [f'127.0.0.1:{self.port}'] else 'inactive_or_duplicate')
                raise ValueError()
            query = parse_qs(uri.query, keep_blank_values=True)
            # The portal supplies its own state; it does not echo a client state.
            # Bind the code to this flow through the PKCE verifier at the token endpoint.
            if 'state' in query and (len(query['state']) != 1 or len(query['state'][0]) > 1024):
                reason = 'invalid_state'
                raise ValueError()
            if query.get('secret') and query.get('redirect'):
                dest = query['redirect'][0]
                parsed = urlsplit(dest)
                host = (parsed.hostname or '').lower()
                if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443) or not any(host == d or host.endswith('.'+d) for d in ('huaweicloud.com','huaweicloud.cn','huawei.com','myhuaweicloud.com','myhuaweicloud.cn')):
                    reason = 'invalid_redirect'
                    raise ValueError()
                if any(c in dest for c in '\r\n'):
                    raise ValueError()
                response = ('HTTP/1.1 307 Temporary Redirect\r\nLocation: '+dest+'\r\nContent-Length: 0\r\nConnection: close\r\n\r\n').encode('ascii')
                self._log('codearts_login', stage='callback_redirect', listen_port=self.port)
            elif len(query.get('code', [])) == 1 and query['code'][0] and len(query['code'][0]) <= 4096:
                self.accepted = True
                self._log('codearts_login', stage='callback_received', listen_port=self.port)
                self.task = asyncio.create_task(self._exchange(query['code'][0]))
                body = '授权已收到，请返回代理管理页查看登录状态。'.encode()
                response = b'HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\nContent-Length: '+str(len(body)).encode()+b'\r\nConnection: close\r\n\r\n'+body
            else:
                self._log('codearts_login', stage='callback_rejected', listen_port=self.port, reason='missing_code_or_redirect')
        except (ValueError, UnicodeError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            self._log('codearts_login', stage='callback_rejected', listen_port=self.port, reason=reason, error_type=type(exc).__name__)
        finally:
            writer.write(response)
            try:
                await writer.drain()
            except ConnectionError:
                pass
            writer.close()
            await writer.wait_closed()

    async def _exchange(self, code):
        try:
            self._log('codearts_login', stage='token_exchange')
            credentials = await exchange(code, self.verifier, self.private, self.port)
            self._log('codearts_login', stage='identity_check')
            if self.station == MAINLAND:
                domain, user, label = await identify(credentials)
            else:
                domain, user, label = await identify(credentials, self.station)
            self._log('codearts_login', stage='saving')
            self.account_id = await self.on_success(credentials, domain, user, label)
            await self.finish('success', '登录成功')
        except asyncio.CancelledError:
            raise
        except AccountManagerError as exc:
            self._log('codearts_login', stage='failed', error_type=type(exc).__name__, status_code=exc.status_code, upstream_status=getattr(exc, 'upstream_status', None), upstream_code=getattr(exc, 'upstream_code', None))
            await self.finish('error', exc.message)
        except Exception as exc:
            self._log('codearts_login', stage='failed', error_type=type(exc).__name__)
            await self.finish('error', '授权失败或无法确认账号身份，请重新登录')

    async def finish(self, status, message=''):
        if self.status != 'pending':
            return
        self.status, self.message = status, message
        self._log('codearts_login', stage='finished', outcome=status, listen_port=self.port,
                  elapsed_seconds=round(time.monotonic() - self.started, 1), callback_received=self.accepted,
                  reason='timeout' if message == '登录已超时，请重新发起' else status)
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        if self.watchdog and self.watchdog is not asyncio.current_task():
            self.watchdog.cancel()
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
        self.private = self.verifier = ''

    def snapshot(self):
        return {'status':self.status,'message':self.message,'account_id':self.account_id}

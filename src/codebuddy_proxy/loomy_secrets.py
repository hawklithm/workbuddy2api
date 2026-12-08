"""Protect Loomy credentials inside the atomic account record."""
import base64
import json
import os
from pathlib import Path
import sys

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy.codearts_oauth import SecretStore, _protect_windows


class LoomySecrets(SecretStore):
    def __init__(self, root):
        self.directory = Path(root) / 'loomy' / 'secrets'

    def seal(self, account_id, fields):
        raw = json.dumps({'account_id': account_id, 'fields': fields}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        try:
            if sys.platform == 'win32':
                payload, kind = _protect_windows(raw), 'dpapi'
            else:
                nonce = os.urandom(12)
                payload, kind = nonce + AESGCM(self._key()).encrypt(nonce, raw, account_id.encode()), 'aesgcm'
            return {'format': kind, 'ciphertext': base64.b64encode(payload).decode('ascii')}
        except Exception:
            raise AccountManagerError('无法保护 Loomy 登录凭据', status_code=503) from None

    def unseal(self, account_id, protected):
        try:
            raw = base64.b64decode(protected['ciphertext'], validate=True)
            if protected['format'] == 'dpapi' and sys.platform == 'win32':
                from codebuddy_proxy.codearts_accounts import _unprotect
                plaintext = _unprotect(raw)
            elif protected['format'] == 'aesgcm' and sys.platform != 'win32':
                plaintext = AESGCM(self._key()).decrypt(raw[:12], raw[12:], account_id.encode())
            else:
                raise ValueError('unsupported credential format')
            result = json.loads(plaintext)
            if result.get('account_id') != account_id or not isinstance(result.get('fields'), dict):
                raise ValueError('credential identity mismatch')
            return result['fields']
        except Exception:
            raise AccountManagerError('Loomy 登录凭据无法解密，请使用原系统账号或重新登录', status_code=503) from None

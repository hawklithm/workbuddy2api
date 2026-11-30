"""Loomy account and model protocol, derived from the 0.9.39 desktop client."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from pathlib import Path
from email.utils import formatdate
from urllib.parse import quote

import httpx

ACCOUNT_URL = 'https://account.xfinfr.com'
API_URL = 'https://loomyad.xunfei.cn/api/v1'

# Application configuration shipped in the Loomy 0.9.39 client.
DEFAULT_ACCOUNT_CONFIG = {'ACCESS_KEY_ID': '2thryby66wxi53sk', 'ACCESS_KEY_SECRET': 'zsak6eadrbawz683wf5r3m2snrwj868r', 'APP_ID': 'GM3LOOMY'}


class LoomyError(Exception):
    pass


def _read_config(raw):
    if raw.startswith('LOOMYENC1:'):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        data = base64.b64decode(raw.split(':', 1)[1].strip(), validate=True)
        key = hashlib.scrypt(b'loomy::env::3f9c1d2a7b6e4f08::local-obfuscation::v1', salt=data[:16], n=16384, r=8, p=1, dklen=32)
        raw = AESGCM(key).decrypt(data[16:28], data[44:] + data[28:44], None).decode('utf-8')
    result = {}
    for line in raw.splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            result[key.strip()] = value.strip().strip('"\'')
    return result


def account_config():
    try:
        file_config = {'VITE_XFYUN_' + key: value for key, value in DEFAULT_ACCOUNT_CONFIG.items()}
        config_path = os.environ.get('LOOMY_ENV_PATH', '').strip()
        if config_path:
            external = _read_config(Path(config_path).read_text(encoding='utf-8'))
            for key in ('ACCESS_KEY_ID', 'ACCESS_KEY_SECRET', 'APP_ID'):
                for prefix in ('VITE_XFYUN_', 'LOOMY_XFYUN_'):
                    if external.get(prefix + key):
                        file_config.pop('VITE_XFYUN_' + key, None)
                        file_config.pop('LOOMY_XFYUN_' + key, None)
                        file_config[prefix + key] = external[prefix + key]
                        break
    except Exception:
        raise LoomyError('无法读取 Loomy 配置文件') from None
    config = {key: (os.environ.get('LOOMY_XFYUN_' + key, '').strip() or file_config.get('VITE_XFYUN_' + key, '') or file_config.get('LOOMY_XFYUN_' + key, '')) for key in ('ACCESS_KEY_ID', 'ACCESS_KEY_SECRET', 'APP_ID')}
    if not all(config.values()):
        raise LoomyError('Loomy 账号服务配置不完整')
    return config


def signed_request(path, payload, config, *, date=None, nonce=None):
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    digest = base64.b64encode(hashlib.md5(body).digest()).decode('ascii')
    date = date or formatdate(usegmt=True)
    nonce = nonce or str(uuid.uuid4())
    encoded_path = '/'.join(quote(part, safe='-._~') for part in path.split('/'))
    to_sign = '\n'.join(['POST', encoded_path, '', digest, 'application/json', date, nonce, '', ''])
    signature = base64.b64encode(hmac.new(config['ACCESS_KEY_SECRET'].encode(), to_sign.encode(), hashlib.sha1).digest()).decode()
    return body, {'Authorization': f"account {config['ACCESS_KEY_ID']}:{signature}", 'Date': date,
                  'Nonce': nonce, 'Content-Type': 'application/json', 'Content-MD5': digest}


def base(config):
    return {'appid': config['APP_ID'], 'modelid': 'Web', 'version': '1.0.0', 'devid': 'web',
            'ua': 'Loomy|Desktop|Electron|macOS', 'traceid': uuid.uuid4().hex}


async def account_request(client, path, param, config=None):
    config = config or account_config()
    body, headers = signed_request(path, {'base': base(config), 'param': param}, config)
    response = await client.post(ACCOUNT_URL + path, content=body, headers=headers)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get('code') != '000000' or not isinstance(payload.get('data'), dict):
        raise LoomyError('Loomy 账号服务拒绝请求')
    return payload['data']


async def send_sms(client, phone):
    if not isinstance(phone, str) or not re.fullmatch(r'1[3-9]\d{9}', phone):
        raise LoomyError('手机号格式无效')
    result = await account_request(client, '/login/phone/sendMsgCode', {'ccode': '86', 'phone': phone, 'expire': 300})
    msgid = result.get('msgid')
    if not isinstance(msgid, str) or not msgid:
        raise LoomyError('验证码请求返回数据无效')
    return msgid


async def login_sms(client, phone, code, msgid):
    if not isinstance(phone, str) or not re.fullmatch(r'1[3-9]\d{9}', phone) or not isinstance(code, str) or not re.fullmatch(r'\d{4,10}', code) or not isinstance(msgid, str) or not msgid:
        raise LoomyError('登录参数无效')
    result = await account_request(client, '/login/phone/checkCode', {'ccode': '86', 'phone': phone, 'mcode': code, 'msgid': msgid, 'expire': 1209600})
    if not all(isinstance(result.get(key), str) and result[key] for key in ('session', 'userid')):
        raise LoomyError('登录返回数据无效')
    return {'session': result['session'], 'uid': result['userid'], 'phone': phone}


def model_headers(session):
    return {'Authorization': 'Bearer ' + session, 'token': session, 'Accept': 'application/json', 'loomy-version': '0.9.39',
            'traceparent': f'00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01'}


async def first_login(client, session):
    response = await client.post(API_URL + '/points/first-login', headers={'token': session}, json={})
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get('code') not in (None, '000000'):
        raise LoomyError('首次登录初始化失败')
    return payload


async def records(client, session):
    response = await client.get(API_URL + '/points/records', headers={'token': session},
                                params={'pageNo': 1, 'pageSize': 20, 'recordType': 'all'})
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get('code') not in (None, '000000'):
        raise LoomyError('积分记录查询失败')
    return payload

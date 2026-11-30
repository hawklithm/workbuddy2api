"""Qoder COSY wire compatibility, independently ported from BuddySwitch d11b497.

Campaign identity deliberately stays in qoder_control: inference has a different
identity/signing contract. Never put either bearer or encrypted identity in logs.
"""
import base64
import copy
import hashlib
import json
import time
import uuid
from collections import OrderedDict

from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

VERSION = '1.1.64'
CHAT_PATH = '/algo/api/v2/service/pro/sse/agent_chat_generation'
MODELS_PATH = '/algo/api/v2/model/list'
HOSTS = {'cn': ['https://gateway.qoder.com.cn'],
         'global': ['https://api1.qoder.sh', 'https://api2.qoder.sh', 'https://api3.qoder.sh']}
ALPHABET = '_doRTgHZBKcGVjlvpC,@aFSx#DPuNJme&i*MzLOEn)sUrthbf%Y^w.(kIQyXqWA!'
STANDARD = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
PUBLIC_KEY = b'''-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDA8iMH5c02LilrsERw9t6Pv5Nc
4k6Pz1EaDicBMpdpxKduSZu5OANqUq8er4GM95omAGIOPOh+Nx0spthYA2BqGz+l
6HRkPJ7S236FZz73In/KVuLnwI8JJ2CbuJap8kvheCCZpmAWpb/cPx/3Vr/J6I17
XcW+ML9FoCI6AOvOzwIDAQAB
-----END PUBLIC KEY-----'''
SESSIONS = OrderedDict()
BUSINESS = OrderedDict()


def compact(value, sort=False):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=sort)


def encode(value):
    text = base64.b64encode(value).decode()
    size = len(text) // 3
    rotated = text[len(text)-size:] + text[size:len(text)-size] + text[:size] if size else text
    return rotated.translate(str.maketrans(STANDARD + '=', ALPHABET + '$'))


def derive(uid, salt):
    return hashlib.md5(f'{salt}:{uid}'.encode()).hexdigest()


class Session:
    def __init__(self, account):
        self.uid = account['uid']
        key = uuid.uuid4().hex[:16].encode()
        public = serialization.load_pem_public_key(PUBLIC_KEY)
        self.key = base64.b64encode(public.encrypt(key, rsa_padding.PKCS1v15())).decode()
        identity = {'name': account.get('nickname', ''), 'aid': self.uid, 'uid': self.uid,
                    'yx_uid': '', 'organization_id': account.get('org_id', ''),
                    'organization_name': account.get('org_name', ''),
                    'user_type': account.get('user_type') or 'personal_professional_trial',
                    'security_oauth_token': account['token'], 'refresh_token': account.get('refresh_token', '')}
        padder = padding.PKCS7(128).padder()
        padded = padder.update(compact(identity, True).encode()) + padder.finalize()
        cipher = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor()
        self.info = base64.b64encode(cipher.update(padded) + cipher.finalize()).decode()

    def headers(self, body, path, model=None):
        payload = base64.b64encode(compact({'cosyVersion': VERSION, 'ideVersion': '', 'info': self.info,
                                          'requestId': str(uuid.uuid4()), 'version': 'v1'}, True).encode()).decode()
        date = str(int(time.time()))
        signature = hashlib.md5('\n'.join([payload, self.key, date, body, path[5:] if path.startswith('/algo') else path]).encode()).hexdigest()
        token = base64.urlsafe_b64encode(hashlib.sha512(('machinetoken:' + self.uid).encode()).digest()).decode().rstrip('=')[:43]
        headers = {'cosy-data-policy': 'AGREE', 'content-type': 'application/json',
                   'cosy-machinetype': derive(self.uid, 'machinetype')[:18], 'cosy-clienttype': '5',
                   'cosy-date': date, 'cosy-user': self.uid, 'cosy-key': self.key,
                   'accept': 'text/event-stream' if model else 'application/json',
                   'cosy-clientip': '169.254.198.161', 'authorization': f'Bearer COSY.{payload}.{signature}',
                   'accept-encoding': 'identity', 'cosy-version': VERSION,
                   'cosy-machineid': derive(self.uid, 'machine'), 'cosy-machinetoken': token,
                   'login-version': 'v2', 'user-agent': 'Go-http-client/2.0'}
        if model:
            headers.update({'cache-control': 'no-cache', 'x-model-key': model, 'x-model-source': 'system'})
        return headers


def session(account, region):
    identity = (region, account['uid'], hashlib.sha256((account['token'] + account.get('refresh_token', '')).encode()).hexdigest())
    if identity not in SESSIONS:
        SESSIONS[identity] = Session(account)
    SESSIONS.move_to_end(identity)
    while len(SESSIONS) > 128:
        SESSIONS.popitem(last=False)
    return SESSIONS[identity]


def chat_body(original, meta, account, region):
    messages = copy.deepcopy(original.get('messages') or [])
    for message in messages:
        if message.get('role') == 'developer':
            message['role'] = 'system'
        for call in message.get('tool_calls') or []:
            fn = call.get('function', {})
            if not isinstance(fn.get('arguments', ''), str):
                fn['arguments'] = compact(fn['arguments'])
    prompt = next((m.get('content', '') for m in reversed(messages) if m.get('role') == 'user'), '')
    if not isinstance(prompt, str):
        prompt = ''.join(p.get('text', '') for p in prompt if isinstance(p, dict))
    from codebuddy_proxy.session_context import SessionContext
    conversation = SessionContext.from_request(original).conversation_id
    key = (region, account['uid'], conversation)
    now = time.time()
    if key not in BUSINESS or BUSINESS[key][0] < now - 1800:
        BUSINESS[key] = (now, {'id': str(uuid.uuid4()), 'begin_at': int(now * 1000), 'name': prompt[:30] or 'chat'})
    business = BUSINESS[key][1]
    BUSINESS[key] = (now, business)
    BUSINESS.move_to_end(key)
    while len(BUSINESS) > 2048:
        BUSINESS.popitem(last=False)
    model = {k: meta.get(k, False if k.startswith('is_') else '') for k in ['key', 'display_name', 'is_vl', 'is_reasoning']}
    limit = meta.get('max_input_tokens')
    model.update(model='', format='openai', api_key='', url='', source='system',
                 max_input_tokens=limit if type(limit) is int and limit > 0 else 128000)
    parameters = {'max_tokens': original.get('max_tokens', original.get('max_completion_tokens', 32768))}
    for name in ('reasoning_effort', 'temperature', 'top_p', 'stop'):
        if name in original:
            parameters[name] = original[name]
    return {'request_id': str(uuid.uuid4()), 'request_set_id': str(uuid.uuid4()), 'chat_record_id': str(uuid.uuid4()),
            'session_id': conversation, 'stream': True, 'chat_task': 'FREE_INPUT', 'messages': messages,
            'tools': copy.deepcopy(original.get('tools', [])), 'parameters': parameters,
            'chat_context': {'chatPrompt': '', 'extra': {'context': [], 'modelConfig': model,
                             'originalContent': {'type': 'text', 'text': prompt}}, 'features': [], 'imageUrls': None,
                             'text': {'type': 'text', 'text': prompt}},
            'image_urls': None, 'is_reply': True, 'is_retry': False, 'code_language': '',
            'source': 1, 'version': '3', 'chat_prompt': '', 'aliyun_user_type': account.get('user_type') or 'personal_professional_trial',
            'session_type': 'qodercli', 'agent_id': 'agent_common', 'task_id': 'common', 'model_config': model,
            'business': {'product': 'cli', 'version': VERSION, 'type': 'agent', 'stage': 'start', **business}}


def unwrap(line):
    text = line.strip()
    if text.startswith('event:error'):
        return {'error': {'message': 'Qoder upstream event:error', 'code': 502, 'type': 'upstream_error'}}
    if not text.startswith('data:'):
        return None
    while text.startswith('data:'):
        text = text[5:].strip()
    if text == '[DONE]':
        return '[DONE]'
    if not text:
        return None
    try:
        outer = json.loads(text)
    except ValueError:
        raise ValueError('Qoder 返回了无效的 SSE JSON') from None
    if not isinstance(outer, dict):
        return None
    status = outer.get('statusCodeValue', 200)
    body = outer.get('body', outer)
    if isinstance(body, str):
        if body == '[DONE]':
            return body
        try:
            body = json.loads(body)
        except ValueError:
            body = {'message': body}
    if str(status) != '200' or isinstance(body, dict) and (body.get('error') or body.get('success') is False):
        error = body.get('error', body) if isinstance(body, dict) else {'message': str(body)}
        if isinstance(error, str):
            error = {'message': error}
        error = dict(error)
        error.setdefault('code', error.get('msgCode', status))
        error.setdefault('message', str(error.get('msg') or error.get('detail') or 'Qoder upstream error'))
        error.setdefault('type', 'upstream_error')
        error['transport_status'] = int(status)
        return {'error': error}
    if isinstance(body, dict) and ('choices' in body or 'usage' in body):
        for choice in body.get('choices') or []:
            delta = choice.get('delta') or {}
            if delta.get('function_call') in ({}, None):
                delta.pop('function_call', None)
            for key in ('tool_calls', 'content', 'reasoning_content'):
                if key in delta and not delta[key]:
                    delta.pop(key)
        return body
    return None

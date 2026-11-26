"""Qoder PKCE device authorization; secrets remain on the server."""
from __future__ import annotations

import base64
import hashlib
import secrets
import time
import uuid
from urllib.parse import urlencode

import httpx

WEBSITE = 'https://qoder.com.cn'
OPENAPI = 'https://openapi.qoder.com.cn'
USER_AGENT = 'QoderWork/1.1.64'
CLIENT_ID = '1c5e33e1-364d-4ce6-b02c-acaa81274a5c'
REALMS = {
    'cn': {'website': WEBSITE, 'openapi': OPENAPI, 'user_agent': USER_AGENT, 'client_id': CLIENT_ID},
    'global': {'website': 'https://qoder.com', 'openapi': 'https://openapi.qoder.sh',
               'user_agent': 'Qoder/1.1.64', 'client_id': 'e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb'},
}


def start(machine_id, region='cn'):
    realm = REALMS[region]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    nonce = str(uuid.uuid4()) if region == 'cn' else uuid.uuid4().hex
    params = {'challenge': challenge, 'challenge_method': 'S256', 'nonce': nonce,
              'client_id': realm['client_id'], 'machine_id': machine_id}
    if region == 'cn':
        params['redirect_uri'] = 'qoder-work-cn://'
    query = urlencode(params)
    return {'verifier': verifier, 'nonce': nonce, 'expires_at': time.time() + 300,
            'region': region, 'auth_url': f"{realm['website']}/device/selectAccounts?{query}"}


async def poll(session, client):
    realm = REALMS[session.get('region', 'cn')]
    response = await client.get(realm['openapi'] + '/api/v1/deviceToken/poll',
        params={'nonce': session['nonce'], 'verifier': session['verifier'], 'challenge_method': 'S256'},
        headers={'User-Agent': realm['user_agent'], 'Accept': 'application/json, text/plain, */*'})
    if response.status_code in (202, 404):
        return None
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError('invalid token response')
    data = data.get('data', data)
    if not isinstance(data, dict):
        raise ValueError('invalid token response')
    token = data.get('token') or data.get('device_token')
    if not isinstance(token, str) or not token:
        return None
    profile = await client.get(realm['openapi'] + '/api/v1/userinfo', headers={
        'Authorization': 'Bearer ' + token, 'User-Agent': realm['user_agent'],
        'Accept': 'application/json, text/plain, */*'})
    profile.raise_for_status()
    user = profile.json()
    if not isinstance(user, dict) or not isinstance(user.get('id'), (str, int)) or not str(user['id']).strip():
        raise ValueError('missing user id')
    return {'uid': str(user['id']), 'nickname': str(user.get('name') or '')[:200],
            'token': token, 'refresh_token': data.get('refresh_token') or ''}

"""Qoder account APIs; daily eligibility stays separate from account credits."""
import asyncio
import math
import time
from datetime import datetime, timedelta, timezone

import httpx
from daily_checkin import qoder
from codebuddy_proxy.routing_diagnostics import safe_text, error_fields

ZONE = timezone(timedelta(hours=8))


def window(now=None):
    stamp = datetime.fromtimestamp(time.time() if now is None else now, ZONE)
    start = stamp.replace(hour=10, minute=0, second=0, microsecond=0)
    if stamp < start:
        start -= timedelta(days=1)
    return start.date().isoformat(), (start + timedelta(days=1, minutes=5)).timestamp()


async def headers(account, region):
    identity, desktop = (None, None)
    if region == 'global':
        identity, desktop = await asyncio.gather(asyncio.to_thread(qoder._native_identity, account['uid']),
                                                  asyncio.to_thread(qoder._desktop_info))
    return qoder._headers(account, region, identity, desktop)


def failure(exc, account):
    secrets = tuple(account.get(k, '') for k in ('token', 'refresh_token'))
    response = getattr(exc, 'response', None)
    payload = None
    if response is not None:
        try:
            payload = response.json()
        except ValueError:
            pass
    details = error_fields(payload, secrets=secrets)
    status = response.status_code if response is not None else None
    message = details.get('upstream_reason') or safe_text(str(exc), 400, secrets=secrets)
    return {'status': 'error', 'message': f'Qoder {status or type(exc).__name__}: {message}',
            'http_status': status, 'code': details.get('upstream_code'),
            'request_id': details.get('upstream_request_id'), 'checked_at': time.time()}


async def quota(account, client, region):
    response = await client.get(qoder.REALMS[region]['openapi'] + '/api/v2/quota/usage',
                                headers=await headers(account, region))
    response.raise_for_status()
    payload = response.json()
    buckets = []
    for key in ('userQuota', 'addOnQuota'):
        value = payload.get(key) if isinstance(payload, dict) else None
        if not isinstance(value, dict):
            continue
        if not all(type(value.get(k)) in (int, float) and math.isfinite(value[k]) and value[k] >= 0
                   for k in ('total', 'used', 'remaining')):
            continue
        buckets.append({'kind': key, **{k: value[k] for k in ('total', 'used', 'remaining')}})
    if not buckets:
        raise ValueError('额度响应没有有效的套餐或加量包，不能视为零余额')
    return {'status': 'ok' if len(buckets) == 2 else 'partial', 'unit': 'credits',
            **{key: sum(b[key] for b in buckets) for key in ('total', 'used', 'remaining')},
            'buckets': buckets, 'user_type': payload.get('userType'),
            'expires_at': payload.get('expiresAt'), 'checked_at': time.time()}


async def refresh(account, client, region):
    token = account.get('refresh_token', '')
    if not token.startswith(('drt-', 'jrt-')):
        raise ValueError('该账号没有可刷新的令牌，请重新登录')
    path = '/api/v1/jobToken/refresh' if token.startswith('jrt-') else '/api/v1/deviceToken/refresh'
    response = await client.post(qoder.REALMS[region]['openapi'] + path, json={'refresh_token': token})
    if response.status_code == 415:
        response = await client.post(qoder.REALMS[region]['openapi'] + path, data={'refresh_token': token})
    response.raise_for_status()
    payload = response.json()
    payload = payload.get('data', payload) if isinstance(payload, dict) else {}
    if not isinstance(payload, dict):
        raise ValueError('刷新响应不是有效对象')
    access = payload.get('token') or payload.get('device_token') or payload.get('access_token')
    if not isinstance(access, str) or not access:
        raise ValueError('刷新响应没有有效访问令牌')
    result = {**account, 'token': access, 'refresh_token': payload.get('refresh_token') or token,
              'last_refresh_at': time.time()}
    expires = payload.get('expires_in')
    if type(expires) in (int, float) and math.isfinite(expires) and expires > 0:
        # Qoder refresh expires_in is milliseconds (same contract as BuddySwitch).
        result['expires_at'] = time.time() + expires / 1000
    return result


async def checkin(account, client, region, claim=False):
    auth = await headers(account, region)
    base = qoder.REALMS[region]['openapi'] + '/sash/api/v1/me/campaigns'
    response = await client.get(base, headers=auth)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get('campaigns'), list):
        raise ValueError('活动响应缺少 campaigns 列表')
    daily = [item for item in payload['campaigns'] if qoder._daily(item, time.time())]
    result = {'status': 'unavailable', 'message': '活动查询成功，当前没有每日签到权益',
              'checked_at': time.time(), 'window': window()[0], 'next_available_at': window()[1],
              'earned': 0, 'campaign_count': len(payload['campaigns']), 'daily_count': len(daily)}
    if payload.get('showCampaign') is False or not daily:
        return result
    eligible = [item for item in daily if str(item.get('claimStatus', '')).upper() == 'CLAIMABLE'
                and item.get('actionType', '') in ('', 'CLAIM_BENEFIT') and item.get('campaignId')]
    if not eligible:
        if any(str(item.get('claimStatus', '')).upper() == 'CLAIMED' for item in daily):
            return {**result, 'status': 'checked', 'message': '上游确认本期已领取'}
        return {**result, 'status': 'pending', 'message': '每日活动存在，当前不可领取'}
    if not claim:
        return {**result, 'status': 'unchecked', 'message': '本期每日积分可领取'}
    from urllib.parse import quote
    for item in eligible:
        response = await client.post(base + '/' + quote(str(item['campaignId']), safe='') + '/claim',
                                     headers=auth, json={})
        try:
            value = response.json()
        except ValueError:
            value = {}
        if not isinstance(value, dict):
            raise ValueError('领取响应不是有效对象')
        code = str(value.get('failureCode') or value.get('errorCode') or '')
        status = str(value.get('status') or '').upper()
        if code in ('ALREADY_CLAIMED', 'REPLAYED') or value.get('replayed'):
            continue
        if code == 'SAME_PERSON_ALREADY_CLAIMED' or status == 'BLOCKED':
            return {**result, 'status': 'blocked', 'code': code or status,
                    'message': '上游限制：同一身份本期已领取，请等待下个签到窗口'}
        response.raise_for_status()
        if code or value.get('success') is False or status not in ('CLAIMED', 'GRANTED', 'SUCCESS'):
            return {**result, 'status': 'pending', 'code': code or status,
                    'message': '上游尚未确认领取：' + (safe_text(value.get('message'), 200) or code or status)}
        benefit = value.get('benefit') if isinstance(value.get('benefit'), dict) else {}
        amount = benefit.get('amount', value.get('amount', 0))
        if type(amount) in (int, float) and math.isfinite(amount):
            result['earned'] += amount
    return {**result, 'status': 'checked', 'message': '上游确认本期领取成功或已领取'}

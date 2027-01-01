"""Read-only, account-scoped WorkBuddy and Trae credit queries."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import math
import time
import uuid

import httpx

from buddy_agent_auth.providers.codebuddy.client import LoginRequired
from codebuddy_proxy import workbuddy_auth
from codebuddy_proxy.trae_gateway import load_account

WORKBUDDY_PATH = '/v2/billing/meter/get-user-resource'
TRAE_URL = 'https://api.trae.cn/trae/api/v2/pay/ide_user_ent_usage'
SUMMARY_PATH = '/billing/meter/get-user-resource-summary'
PAID_PATH = '/billing/meter/get-user-resource-paid-packages'
FREE_PATH = '/billing/meter/get-user-resource-free-packages'
PAID_CODES = ['TCACA_code_002_AkiJS3ZHF5', 'TCACA_code_023_4xbGhMrE6q', 'TCACA_code_026_BaESVICNoi',
              'TCACA_code_027_0FCGVA6vSa', 'TCACA_code_009_0XmEQc2xOf', 'TCACA_code_038_OhvqZtiPKr']
FREE_CODES = ['TCACA_code_008_cfWoLwvjU4', 'TCACA_code_007_nzdH5h4Nl0', 'TCACA_code_028_NtpWi0jzXs',
              'TCACA_code_029_6wCGEWquYy', 'TCACA_code_030_BjSt89qTvr']


class CreditsError(Exception):
    """A safe, user-facing classification; never includes upstream bodies."""


def _error_code(document):
    if not isinstance(document, dict):
        return None
    nested = document.get('data')
    code = document.get('code', nested.get('code') if isinstance(nested, dict) else None)
    return str(code) if code is not None else None


def _number(value):
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return float(value)


def _items(document, key):
    if not isinstance(document, dict):
        return None
    nested = document.get('data')
    code = document.get('code', nested.get('code', 0) if isinstance(nested, dict) else 0)
    if code not in (0, 200, '0', '200') or document.get('ok') is False or document.get('success') is False:
        return None
    for path in (('data',), ('data', 'data'), ('data', 'Response', 'Data'), ('data', 'data', 'Response', 'Data')):
        node = document
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict):
            found = node.get(key, node.get(key.lower()))
            if isinstance(found, list):
                return found
    return None


def _expiry(value):
    numeric = _number(value)
    if numeric is not None:
        return numeric / 1000 if abs(numeric) >= 10_000_000_000 else numeric
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        text = value.strip()
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        if len(text) == 10:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)))
        return parsed.timestamp()
    except (ValueError, OverflowError):
        return None


def _resource(item):
    if not isinstance(item, dict):
        raise CreditsError('unknown_balance')
    slices = item.get('SlicePeriodUsageDetails') or item.get('slicePeriodUsageDetails') or []
    extra = slices[0] if isinstance(slices, list) and slices and isinstance(slices[0], dict) else {}
    def first(keys):
        for source in (item, extra):
            for key in keys:
                number = _number(source.get(key))
                if number is not None:
                    return number
        return None
    total = first(('CycleCapacitySizePrecise', 'CycleCapacitySize', 'CycleTotalCapacity', 'CapacitySizePrecise', 'CapacitySize', 'SlicePeriodCapacitySizePrecise', 'SlicePeriodCapacitySize'))
    remaining = first(('CycleCapacityRemainPrecise', 'CycleCapacityRemain', 'CycleRemainCapacity', 'CapacityRemainPrecise', 'CapacityRemain', 'SlicePeriodCapacityRemainPrecise', 'SlicePeriodCapacityRemain'))
    used = first(('CycleCapacityUsedPrecise', 'CycleCapacityUsed', 'CycleUsedCapacity', 'CapacityUsedPrecise', 'CapacityUsed', 'SlicePeriodCapacityUsedPrecise', 'SlicePeriodCapacityUsed'))
    if remaining is None:
        if total is None or used is None:
            raise CreditsError('unknown_balance')
        remaining = total - used
    if total is None and used is not None:
        total = remaining + used
    timestamps = [_expiry(item.get(key)) for key in ('DeductionEndTime', 'deductionEndTime', 'ExpiredTime', 'expiredTime', 'CycleEndTime', 'cycleEndTime')]
    expiry = min((stamp for stamp in timestamps if stamp is not None), default=None)
    name = item.get('PackageName') or item.get('packageName')
    code = item.get('PackageCode') or item.get('packageCode')
    return {'name': name[:200] if isinstance(name, str) else None,
            'code': code if isinstance(code, str) else None,
            'remaining': max(0, remaining), 'total': total, 'expire_at': expiry,
            'expired': expiry is not None and expiry <= time.time()}


def parse_workbuddy_resources(summary, paid, free):
    groups = [_items(summary, 'Packages'), _items(paid, 'Accounts'), _items(free, 'Accounts')]
    if all(group is None for group in groups):
        raise CreditsError('unknown_balance')
    details = [_resource(item) for group in groups[1:] if group is not None for item in group]
    detail_codes = {item['code'] for item in details if item['code']}
    summaries = [_resource(item) for item in (groups[0] or [])]
    packages = details + [item for item in summaries if not item['code'] or item['code'] not in detail_codes]
    return {'remaining': round(sum(item['remaining'] for item in packages if not item['expired']), 2),
            'packages': packages, 'partial': any(group is None for group in groups)}


def parse_workbuddy(document):
    if not isinstance(document, dict) or document.get('code', 0) != 0:
        raise CreditsError('upstream_error')
    try:
        data = document['data']['Response']['Data']
        items = data['Accounts']
    except (KeyError, TypeError):
        raise CreditsError('unknown_balance') from None
    if not isinstance(items, list):
        raise CreditsError('unknown_balance')
    packages = []
    for item in items:
        if not isinstance(item, dict):
            raise CreditsError('unknown_balance')
        size = _number(item.get('CycleCapacitySize')) or 0
        cycle_remain = _number(item.get('CycleCapacityRemain'))
        cycle_used = _number(item.get('CycleCapacityUsed')) or 0
        capacity_remain = _number(item.get('CapacityRemain'))
        if size > 0 or (cycle_remain is not None and cycle_remain > 0) or cycle_used > 0:
            remaining = cycle_remain
            total = size or None
        else:
            remaining = capacity_remain
            total = _number(item.get('CapacitySize'))
        if remaining is None:
            raise CreditsError('unknown_balance')
        name = item.get('PackageName')
        packages.append({'name': name[:200] if isinstance(name, str) and name else None,
                         'remaining': max(0, remaining), 'total': total})
    count = data.get('TotalCount')
    if type(count) is int and count > len(items):
        raise CreditsError('incomplete_balance')
    return {'remaining': round(sum(p['remaining'] for p in packages), 2), 'packages': packages}


def parse_trae(document):
    if not isinstance(document, dict) or document.get('code', 0) != 0 or document.get('error_code', 0) != 0:
        raise CreditsError('upstream_error')
    packs = document.get('user_entitlement_pack_list')
    if not isinstance(packs, list):
        raise CreditsError('unknown_balance')
    packages = []
    for pack in packs:
        if not isinstance(pack, dict):
            continue
        base = pack.get('entitlement_base_info') or {}
        quota = base.get('quota') or {} if isinstance(base, dict) else {}
        limit = _number(quota.get('credits_limit')) if isinstance(quota, dict) else None
        if limit is None:
            continue
        usage = pack.get('usage') or {}
        used = _number(usage.get('credits_amount')) if isinstance(usage, dict) else None
        if used is None:
            used = 0
        name = pack.get('group_name') or pack.get('display_desc') or base.get('package_name') or base.get('name')
        expire = pack.get('expire_time')
        packages.append({'name': name[:200] if isinstance(name, str) else None,
                         'total': round(limit, 2), 'used': round(used, 2),
                         'remaining': round(max(0, limit - used), 2),
                         'expire_at': expire if type(expire) is int and expire > 0 else None})
    if packs and not packages:
        raise CreditsError('unknown_balance')
    return {'remaining': round(sum(p['remaining'] for p in packages), 2), 'packages': packages}


async def workbuddy_credits(client):
    """积分查询遇到认证失败时整组重查一次，不拼接不同凭据下的数据。"""
    # 1. 认证失败立即停止后续分包和旧接口查询。
    for attempt in range(2):
        if callable(getattr(client, 'ensure_authenticated', None)):
            try:
                await asyncio.to_thread(workbuddy_auth.ensure, client)
            except LoginRequired:
                raise CreditsError('login_required') from None
            except Exception:
                raise CreditsError('authentication_error') from None
        session, _ = client._snapshot_session()
        try:
            return await _credit_snapshot(client, session)
        except CreditsError as exc:
            if str(exc) != 'authentication_error' or attempt:
                raise
            # 2. 使用原始快照中的凭据进行比较，不能刷新并发登录产生的新会话。
            authorization = client._auth_headers_for_session(session).get('Authorization')
            fields = {}
            if not await asyncio.to_thread(workbuddy_auth.recover, client, authorization, 'credits', fields):
                if fields.get('login_required'):
                    raise CreditsError('login_required') from None
                raise


def _credit_document(response):
    """优先处理 HTTP 与业务层的认证异常。"""
    # 1. 401 可能只有 HTML，不能依赖响应总是 JSON。
    try:
        document = response.json()
    except ValueError:
        document = None
    if response.status_code == 429 or _error_code(document) == '429':
        raise CreditsError('rate_limited')
    if response.status_code == 401 or (response.is_success and _error_code(document) in ('401', '12153')):
        raise CreditsError('authentication_error')
    return document


async def _credit_snapshot(client, session):
    # 1. 整次查询固定账号、域名与请求头。
    auth_headers = client._auth_headers_for_session(session)
    if not auth_headers.get('Authorization'):
        raise CreditsError('authentication_error')
    headers = {key: value for key, value in auth_headers.items()
               if key.lower() in {'authorization', 'x-user-id', 'x-enterprise-id', 'x-tenant-id', 'x-domain'}}
    headers.update({'Accept': 'application/json', 'Content-Type': 'application/json'})
    endpoint = workbuddy_auth.billing_base(client, (session.get('auth') or {}).get('domain'))
    legacy_endpoint = workbuddy_auth.billing_base(client)
    headers.update({'X-Client-Platform': 'web', 'Accept': 'application/json, text/plain, */*',
                    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36',
                    'Origin': endpoint, 'Referer': endpoint + '/profile/plans-usage'})
    now = datetime.now()
    body = {'PageNumber': 1, 'PageSize': 100, 'ProductCode': 'p_tcaca', 'Status': [0, 3],
            'PackageEndTimeRangeBegin': now.strftime('%Y-%m-%d %H:%M:%S'),
            'PackageEndTimeRangeEnd': (now + timedelta(days=365*101)).strftime('%Y-%m-%d %H:%M:%S')}
    async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as http:
        today = now.strftime('%Y-%m-%d')
        requests = [(SUMMARY_PATH, {}),
                    (PAID_PATH, {'PageNumber': 1, 'PageSize': 200, 'Status': [0, 3], 'PackageCodes': PAID_CODES, 'NeedRenewInfo': True}),
                    (FREE_PATH, {'PageNumber': 1, 'PageSize': 200, 'Status': [0, 3], 'SlicePeriodStartTime': today + ' 00:00:00', 'SlicePeriodEndTime': today + ' 23:59:59', 'PackageCodes': FREE_CODES})]
        responses = []
        for path, payload in requests:
            try:
                response = await workbuddy_auth.billing_query(
                    client, path, lambda: http.post(endpoint + path, headers=headers, json=payload))
                document = _credit_document(response)
                responses.append(document if response.is_success else None)
            except httpx.HTTPError:
                responses.append(None)
        try:
            result = parse_workbuddy_resources(*responses)
            result['source'] = 'user_center'
        except CreditsError:
            legacy_headers = {**headers, 'Origin': legacy_endpoint, 'Referer': legacy_endpoint + '/profile/plans-usage'}
            response = await workbuddy_auth.billing_query(
                client, WORKBUDDY_PATH, lambda: http.post(legacy_endpoint + WORKBUDDY_PATH, headers=legacy_headers, json=body))
            document = _credit_document(response)
            if _error_code(document) == '10085':
                raise CreditsError('upstream_rejected')
            response.raise_for_status()
            result = parse_workbuddy(document)
            result['source'] = 'legacy'
            result['partial'] = False
    return {**result, 'provider': 'workbuddy', 'checked_at': time.time()}


async def trae_credits(accounts, account_id):
    uid, jwt, device, _ = await asyncio.to_thread(load_account, accounts, account_id)
    jwt = jwt.removeprefix('Cloud-IDE-JWT ')
    headers = {'Authorization': 'Cloud-IDE-JWT ' + jwt, 'Content-Type': 'application/json',
               'Accept': '*/*', 'Accept-Language': 'zh-CN', 'User-Agent': 'VSCode 1.107.1 (TRAE SOLO CN)',
               'x-market-client-id': 'VSCode 1.107.1', 'x-user-region': 'CN', 'x-device-id': device,
               'x-lgw-req-sdk-type': '3', 'package-type': 'stable_cn', 'x-request-id': str(uuid.uuid4()),
               'x-lscbd-aid': '787976', 'x-lscbd-platform': 'windows', 'app-version': '0.1.45'}
    async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as http:
        response = await http.post(TRAE_URL, headers=headers, json={})
        response.raise_for_status()
        result = parse_trae(response.json())
    return {**result, 'provider': 'trae', 'checked_at': time.time()}

"""Isolated Loomy accounts and short-lived SMS login jobs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
import uuid
from pathlib import Path

import httpx
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import loomy_protocol as protocol


class LoomyAccounts:
    def __init__(self, root):
        self.path = Path(root) / 'loomy' / 'accounts.json'
        self.lock = asyncio.Lock()
        self.checkin_lock = asyncio.Lock()
        self.jobs = {}
        self.checkins = {}
        self.model_cache = {}

    def _load(self):
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(data, list) or any(not isinstance(a, dict) or not all(isinstance(a.get(k), str) and a[k] for k in ('id', 'uid', 'session', 'phone')) for a in data):
                raise ValueError()
            return data
        except (OSError, ValueError, TypeError):
            raise AccountManagerError('Loomy 账号数据损坏', status_code=503) from None

    async def snapshot(self):
        async with self.lock:
            return {'accounts': [{'id': a['id'], 'uid': a['uid'], 'phone': a['phone'][:3] + '****' + a['phone'][-4:]} for a in self._load()]}

    async def send_sms(self, phone, target=None):
        async with self.lock:
            if target and not any(a['id'] == target for a in self._load()):
                raise AccountManagerError('未找到该账号', status_code=404)
            self.jobs = {k: v for k, v in self.jobs.items() if v['expires'] > time.time()}
            if len(self.jobs) >= 8:
                raise AccountManagerError('登录任务过多', status_code=429)
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                    msgid = await protocol.send_sms(client, phone)
            except protocol.LoomyError as exc:
                raise AccountManagerError(str(exc), status_code=400) from None
            except (httpx.HTTPError, ValueError):
                raise AccountManagerError('验证码发送失败，请检查网络', status_code=502) from None
            job_id = uuid.uuid4().hex
            self.jobs[job_id] = {'phone': phone, 'msgid': msgid, 'target': target, 'expires': time.time() + 300}
            return {'job_id': job_id, 'expires_in': 300}

    async def login(self, job_id, code):
        async with self.lock:
            job = self.jobs.get(job_id)
            if not job or job['expires'] <= time.time():
                self.jobs.pop(job_id, None)
                raise AccountManagerError('登录任务已过期，请重新获取验证码', status_code=400)
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                    account = await protocol.login_sms(client, job['phone'], code, job['msgid'])
                    data = self._load()
                    existing = next((a for a in data if a['uid'] == account['uid']), None)
                    if job['target'] and (not existing or existing['id'] != job['target']):
                        raise AccountManagerError('登录账号与所选账号不一致', status_code=409)
                    if existing and not job['target']:
                        raise AccountManagerError('账号已关联，请使用重新登录', status_code=409)
                    account['id'] = existing['id'] if existing else hashlib.sha256(account['uid'].encode()).hexdigest()
                    _atomic_json(self.path, [a for a in data if a['id'] != account['id']] + [account])
                    self.model_cache.pop(account['id'], None)
                    self.jobs.pop(job_id, None)
                    try:
                        await protocol.first_login(client, account['session'])
                        initialized = True
                    except (httpx.HTTPError, ValueError, protocol.LoomyError):
                        initialized = False
                    return {'account_id': account['id'], 'initialized': initialized}
            except protocol.LoomyError as exc:
                raise AccountManagerError(str(exc), status_code=400) from None
            except (httpx.HTTPError, ValueError):
                raise AccountManagerError('登录失败，请检查网络或验证码', status_code=502) from None

    async def get(self, account_id):
        async with self.lock:
            accounts = self._load()
            if not account_id and len(accounts) == 1:
                return dict(accounts[0])
            account = next((a for a in accounts if a['id'] == account_id), None)
            if account is None:
                raise AccountManagerError('请选择 Loomy 账号', status_code=404)
            return dict(account)

    async def delete(self, account_id):
        async with self.lock:
            accounts = self._load()
            remaining = [a for a in accounts if a['id'] != account_id]
            if len(remaining) == len(accounts):
                raise AccountManagerError('未找到该账号', status_code=404)
            _atomic_json(self.path, remaining)
            self.checkins.pop(account_id, None)
            self.model_cache.pop(account_id, None)

    async def credits(self, account_id):
        account = await self.get(account_id)
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                payload = await protocol.records(client, account['session'])
            if payload.get('code') != '000000':
                raise ValueError('missing success code')
            data = payload.get('data')
            if not isinstance(data, dict):
                raise ValueError('missing data')
            def number(value):
                if isinstance(value, bool):
                    raise ValueError('invalid balance')
                value = float(value)
                if not math.isfinite(value) or value < 0:
                    raise ValueError('invalid balance')
                return value
            permanent = number(data['balance'])
            daily = number(data['dailyBalance'])
            available = number(data['availableBalance']) if data.get('availableBalance') is not None else permanent + daily
            return {'remaining': available, 'packages': [
                {'name': '长期积分', 'remaining': permanent},
                {'name': '每日赠送积分', 'remaining': daily},
            ]}
        except (httpx.HTTPError, ValueError, TypeError, KeyError, protocol.LoomyError):
            raise AccountManagerError('积分查询失败，请检查账号登录状态或稍后重试', status_code=502) from None

    async def checkin_status(self, account_id):
        account = await self.get(account_id)
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                await protocol.records(client, account['session'])
        except (httpx.HTTPError, ValueError, protocol.LoomyError):
            raise AccountManagerError('积分查询失败，请检查账号登录状态', status_code=502) from None
        return self.checkins.get(account_id, {'status': 'unknown', 'message': '积分查询成功；每日刷新状态尚无法确认'})

    async def checkin(self, account_id):
        async with self.checkin_lock:
            account = await self.get(account_id)
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                    result = await protocol.first_login(client, account['session'])
                data = result.get('data')
                if result.get('code') != '000000' or not isinstance(data, dict):
                    raise ValueError('missing receipt')
                from datetime import date
                cycle = data.get('dailyCycleDate')
                if not isinstance(cycle, str) or date.fromisoformat(cycle).isoformat() != cycle:
                    raise ValueError('invalid cycle')
                state = {'status': 'unknown', 'cycle_date': cycle,
                         'message': f'已调用登录初始化；服务端每日积分周期为 {cycle}，签到结果尚未确认'}
            except (httpx.HTTPError, ValueError, TypeError, protocol.LoomyError):
                state = {'status': 'unknown', 'message': '积分初始化结果未确认，请先查询积分后再决定是否重试'}
            self.checkins[account_id] = state
            return state

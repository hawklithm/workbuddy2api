"""Qoder account management for the local administration interface."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from pathlib import Path

import httpx
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from buddy_agent_auth.providers.qoder import login
from daily_checkin import qoder


class QoderAccounts:
    def __init__(self, root, region='cn'):
        if region not in login.REALMS:
            raise ValueError('invalid Qoder region')
        self.region = region
        self.root = Path(root) / f'qoder-{region}'
        self.path = self.root / 'accounts.json'
        self.lock = asyncio.Lock()
        self.jobs = {}
        self.statuses = {}

    def _load(self):
        if not self.path.exists():
            machine_path = Path.home() / ('.qoder-cn' if self.region == 'cn' else '.qoder') / '.auth' / 'machine_id'
            try:
                machine_id = machine_path.read_text(encoding='utf-8').strip()
            except OSError:
                machine_id = ''
            return {'machine_id': machine_id or str(uuid.uuid4()), 'accounts': []}
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(value, dict) or not isinstance(value.get('machine_id'), str) or not isinstance(value.get('accounts'), list):
                raise ValueError()
            if any(not isinstance(a, dict) or not all(isinstance(a.get(k), str) and a[k] for k in ('id', 'uid', 'token')) for a in value['accounts']):
                raise ValueError()
            return value
        except (OSError, ValueError):
            raise AccountManagerError('Qoder 账号数据损坏', status_code=503) from None

    async def snapshot(self):
        async with self.lock:
            return {'accounts': [{'id': a['id'], 'uid': a['uid'], 'nickname': a.get('nickname', ''),
                                  'checkin': self.statuses.get(a['id'])} for a in self._load()['accounts']]}

    async def start_login(self, target=None):
        async with self.lock:
            data = self._load()
            if target and not any(a['id'] == target for a in data['accounts']):
                raise AccountManagerError('未找到该账号', status_code=404)
            self.jobs = {key: job for key, job in self.jobs.items() if job['expires_at'] > time.time()}
            if len(self.jobs) >= 8:
                raise AccountManagerError('登录任务过多', status_code=429)
            _atomic_json(self.path, data)
            session = login.start(data['machine_id'], self.region)
            job_id = uuid.uuid4().hex
            self.jobs[job_id] = {**session, 'target': target, 'status': 'pending', 'account_id': None, 'error': None}
            return self._public(job_id, self.jobs[job_id])

    @staticmethod
    def _public(job_id, job):
        return {'id': job_id, 'status': job['status'], 'auth_url': job['auth_url'] if job['status'] == 'pending' else None,
                'account_id': job['account_id'], 'error': job['error']}

    async def job(self, job_id, cancel=False):
        async with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise AccountManagerError('未找到该登录任务', status_code=404)
            if cancel and job['status'] == 'pending':
                job['status'] = 'cancelled'
            if job['status'] == 'pending' and time.time() >= job['expires_at']:
                job.update(status='failed', error='登录超时')
            if job['status'] == 'pending' and not cancel:
                try:
                    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
                        account = await login.poll(job, client)
                    if account:
                        data = self._load()
                        existing = next((a for a in data['accounts'] if a['uid'] == account['uid']), None)
                        if job['target'] and (not existing or existing['id'] != job['target']):
                            raise ValueError('登录账号与所选账号不一致')
                        if existing and not job['target']:
                            raise ValueError('该账号已关联，请使用重新登录')
                        account['id'] = existing['id'] if existing else hashlib.sha256(account['uid'].encode()).hexdigest()
                        data['accounts'] = [a for a in data['accounts'] if a['id'] != account['id']] + [account]
                        _atomic_json(self.path, data)
                        job.update(status='succeeded', account_id=account['id'])
                except httpx.TransportError:
                    pass
                except Exception as exc:
                    job.update(status='failed', error=str(exc) if isinstance(exc, ValueError) else '登录失败，请重试')
            return self._public(job_id, job)

    async def delete(self, account_id):
        async with self.lock:
            data = self._load()
            if any(j['target'] == account_id and j['status'] == 'pending' for j in self.jobs.values()):
                raise AccountManagerError('请先取消该账号的登录任务', status_code=409)
            records = [a for a in data['accounts'] if a['id'] != account_id]
            if len(records) == len(data['accounts']):
                raise AccountManagerError('未找到该账号', status_code=404)
            data['accounts'] = records
            _atomic_json(self.path, data)
            self.statuses.pop(account_id, None)

    async def checkin(self, account_id, claim=False):
        async with self.lock:
            data = self._load()
            account = next((a for a in data['accounts'] if a['id'] == account_id), None)
            if account is None:
                raise AccountManagerError('未找到该账号', status_code=404)
            try:
                async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                    try:
                        result = await qoder.checkin(account, client, claim, region=self.region)
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code != 401:
                            raise
                        refreshed = await qoder.refresh(account, client, region=self.region)
                        account.update(refreshed)
                        _atomic_json(self.path, data)
                        result = await qoder.checkin(account, client, claim, region=self.region)
                self.statuses[account_id] = result
                return result
            except Exception:
                self.statuses[account_id] = {'status': 'error', 'message': '签到请求失败，请检查登录状态'}
                raise AccountManagerError('签到请求失败，请检查登录状态', status_code=502) from None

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
from codebuddy_proxy import qoder_control as control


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
        self.runtime_path = self.root / 'runtime.json'
        self.operations = {}
        self.task = None
        self.logger = None

    def _runtime(self):
        if not self.runtime_path.exists():
            return {'settings': {'auto_checkin_enabled': False, 'keepalive_enabled': True},
                    'accounts': {}, 'cycles': {}, 'logs': [], 'active_account_id': None}
        try:
            value = json.loads(self.runtime_path.read_text(encoding='utf-8'))
            if not isinstance(value.get('settings'), dict) or not isinstance(value.get('accounts'), dict):
                raise ValueError()
            return value
        except (ValueError, OSError, AttributeError):
            raise AccountManagerError('Qoder 运行状态文件损坏，不能静默清空', status_code=503) from None

    def configure_logging(self, logger):
        self.logger = logger

    async def _record(self, account_id, operation, result):
        entry = {'timestamp': time.time(), 'account_id': account_id, 'region': self.region,
                 'operation': operation, **result}
        async with self.lock:
            state = self._runtime()
            if any(a['id'] == account_id for a in self._load()['accounts']):
                state['accounts'].setdefault(account_id, {})[operation] = result
            state['logs'] = (state.get('logs', []) + [entry])[-100:]
            _atomic_json(self.runtime_path, state)
        if self.logger:
            self.logger('qoder_account_operation', **entry)

    async def get(self, account_id=None):
        async with self.lock:
            records = self._load()['accounts']
            selected = account_id or self._runtime().get('active_account_id')
            account = next((a for a in records if a['id'] == selected), None)
            if account is None and not account_id and records:
                account = records[0]
            if account is None:
                raise AccountManagerError('未找到 Qoder 账号，请先关联账号', status_code=404)
            return dict(account)

    async def settings(self, updates=None):
        async with self.lock:
            state = self._runtime()
            if updates is not None:
                if not updates or set(updates) - {'auto_checkin_enabled', 'keepalive_enabled'} or any(type(v) is not bool for v in updates.values()):
                    raise AccountManagerError('Qoder 设置必须为布尔开关', status_code=400)
                state['settings'].update(updates)
                _atomic_json(self.runtime_path, state)
            return dict(state['settings'])

    async def set_active(self, account_id):
        await self.get(account_id)
        async with self.lock:
            state = self._runtime()
            state['active_account_id'] = account_id
            _atomic_json(self.runtime_path, state)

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
            state = self._runtime()
            records = self._load()['accounts']
            active = state.get('active_account_id')
            if not any(a['id'] == active for a in records):
                active = records[0]['id'] if records else None
            return {'accounts': [{'id': a['id'], 'uid': a['uid'], 'nickname': a.get('nickname', ''),
                                  'checkin': state['accounts'].get(a['id'], {}).get('checkin'),
                                  'credits': state['accounts'].get(a['id'], {}).get('credits'),
                                  'keepalive': state['accounts'].get(a['id'], {}).get('keepalive')}
                                 for a in records],
                    'settings': state['settings'], 'active_account_id': active,
                    'logs': state.get('logs', [])[-30:]}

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
        result = await self.operate(account_id, 'checkin', claim=claim)
        if claim and result['status'] == 'checked':
            # Refresh the displayed balance after a confirmed claim, without
            # turning a subsequent balance-query failure into a failed claim.
            await self.operate(account_id, 'credits')
        return result

    async def operate(self, account_id, operation, claim=False):
        if operation not in ('credits', 'checkin', 'keepalive'):
            raise AccountManagerError('不支持的 Qoder 账号操作', status_code=400)
        async with self.operations.setdefault(account_id, asyncio.Lock()):
            account = await self.get(account_id)
            try:
                async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                    async def call():
                        if operation == 'credits':
                            result = await control.quota(account, client, self.region)
                            if isinstance(result.get('user_type'), str) and result['user_type']:
                                account['user_type'] = result['user_type']
                                await self._save_account(account, account['token'])
                            return result
                        if operation == 'checkin':
                            return await control.checkin(account, client, self.region, claim)
                        refreshed = await control.refresh(account, client, self.region)
                        await self._save_account(refreshed, account['token'])
                        return {'status': 'ok', 'message': '令牌保活成功', 'checked_at': time.time()}
                    try:
                        result = await call()
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code != 401 or operation == 'keepalive':
                            raise
                        refreshed = await control.refresh(account, client, self.region)
                        await self._save_account(refreshed, account['token'])
                        account.update(refreshed)
                        result = await call()
            except (httpx.HTTPError, ValueError, OSError) as exc:
                result = control.failure(exc, account)
            await self._record(account_id, operation, result)
            return result

    async def _save_account(self, account, expected_token=None):
        async with self.lock:
            data = self._load()
            if not any(a['id'] == account['id'] for a in data['accounts']):
                raise AccountManagerError('操作期间账号已被删除', status_code=404)
            current = next(a for a in data['accounts'] if a['id'] == account['id'])
            if expected_token is not None and current['token'] != expected_token:
                raise AccountManagerError('账号登录态已更新，请重试本次操作', status_code=409)
            data['accounts'] = [account if a['id'] == account['id'] else a for a in data['accounts']]
            _atomic_json(self.path, data)

    async def run_pending(self, now=None):
        from datetime import datetime, timedelta
        now = time.time() if now is None else now
        stamp = datetime.fromtimestamp(now, control.ZONE)
        state = self._runtime()
        for account in list(self._load()['accounts']):
            if state['settings'].get('keepalive_enabled', True) and (
                now - account.get('last_refresh_at', now if not account.get('refresh_token') else 0) >= 12 * 3600
                or 0 < account.get('expires_at', 0) < now + 600):
                previous = state['accounts'].get(account['id'], {}).get('keepalive', {})
                if now - previous.get('checked_at', 0) >= 300:
                    await self.operate(account['id'], 'keepalive')
            if not self._runtime()['settings'].get('auto_checkin_enabled', False):
                continue
            if stamp.hour >= 21:
                slot = stamp.replace(hour=21, minute=0, second=0, microsecond=0)
            elif (stamp.hour, stamp.minute) >= (10, 5):
                slot = stamp.replace(hour=10, minute=5, second=0, microsecond=0)
            else:
                slot = (stamp - timedelta(days=1)).replace(hour=21, minute=0, second=0, microsecond=0)
            # At the 10:00 reset wait for the new 10:05 slot, never consume it early.
            if stamp.hour == 10 and stamp.minute < 5:
                continue
            key = slot.isoformat() + '|' + account['id']
            cycle = self._runtime().get('cycles', {}).get(key, {})
            if cycle.get('done') or cycle.get('attempts', 0) >= 3 or now < cycle.get('retry_at', 0):
                continue
            result = await self.checkin(account['id'], claim=True)
            async with self.lock:
                latest = self._runtime()
                latest.setdefault('cycles', {})[key] = {'done': result['status'] != 'error',
                    'attempts': cycle.get('attempts', 0) + 1, 'retry_at': now + 300, 'at': now}
                latest['cycles'] = {k: v for k, v in latest['cycles'].items() if v.get('at', now) > now - 7 * 86400}
                _atomic_json(self.runtime_path, latest)

    async def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._loop())

    async def _loop(self):
        while True:
            try:
                await self.run_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self.logger:
                    self.logger('qoder_scheduler_error', region=self.region, error_type=type(exc).__name__)
            await asyncio.sleep(30)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None

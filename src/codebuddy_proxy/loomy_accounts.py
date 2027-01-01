"""Isolated Loomy accounts and short-lived SMS login jobs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
import uuid
import re
import sqlite3
from datetime import datetime
from urllib.parse import urlsplit, urljoin, parse_qs
from pathlib import Path

import httpx
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import loomy_protocol as protocol
from codebuddy_proxy import loomy_sandbox_browser as sandbox_browser


def _website_cookie(client, previous=None):
    """Read the final cookie jar after model-session, scoped to the Website."""
    request = client.build_request('POST', protocol.WORKSPACE_URL + '/api/workspace/auth/model-session')
    values = {part.strip().partition('=')[2] for part in request.headers.get('cookie', '').split(';')
              if part.strip().startswith('loomy_web_session=')}
    # A server-scoped replacement may coexist with the locally seeded cookie.
    if len(values) > 1 and previous:
        values.discard(previous)
    if len(values) != 1 or not next(iter(values), ''):
        raise ValueError('missing or ambiguous Website session')
    return values.pop()


class LoomyAccounts:
    def __init__(self, root):
        self.root = Path(root)
        self.path = Path(root) / 'loomy' / 'accounts.json'
        from codebuddy_proxy.loomy_secrets import LoomySecrets
        self.secrets = LoomySecrets(root)
        self.runtime_path = self.root / 'loomy' / 'runtime.json'
        self.lock = asyncio.Lock()
        self.checkin_lock = asyncio.Lock()
        self.jobs = {}
        self.checkins = {}
        self.model_cache = {}
        self.reward_challenges = {}
        self.task = None
        self.logger = None
        self.next_check = {}
        from codebuddy_proxy.loomy_device_evidence import LoomyDeviceEvidence
        self.device_evidence = LoomyDeviceEvidence(self)

    def _runtime(self):
        if not self.runtime_path.exists():
            return {'settings': {'auto_checkin_enabled': False}, 'accounts': {}}
        try:
            state = json.loads(self.runtime_path.read_text(encoding='utf-8'))
            if (not isinstance(state, dict) or not isinstance(state.get('settings'), dict)
                or type(state['settings'].get('auto_checkin_enabled')) is not bool or not isinstance(state.get('accounts'), dict)):
                raise ValueError()
            return state
        except (OSError, ValueError, TypeError):
            raise AccountManagerError('Loomy 签到状态文件损坏，不能静默清空', status_code=503) from None

    async def settings(self, updates=None):
        async with self.lock:
            state = self._runtime()
            if updates is not None:
                if not isinstance(updates, dict) or set(updates) != {'auto_checkin_enabled'} or type(updates['auto_checkin_enabled']) is not bool:
                    raise AccountManagerError('自动签到设置必须为布尔开关', status_code=400)
                state['settings'].update(updates)
                _atomic_json(self.runtime_path, state)
                if updates['auto_checkin_enabled']:
                    self.next_check.clear()
            return dict(state['settings'])

    def configure_logging(self, logger):
        self.logger = logger

    def _sms_log(self, stage, outcome, *, job_id=None, status=None, code=None, error=None):
        if not self.logger:
            return
        fields = {'stage': stage, 'outcome': outcome}
        if job_id:
            fields['job_ref'] = hashlib.sha256(job_id.encode()).hexdigest()[:12]
        if type(status) is int:
            fields['upstream_status'] = status
        if isinstance(code, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', code):
            fields['upstream_code'] = code
        if error:
            fields['error_type'] = type(error).__name__
        try:
            self.logger('loomy_sms_login', **fields)
        except Exception:
            pass

    async def _record_checkin(self, account_id, result):
        result = {**result, 'checked_at': time.time()}
        async with self.lock:
            if any(a['id'] == account_id for a in self._load()):
                state = self._runtime()
                state['accounts'][account_id] = result
                _atomic_json(self.runtime_path, state)
        if self.logger:
            self.logger('loomy_account_operation', account_id=account_id, operation='checkin', status=result.get('status'))
        return result

    def _reserve_checkin(self, account_id, day, *, auto):
        self.runtime_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with sqlite3.connect(self.runtime_path.parent / 'checkin-attempts.sqlite3', timeout=10) as db:
                db.execute('CREATE TABLE IF NOT EXISTS attempts (account_id TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY(account_id, day))')
                db.execute('BEGIN IMMEDIATE')
                columns = {row[1] for row in db.execute('PRAGMA table_info(attempts)')}
                if 'created_at' not in columns:
                    db.execute('ALTER TABLE attempts ADD COLUMN created_at REAL NOT NULL DEFAULT 0')
                    db.execute('UPDATE attempts SET created_at=? WHERE created_at=0', (time.time(),))
                if 'state' not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN state TEXT NOT NULL DEFAULT 'unknown'")
                if 'nonce' not in columns:
                    db.execute("ALTER TABLE attempts ADD COLUMN nonce TEXT NOT NULL DEFAULT ''")
                now = time.time()
                row = db.execute('SELECT created_at,state FROM attempts WHERE account_id=? AND day=?', (account_id, day)).fetchone()
                if row and not (not auto and (row[1] == 'rejected' or (row[1] in ('unknown', 'inflight') and now - row[0] >= 120) or (row[1] == 'challenge' and now >= row[0]))):
                    return None
                nonce = uuid.uuid4().hex
                db.execute('INSERT INTO attempts(account_id,day,created_at,state,nonce) VALUES (?,?,?,?,?) '
                           'ON CONFLICT(account_id,day) DO UPDATE SET created_at=excluded.created_at,state=excluded.state,nonce=excluded.nonce',
                           (account_id, day, now, 'inflight', nonce))
                return nonce
        except sqlite3.Error:
            raise AccountManagerError('无法安全记录签到尝试，请稍后重试', status_code=503) from None

    def _finish_checkin_attempt(self, account_id, day, nonce, state, challenge_expiry=None):
        if not nonce:
            return
        try:
            with sqlite3.connect(self.runtime_path.parent / 'checkin-attempts.sqlite3', timeout=10) as db:
                db.execute('UPDATE attempts SET state=?, created_at=COALESCE(?, created_at) WHERE account_id=? AND day=? AND nonce=?', (state, challenge_expiry, account_id, day, nonce))
        except sqlite3.Error:
            raise AccountManagerError('无法安全更新签到尝试状态，请查询签到结果', status_code=503) from None

    def _load(self):
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(data, list):
                raise ValueError()
            for account in data:
                if isinstance(account, dict) and 'protected' in account:
                    if not isinstance(account.get('id'), str) or any(k in account for k in ('session', 'website_cookie', 'phone')):
                        raise ValueError()
                    fields = self.secrets.unseal(account['id'], account.pop('protected'))
                    if set(fields) - {'session', 'website_cookie', 'phone'}:
                        raise ValueError()
                    account.update(fields)
            if not isinstance(data, list) or any(not isinstance(a, dict) or not all(isinstance(a.get(k), str) and a[k] for k in ('id', 'uid', 'session', 'phone')) for a in data):
                raise ValueError()
            return data
        except (OSError, ValueError, TypeError):
            raise AccountManagerError('Loomy 账号数据损坏', status_code=503) from None

    def _save(self, accounts):
        protected = []
        for account in accounts:
            record = dict(account)
            fields = {key: record.pop(key) for key in ('phone', 'session', 'website_cookie') if key in record}
            sealed = self.secrets.seal(record['id'], fields)
            if self.secrets.unseal(record['id'], sealed) != fields:
                raise AccountManagerError('Loomy 登录凭据校验失败，未更新账号文件', status_code=503)
            record['protected'] = sealed
            protected.append(record)
        _atomic_json(self.path, protected)

    async def migrate_credentials(self):
        async with self.lock:
            if not self.path.exists():
                return
            try:
                raw = json.loads(self.path.read_text(encoding='utf-8'))
                if isinstance(raw, list) and any(isinstance(a, dict) and 'protected' not in a for a in raw):
                    self._save(self._load())
            except (OSError, ValueError, TypeError):
                raise AccountManagerError('Loomy 账号数据损坏，未进行凭据迁移', status_code=503) from None

    def _visible_checkin(self, account, state):
        saved = state['accounts'].get(account['id'])
        if not isinstance(saved, dict) or saved.get('status') != 'verification_required':
            return saved
        pending = self.reward_challenges.get(account['id'])
        if not pending or not self._reward_valid(account, pending):
            return {'status': 'unknown', 'message': '验证已失效，请查询每日积分状态后重新签到'}
        return saved

    @staticmethod
    def _reward_valid(account, challenge):
        identity = hashlib.sha256((account.get('website_cookie') or account['session']).encode()).digest()
        return challenge['expires'] > time.time() and challenge['identity'] == identity

    def _reward_event(self, account_id, stage):
        # 1. 仅记录可关联的摘要，日志故障不能中断验证。
        if self.logger:
            try:
                ref = hashlib.sha256(str(account_id).encode()).hexdigest()[:12]
                self.logger('loomy_reward_verification', account_ref=ref, stage=stage)
            except Exception:
                pass

    async def snapshot(self):
        async with self.lock:
            state = self._runtime()
            return {'sandbox_available': sandbox_browser.available(),
                    'accounts': [{'id': a['id'], 'uid': a['uid'], 'phone': a['phone'][:3] + '****' + a['phone'][-4:], 'checkin': self._visible_checkin(a, state),
                                  'website_session_present': bool(a.get('website_cookie')),
                                  'model_session_expires_at': a.get('expires_at'),
                                  'device_evidence': 'ready' if self.device_evidence.headers(a) else 'empty'} for a in self._load()],
                    'settings': dict(state['settings'])}

    async def _expire_sms_jobs(self):
        """Release abandoned login windows even if the admin page stopped polling."""
        # 1. Expiry and removal share the login lock with verify and cancel.
        async with self.lock:
            now = time.time()
            expired = [key for key, job in self.jobs.items() if job['expires'] <= now]
            for key in expired:
                # 2. Always close both resources, including jobs without a window.
                job = self.jobs.pop(key)
                try:
                    await self._close_verification(job)
                finally:
                    await job['client'].aclose()
                self._sms_log('login_cleanup', 'expired', job_id=key)

    async def send_sms(self, phone, target=None):
        if not isinstance(phone, str) or not re.fullmatch(r'1[3-9]\d{9}', phone):
            raise AccountManagerError('手机号格式无效', status_code=400)
        await self._expire_sms_jobs()
        async with self.lock:
            if target and not any(a['id'] == target for a in self._load()):
                raise AccountManagerError('未找到该账号', status_code=404)
            if not sandbox_browser.available():
                self._sms_log('sandbox_open', 'blocked')
                raise AccountManagerError('Loomy 沙箱不可用，已阻止发起登录验证', status_code=503)
            if len(self.jobs) >= 8:
                raise AccountManagerError('登录任务过多', status_code=429)
            client = httpx.AsyncClient(timeout=30, follow_redirects=False)
            try:
                challenge = await protocol.workspace(client, 'auth/sms-challenges', {'phone': phone, 'purpose': 'sms_login'})
                cid, claim = challenge['challengeId'], challenge['claimToken']
                raw_url = challenge['verificationUrl']
                if not isinstance(raw_url, str) or len(raw_url) > 4096 or raw_url.startswith('//') or re.search(r'[\s\\\x00-\x1f\x7f]', raw_url):
                    raise ValueError('invalid challenge URL')
                url = urljoin(protocol.WORKSPACE_URL + '/', raw_url)
                parsed = urlsplit(url)
                frag = parse_qs(parsed.fragment)
                if (parsed.scheme != 'https' or parsed.netloc != 'loomy.xunfei.cn' or parsed.path != '/api/workspace/auth/sms-verification'
                    or parsed.query or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', cid) or not isinstance(claim, str)
                    or not isinstance(challenge.get('expiresAt'), (int, float)) or challenge['expiresAt'] <= time.time() * 1000
                    or frag.get('challengeId') != [cid] or len(frag.get('pageToken', [])) != 1
                    or not re.fullmatch(r'[\x21-\x7e]{1,1024}', frag['pageToken'][0]) or frag['pageToken'][0] == claim or cid == claim):
                    raise ValueError('invalid challenge')
            except protocol.LoomyError as exc:
                await client.aclose()
                self._sms_log('challenge_create', 'failed', status=exc.status_code, code=exc.code, error=exc)
                raise AccountManagerError(str(exc), status_code=exc.status_code) from None
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                await client.aclose()
                self._sms_log('challenge_create', 'failed', error=exc)
                raise AccountManagerError('验证码发送失败，请检查网络', status_code=502) from None
            job_id = uuid.uuid4().hex
            self.jobs[job_id] = {'phone': phone, 'target': target, 'expires': min(time.time() + 180, challenge['expiresAt'] / 1000), 'client': client, 'challenge': cid, 'claim': claim}
            self._sms_log('challenge_create', 'success', job_id=job_id)
            try:
                if not await self._open_verification(job_id, url):
                    raise AccountManagerError('Loomy 沙箱打开失败，已停止验证，不会使用本机浏览器', status_code=503)
                return {'job_id': job_id, 'sandboxed': True,
                        'expires_in': max(0, int(self.jobs[job_id]['expires'] - time.time()))}
            except BaseException:
                failed = self.jobs.pop(job_id, None)
                if failed:
                    await self._cancel_sms_job(job_id, failed)
                raise

    async def _open_verification(self, job_id, url):
        """Show the challenge in a sandbox or reject it without sharing the URL."""
        from codebuddy_proxy.loomy_evidence_browser import EvidenceBrowser
        job = self.jobs.get(job_id)
        if job is None:
            self._sms_log('sandbox_open', 'skipped_no_job', job_id=job_id)
            return False
        if not sandbox_browser.available():
            self._sms_log('sandbox_open', 'skipped_unconfigured', job_id=job_id)
            return False
        try:
            identity_key = job.get('target') or ('login-' + hashlib.sha256(job['phone'].encode()).hexdigest())
            identity = self.device_evidence.sandbox.bind(identity_key)
            profile_dir = self.device_evidence.sandbox.browser_profile(identity_key)
        except (ValueError, AttributeError, OSError) as exc:
            self._sms_log('sandbox_identity', 'failed', job_id=job_id, error=exc)
            return False
        browser = EvidenceBrowser()
        try:
            await asyncio.wait_for(
                browser.open(url, sandbox=identity, profile_dir=profile_dir,
                             headless=False, restrict=False), 20)
            if not browser.sandboxed:
                raise RuntimeError('未确认沙箱状态')
        except (Exception, asyncio.CancelledError) as exc:
            self._sms_log('sandbox_open', 'failed', job_id=job_id, error=exc)
            try:
                await browser.close()
            except Exception:
                pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            return False
        job['browser'] = browser
        self._sms_log('sandbox_open', 'shown', job_id=job_id)
        return True

    async def _close_verification(self, job):
        browser = job.pop('browser', None) if job else None
        if browser is None:
            return
        try:
            await browser.close()
        except Exception as exc:
            self._sms_log('sandbox_close', 'failed', error=exc)

    async def verify_sms(self, job_id):
        async with self.lock:
            job = self.jobs.get(job_id)
            if not job or job['expires'] <= time.time():
                if job:
                    self.jobs.pop(job_id)
                    await self._cancel_sms_job(job_id, job)
                self._sms_log('challenge_status', 'expired', job_id=job_id)
                raise AccountManagerError('登录任务已过期，请重新获取验证码', status_code=400)
            if job.get('msgid'):
                return {'status': 'sent'}
            if job.get('send_attempted'):
                raise AccountManagerError('短信发送结果未确认，请稍后重新获取验证码', status_code=409)
            try:
                body = {'claimToken': job['claim']}
                status = await protocol.workspace(job['client'], f"auth/sms-challenges/{job['challenge']}/status", body)
                if status.get('status') in ('pending', 'verifying'):
                    if not job.get('pending_logged'):
                        self._sms_log('challenge_status', 'pending', job_id=job_id)
                        job['pending_logged'] = True
                    return {'status': 'pending'}
                if status.get('status') != 'verified':
                    await self._cancel_sms_job(job_id, self.jobs.pop(job_id))
                    self._sms_log('challenge_status', 'rejected', job_id=job_id)
                    raise AccountManagerError('人机验证未通过，请重新获取验证码', status_code=400)
                self._sms_log('challenge_status', 'verified', job_id=job_id)
                await self._close_verification(job)
                job['send_attempted'] = True
                result = await protocol.workspace(job['client'], 'auth/sms-code', {'phone': job['phone'], 'challengeId': job['challenge'], **body})
                msgid = result.get('messageId')
                if not isinstance(msgid, str) or not 0 < len(msgid) <= 256:
                    raise ValueError()
                job['msgid'] = msgid
                job['expires'] = time.time() + 300
                self._sms_log('sms_send', 'sent', job_id=job_id)
                return {'status': 'sent'}
            except protocol.LoomyError as exc:
                self._sms_log('sms_send' if job.get('send_attempted') else 'challenge_status', 'failed', job_id=job_id, status=exc.status_code, code=exc.code, error=exc)
                raise AccountManagerError(str(exc), status_code=exc.status_code) from None
            except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
                self._sms_log('sms_send' if job.get('send_attempted') else 'challenge_status', 'failed', job_id=job_id, error=exc)
                raise AccountManagerError('验证码发送失败，请重新获取', status_code=502) from None

    async def cancel_sms(self, job_id):
        async with self.lock:
            job = self.jobs.pop(job_id, None)
        if job is None:
            return {'ok': True}
        return await self._cancel_sms_job(job_id, job)

    async def _cancel_sms_job(self, job_id, job):
        try:
            await self._close_verification(job)
            if not job.get('send_attempted'):
                try:
                    await asyncio.wait_for(protocol.workspace(job['client'], f"auth/sms-challenges/{job['challenge']}/cancel", {'claimToken': job['claim']}), 3)
                except (protocol.LoomyError, httpx.HTTPError, asyncio.TimeoutError):
                    self._sms_log('challenge_cancel', 'failed', job_id=job_id)
            self._sms_log('challenge_cancel', 'closed', job_id=job_id)
        finally:
            await job['client'].aclose()
        return {'ok': True}

    async def login(self, job_id, code):
        async with self.lock:
            job = self.jobs.get(job_id)
            if not job or job['expires'] <= time.time():
                if job:
                    await self._cancel_sms_job(job_id, self.jobs.pop(job_id))
                self._sms_log('login', 'expired', job_id=job_id)
                raise AccountManagerError('登录任务已过期，请重新获取验证码', status_code=400)
            try:
                if not job.get('msgid') or not isinstance(code, str) or not re.fullmatch(r'\d{6}', code):
                    raise AccountManagerError('请先完成人机验证并输入 6 位验证码', status_code=400)
                client = job['client']
                if client:
                    user = await protocol.workspace(client, 'auth/login', {'phone': job['phone'], 'code': code, 'messageId': job['msgid']})
                    credential = await protocol.workspace(client, 'auth/model-session', {})
                    cookie = _website_cookie(client)
                    if (not isinstance(user, dict) or not isinstance(user.get('userId'), str) or not user['userId']
                        or not isinstance(credential, dict) or not cookie or credential.get('userId') != user['userId']
                        or not isinstance(credential.get('session'), str) or not credential['session']
                        or not isinstance(credential.get('expiresAt'), (int, float)) or credential['expiresAt'] <= (time.time() + 30) * 1000
                        or credential.get('baseUrl', '').rstrip('/') != protocol.API_URL):
                        raise ValueError('invalid login')
                    account = {'uid': user['userId'], 'phone': job['phone'], 'session': credential['session'], 'website_cookie': cookie, 'expires_at': credential.get('expiresAt'), 'device_id': credential.get('deviceId')}
                    data = self._load()
                    existing = next((a for a in data if a['uid'] == account['uid']), None)
                    if job['target'] and (not existing or existing['id'] != job['target']):
                        raise AccountManagerError('登录账号与所选账号不一致', status_code=409)
                    if existing and not job['target']:
                        raise AccountManagerError('账号已关联，请使用重新登录', status_code=409)
                    account['id'] = existing['id'] if existing else hashlib.sha256(account['uid'].encode()).hexdigest()
                    self._save([a for a in data if a['id'] != account['id']] + [account])
                    self.model_cache.pop(account['id'], None)
                    # Only invalidate prior state after the new login is durably saved.
                    self.device_evidence.cache.pop(account['id'], None)
                    prior_authorization = self.device_evidence.jobs.get(account['id'])
                    self.reward_challenges.pop(account['id'], None)
                    self.jobs.pop(job_id, None)
                    obsolete = [self.jobs.pop(key) for key, pending in list(self.jobs.items())
                                if pending.get('target') == account['id']]
                    await self._close_verification(job)
                    await client.aclose()
                    self._sms_log('login', 'success', job_id=job_id)
                else:
                    raise AccountManagerError('登录任务已失效，请重新登录', status_code=400)
            except protocol.LoomyError as exc:
                self._sms_log('login', 'failed', job_id=job_id, status=exc.status_code, code=exc.code, error=exc)
                await self._close_verification(job)
                raise AccountManagerError(str(exc), status_code=exc.status_code) from None
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                self._sms_log('login', 'failed', job_id=job_id, error=exc)
                await self._close_verification(job)
                raise AccountManagerError('登录失败，请检查网络或验证码', status_code=502) from None

        # Polling takes the evidence lock before reading accounts. Never invert that order.
        if prior_authorization is not None:
            await self.device_evidence.cancel(account['id'], expected=prior_authorization)
        for pending in obsolete:
            await self._close_verification(pending)
            await pending['client'].aclose()
        return {'account_id': account['id'], 'initialized': False}

    async def get(self, account_id):
        async with self.lock:
            accounts = self._load()
            account = accounts[0] if not account_id and len(accounts) == 1 else next((a for a in accounts if a['id'] == account_id), None)
            if account is None:
                raise AccountManagerError('请选择 Loomy 账号', status_code=404)
            if account.get('website_cookie') and (not isinstance(account.get('expires_at'), (int, float)) or account['expires_at'] <= (time.time() + 30) * 1000):
                try:
                    cookies = httpx.Cookies()
                    cookies.set('loomy_web_session', account['website_cookie'], domain=urlsplit(protocol.WORKSPACE_URL).hostname)
                    async with httpx.AsyncClient(timeout=30, follow_redirects=False, cookies=cookies) as client:
                        credential = await protocol.workspace(client, 'auth/model-session', {})
                        refreshed_cookie = _website_cookie(client, account['website_cookie'])
                    if (not isinstance(credential, dict) or credential.get('userId') != account['uid'] or not isinstance(credential.get('session'), str)
                        or not credential['session'] or not isinstance(credential.get('expiresAt'), (int, float)) or credential['expiresAt'] <= (time.time() + 30) * 1000
                        or credential.get('baseUrl', '').rstrip('/') != protocol.API_URL):
                        raise ValueError('invalid credential')
                    account.update(session=credential['session'], expires_at=credential['expiresAt'], device_id=credential.get('deviceId'))
                    if refreshed_cookie:
                        account['website_cookie'] = refreshed_cookie
                    self._save(accounts)
                    self.model_cache.pop(account['id'], None)
                except protocol.LoomyError as exc:
                    raise AccountManagerError(str(exc), status_code=exc.status_code) from None
                except (httpx.HTTPError, ValueError, TypeError):
                    raise AccountManagerError('Loomy 模型凭证刷新失败，请稍后重试', status_code=502) from None
            from codebuddy_proxy.device_identity import DeviceIdentityStore
            device = account.get('device_id')
            if not isinstance(device, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._~-]{0,63}', device):
                device = DeviceIdentityStore(self.root).bind('loomy', account['id'], 'desktop-' + str(uuid.uuid4()))
            account['device_id'] = device
            return dict(account)

    async def delete(self, account_id):
        await self.device_evidence.cancel(account_id)
        self.device_evidence.cache.pop(account_id, None)
        try:
            self.device_evidence.sandbox.forget(account_id)
        except (ValueError, AttributeError, OSError) as exc:
            # A leftover binding is harmless; never block account deletion.
            if self.logger:
                self.logger('loomy_sandbox_identity', stage='cleanup', outcome='failed',
                            error_type=type(exc).__name__)
        async with self.lock:
            accounts = self._load()
            remaining = [a for a in accounts if a['id'] != account_id]
            if len(remaining) == len(accounts):
                raise AccountManagerError('未找到该账号', status_code=404)
            self._save(remaining)
            self.checkins.pop(account_id, None)
            self.model_cache.pop(account_id, None)
            self.reward_challenges.pop(account_id, None)
            state = self._runtime()
            if state['accounts'].pop(account_id, None) is not None:
                _atomic_json(self.runtime_path, state)

    async def invalidate_credential(self, account_id, session):
        async with self.lock:
            accounts = self._load()
            account = next((a for a in accounts if a['id'] == account_id and a['session'] == session), None)
            if account and account.get('website_cookie'):
                account['expires_at'] = 0
                self._save(accounts)
                self.model_cache.pop(account_id, None)

    async def credits(self, account_id):
        account = await self.get(account_id)
        try:
            data = await self._summary(account)
            if not isinstance(data, dict):
                raise ValueError('missing data')
            def number(value):
                if isinstance(value, bool):
                    raise ValueError('invalid balance')
                value = float(value)
                if not math.isfinite(value) or value < 0:
                    raise ValueError('invalid balance')
                return value
            permanent = number(data['permanent'])
            daily = number(data['daily'])
            available = permanent + daily
            return {'remaining': available, 'packages': [
                {'name': '长期积分', 'remaining': permanent},
                {'name': '每日赠送积分', 'remaining': daily},
            ]}
        except protocol.LoomyError as exc:
            raise AccountManagerError(str(exc), status_code=exc.status_code) from None
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise AccountManagerError('积分查询失败，请检查账号登录状态或稍后重试', status_code=502) from None

    async def _summary(self, account):
        cookie = account.get('website_cookie')
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, cookies={'loomy_web_session': cookie} if cookie else None) as client:
            return await protocol.workspace(client, 'auth/points-summary', token=None if cookie else account['session'])

    async def _team_identity(self, account):
        cookie = account.get('website_cookie')
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, cookies={'loomy_web_session': cookie} if cookie else None) as client:
            data = await protocol.workspace(client, 'auth/team-identity', token=None if cookie else account['session'])
        if (not isinstance(data, dict) or type(data.get('isInternal')) is not bool or not isinstance(data.get('currentTeamId'), str)
                or not isinstance(data.get('teams'), list) or not re.fullmatch(r'[\w:.-]{0,128}', data['currentTeamId'])):
            raise ValueError('invalid team identity')
        return data['currentTeamId']

    async def checkin_status(self, account_id):
        account = await self.get(account_id)
        try:
            data = await self._summary(account)
            state = data['dailyCheckIn']
            status, day = state['status'], state['businessDate']
            if status not in ('available', 'claimed', 'inactive') or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
                raise ValueError()
            challenge = self.reward_challenges.get(account_id)
            if status == 'available' and challenge and challenge['cycle'] == day and self._reward_valid(account, challenge):
                return await self._record_checkin(account_id, {'status': 'verification_required', 'cycle_date': day,
                                                               'message': '签到需要完成人机验证'})
            return await self._record_checkin(account_id, {'status': status, 'cycle_date': day, 'message': {'available': '今日可签到', 'claimed': '今日已签到', 'inactive': '当前不可签到'}[status]})
        except protocol.LoomyError as exc:
            raise AccountManagerError(str(exc), status_code=exc.status_code) from None
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise AccountManagerError('积分查询失败，请检查账号登录状态', status_code=502) from None

    async def checkin(self, account_id, auto=False):
        async with self.checkin_lock:
            account = await self.get(account_id)
            nonce = cycle = None
            stage = 'preflight'
            try:
                team = await self._team_identity(account)
                if team:
                    raise AccountManagerError('请先在 Loomy 切换到个人账号再签到', status_code=409)
                summary = await self._summary(account)
                daily = summary['dailyCheckIn']
                cycle = daily['businessDate']
                if not isinstance(cycle, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', cycle):
                    raise ValueError()
                if daily['status'] == 'claimed':
                    return await self._record_checkin(account_id, {'status': 'claimed', 'cycle_date': cycle, 'message': '今日已签到'})
                if daily['status'] == 'inactive':
                    return await self._record_checkin(account_id, {'status': 'inactive', 'cycle_date': cycle, 'message': '当前不可签到'})
                if daily['status'] != 'available':
                    raise ValueError('invalid check-in status')
                async with self.lock:
                    if auto and not self._runtime()['settings']['auto_checkin_enabled']:
                        return {'status': 'unknown', 'message': '自动签到已关闭'}
                    nonce = await asyncio.to_thread(self._reserve_checkin, account_id, cycle, auto=auto)
                if not nonce:
                    challenge = self.reward_challenges.get(account_id)
                    if challenge and challenge['cycle'] == cycle and challenge['expires'] > time.time() and challenge['identity'] == hashlib.sha256((account.get('website_cookie') or account['session']).encode()).digest():
                        return await self._record_checkin(account_id, {'status': 'verification_required', 'cycle_date': cycle, 'message': '签到需要完成人机验证'})
                    return await self._record_checkin(account_id, {'status': 'unknown', 'cycle_date': cycle, 'message': '此前签到结果未确认；请稍后查询状态，再手动重试'})
                cookie = account.get('website_cookie')
                async with httpx.AsyncClient(timeout=30, follow_redirects=False, cookies={'loomy_web_session': cookie} if cookie else None) as client:
                    evidence = await self.device_evidence.for_grant(account)
                    stage = 'send'
                    result = await protocol.workspace(client, 'points/daily-check-in', {'businessDate': cycle}, token=None if cookie else account['session'], **({'evidence': evidence} if evidence else {}))
                stage = 'verify'
                if await self._team_identity(account) != team:
                    raise ValueError('team identity changed')
                if result.get('dailyCheckIn', {}).get('status') != 'claimed' or result['dailyCheckIn'].get('businessDate') != cycle:
                    raise ValueError()
                from codebuddy_proxy.balance_cache import balance_cache
                balance_cache.invalidate(self.root, 'loomy', account_id)
                await asyncio.to_thread(self._finish_checkin_attempt, account_id, cycle, nonce, 'claimed')
                state = {'status': 'claimed', 'cycle_date': cycle, 'message': '签到成功'}
            except protocol.LoomyError as exc:
                if stage == 'send' and exc.code == 'FREE_REWARD_VERIFICATION_REQUIRED' and nonce:
                    challenge = self._reward_challenge(exc.challenge)
                    if challenge:
                        await asyncio.to_thread(self._finish_checkin_attempt, account_id, cycle, nonce, 'challenge', challenge['expires'])
                        self.reward_challenges[account_id] = {**challenge, 'cycle': cycle, 'nonce': nonce,
                            'identity': hashlib.sha256((account.get('website_cookie') or account['session']).encode()).digest(), 'attempts': 0}
                        state = {'status': 'verification_required', 'cycle_date': cycle, 'message': '签到需要完成人机验证'}
                        return await self._record_checkin(account_id, state)
                rejected = stage == 'send' and 400 <= exc.status_code < 500 and exc.status_code not in (408, 409, 429)
                await asyncio.to_thread(self._finish_checkin_attempt, account_id, cycle, nonce, 'rejected' if rejected else 'unknown')
                if self.logger:
                    self.logger('loomy_checkin_upstream_error', account_id=account_id, upstream_status=exc.status_code,
                                upstream_code=exc.code, outcome='rejected' if rejected else 'unknown')
                if not auto and stage != 'verify':
                    raise AccountManagerError(str(exc), status_code=exc.status_code) from None
                state = {'status': 'unknown', 'message': '签到结果未确认，请先查询状态' if stage == 'verify' else str(exc)}
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                await asyncio.to_thread(self._finish_checkin_attempt, account_id, cycle, nonce, 'unknown')
                state = {'status': 'unknown', 'message': '签到结果未确认，请先查询状态后再决定是否重试'}
            self.checkins[account_id] = state
            return await self._record_checkin(account_id, state)

    @staticmethod
    def _reward_challenge(value):
        if not isinstance(value, dict):
            return None
        verification, captcha, expires = value.get('verificationId'), value.get('captchaId'), value.get('expiresAt')
        if not isinstance(verification, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{8,256}', verification):
            return None
        if not isinstance(captcha, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', captcha):
            return None
        try:
            deadline = datetime.fromisoformat(expires.replace('Z', '+00:00')).timestamp() if isinstance(expires, str) else expires / 1000
        except (ValueError, TypeError, OverflowError):
            return None
        if not isinstance(deadline, (int, float)) or not math.isfinite(deadline) or not time.time() < deadline <= time.time() + 900:
            return None
        return {'verification_id': verification, 'captcha_id': captcha, 'expires': deadline}

    async def reward_challenge(self, account_id):
        async with self.checkin_lock:
            account = await self.get(account_id)
            challenge = self.reward_challenges.get(account_id)
            if not challenge:
                self._reward_event(account_id, 'empty')
                return {'status': 'empty'}
            if not self._reward_valid(account, challenge):
                self.reward_challenges.pop(account_id, None)
                await asyncio.to_thread(self._finish_checkin_attempt, account_id, challenge['cycle'], challenge['nonce'], 'rejected')
                self._reward_event(account_id, 'expired')
                return {'status': 'expired'}
            self._reward_event(account_id, 'opened')
            return {'status': 'pending', 'captcha_id': challenge['captcha_id'], 'expires_at': int(challenge['expires'] * 1000)}

    async def verify_reward(self, account_id, materials):
        keys = ('lot_number', 'captcha_output', 'pass_token', 'gen_time')
        if not isinstance(materials, dict) or set(materials) != set(keys) or any(not isinstance(materials.get(k), str) or not 0 < len(materials[k]) <= 4096 or re.search(r'[\x00-\x1f\x7f]', materials[k]) for k in keys):
            raise AccountManagerError('安全验证结果无效', status_code=400)
        async with self.checkin_lock:
            account = await self.get(account_id)
            challenge = self.reward_challenges.get(account_id)
            if not challenge or not self._reward_valid(account, challenge):
                self._reward_event(account_id, 'expired')
                raise AccountManagerError('安全验证已过期，请重新签到', status_code=409)
            if challenge['attempts'] >= 3:
                raise AccountManagerError('安全验证次数已用尽，请重新签到', status_code=409)
            challenge['attempts'] += 1
            self._reward_event(account_id, 'submitted')
            cookie = account.get('website_cookie')
            stage = 'verify'
            try:
                if await self._team_identity(account):
                    raise AccountManagerError('请先在 Loomy 切换到个人账号再签到', status_code=409)
                async with httpx.AsyncClient(timeout=30, follow_redirects=False, cookies={'loomy_web_session': cookie} if cookie else None) as client:
                    await protocol.workspace(client, 'points/reward-verification/verify', {'verificationId': challenge['verification_id'], **materials}, token=None if cookie else account['session'])
                    current = await self.get(account_id)
                    if hashlib.sha256((current.get('website_cookie') or current['session']).encode()).digest() != challenge['identity'] or await self._team_identity(account):
                        raise ValueError('account or team changed')
                    evidence = await self.device_evidence.for_grant(account)
                    stage = 'send'
                    result = await protocol.workspace(client, 'points/daily-check-in', {'businessDate': challenge['cycle']}, token=None if cookie else account['session'],
                        reward_verification=challenge['verification_id'], **({'evidence': evidence} if evidence else {}))
                    stage = 'confirm'
                if await self._team_identity(account) or result.get('dailyCheckIn', {}).get('status') != 'claimed' or result['dailyCheckIn'].get('businessDate') != challenge['cycle']:
                    raise ValueError('unconfirmed receipt')
                await asyncio.to_thread(self._finish_checkin_attempt, account_id, challenge['cycle'], challenge['nonce'], 'claimed')
                self.reward_challenges.pop(account_id, None)
                from codebuddy_proxy.balance_cache import balance_cache
                balance_cache.invalidate(self.root, 'loomy', account_id)
                return await self._record_checkin(account_id, {'status': 'claimed', 'cycle_date': challenge['cycle'], 'message': '签到成功'})
            except protocol.LoomyError as exc:
                if stage == 'verify' and exc.code == 'FREE_REWARD_VERIFICATION_INVALID' and challenge['attempts'] < 3:
                    raise AccountManagerError('安全验证未通过，请重试', status_code=400) from None
                state = 'rejected' if stage == 'verify' or stage == 'send' and 400 <= exc.status_code < 500 and exc.status_code not in (408, 409, 429) else 'unknown'
                self.reward_challenges.pop(account_id, None)
                await asyncio.to_thread(self._finish_checkin_attempt, account_id, challenge['cycle'], challenge['nonce'], state)
                raise AccountManagerError(str(exc) if state == 'rejected' else '签到结果未确认，请先查询状态', status_code=exc.status_code) from None
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, AccountManagerError):
                self.reward_challenges.pop(account_id, None)
                await asyncio.to_thread(self._finish_checkin_attempt, account_id, challenge['cycle'], challenge['nonce'], 'unknown' if stage != 'verify' else 'rejected')
                raise AccountManagerError('安全验证或签到结果未确认，请先查询状态', status_code=502) from None

    async def cancel_reward(self, account_id):
        async with self.checkin_lock:
            challenge = self.reward_challenges.pop(account_id, None)
            self._reward_event(account_id, 'cancelled')
            if challenge:
                await asyncio.to_thread(self._finish_checkin_attempt, account_id, challenge['cycle'], challenge['nonce'], 'rejected')
        return {'ok': True}

    async def run_pending(self):
        snapshot = await self.snapshot()
        if not snapshot['settings']['auto_checkin_enabled']:
            return
        for account in snapshot['accounts']:
            if not (await self.settings())['auto_checkin_enabled']:
                return
            if time.monotonic() < self.next_check.get(account['id'], 0):
                continue
            self.next_check[account['id']] = time.monotonic() + 300
            try:
                await self.checkin(account['id'], auto=True)
            except AccountManagerError as exc:
                await self._record_checkin(account['id'], {'status': 'unknown', 'message': exc.message})
                if self.logger:
                    self.logger('loomy_auto_checkin_error', account_id=account['id'], error_type=type(exc).__name__)

    async def start(self):
        await self.migrate_credentials()
        if self.task is None:
            self.task = asyncio.create_task(self._loop())

    async def _loop(self):
        while True:
            try:
                await self._expire_sms_jobs()
                await self.device_evidence.tick()
                await self.run_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self.logger:
                    self.logger('loomy_scheduler_error', error_type=type(exc).__name__)
            await asyncio.sleep(60)

    async def close(self):
        await self.device_evidence.close()
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        for job in self.jobs.values():
            await self._close_verification(job)
            await job['client'].aclose()
        self.jobs.clear()

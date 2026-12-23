"""Account-scoped Loomy Website device evidence; material remains in memory."""
import asyncio
import base64
import hashlib
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import httpx
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import loomy_protocol as protocol
from codebuddy_proxy import loomy_sandbox_browser as sandbox_browser

_ID = re.compile(r'^[A-Za-z0-9_-]{43}$')
_TOKEN = re.compile(r'^[\x21-\x7e]{1,16384}$')
_CONSENT = 'tencent-h5-20261125-v2'
_SDK = {'2.10.0-201000-700609B5173DE3D4-20261125143138', '2.5.2-200502-CD3FB30D7BE45EF4-20251215174550'}


def _identity(account):
    value = account.get('website_cookie') or account['session']
    return hashlib.sha256(value.encode()).digest()


def _b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode('ascii')


class LoomyDeviceEvidence:
    def __init__(self, accounts):
        self.accounts = accounts
        self.lock = asyncio.Lock()
        self.jobs = {}
        self.cache = {}
        self.ages = {}
        self.refresh_tasks = {}
        self.retry_at = {}
        self.last_used = {}
        self._missing_session_logged = set()
        self.closed = False
        self._sandbox = None

    @property
    def sandbox(self):
        """Lazily bound: construction must not require a writable store."""
        if self._sandbox is None:
            from codebuddy_proxy.loomy_sandbox_identity import SandboxIdentity
            self._sandbox = SandboxIdentity(self.accounts.root)
        return self._sandbox

    def _log(self, account_id, stage, outcome, *, error=None, status=None, code=None):
        if not getattr(self.accounts, 'logger', None):
            return
        fields = {'account_id': account_id, 'stage': stage, 'outcome': outcome}
        if error:
            fields['error_type'] = type(error).__name__
        if type(status) is int:
            fields['upstream_status'] = status
        if isinstance(code, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', code):
            fields['upstream_code'] = code
        try:
            self.accounts.logger('loomy_device_evidence', **fields)
        except Exception:
            pass

    def headers(self, account):
        entry = self.cache.get(account['id'])
        if not entry:
            return {}
        elapsed = time.monotonic() - entry['mono']
        if (entry['identity'] != _identity(account) or elapsed < 0 or elapsed >= entry['lifetime']
                or abs((time.time() - entry['wall']) - elapsed) > 5):
            self.cache.pop(account['id'], None)
            return {}
        return {'X-Loomy-Device-Token': entry['token'], 'X-Loomy-Risk-Authorized': 'true'}

    async def start(self, account_id, *, silent=False):
        if not silent:
            running = self.refresh_tasks.get(account_id)
            if running:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
        account = await self.accounts.get(account_id)
        async with self.lock:
            previous = self.jobs.get(account_id)
            if previous and time.monotonic() >= previous['deadline']:
                await self._cancel(account_id, previous)
            if account_id in self.jobs:
                raise AccountManagerError('设备资料授权正在进行，请先完成或取消', status_code=409)
            verifier = _b64(secrets.token_bytes(32))
            cookie = account.get('website_cookie')
            client = httpx.AsyncClient(timeout=15, follow_redirects=False, cookies={'loomy_web_session': cookie} if cookie else None)
            try:
                data = await protocol.workspace(client, 'device-evidence/requests', {'clientId': 'loomy-desktop', 'version': 1,
                    'codeChallengeMethod': 'S256', 'codeChallenge': _b64(hashlib.sha256(verifier.encode()).digest()),
                    **({'silent': True} if silent else {})}, token=None if cookie else account['session'])
                request_id, raw = data['requestId'], data['openUrl']
                url = urlsplit(raw)
                query, fragment = parse_qs(url.query), parse_qs(url.fragment)
                if (not _ID.fullmatch(request_id) or url.scheme != 'https' or url.netloc != 'loomy.xunfei.cn'
                        or url.path != '/auth/desktop/device-evidence' or set(query) != {'request_id'} or query['request_id'] != [request_id]
                        or set(fragment) != {'launch_ticket'} or len(fragment['launch_ticket']) != 1 or not _ID.fullmatch(fragment['launch_ticket'][0])):
                    raise ValueError('invalid evidence URL')
                lifetime = data.get('expiresIn')
                if type(lifetime) is not int or not 0 < lifetime <= 300:
                    raise ValueError('invalid evidence lifetime')
                self.jobs[account_id] = {'id': request_id, 'verifier': verifier, 'identity': _identity(account), 'client': client,
                                         'token': None if cookie else account['session'], 'deadline': time.monotonic() + lifetime}
                self._log(account_id, 'request', 'pending')
                return {'status': 'pending', 'open_url': raw, 'expires_in': lifetime}
            except protocol.LoomyError as exc:
                await client.aclose()
                self._log(account_id, 'request', 'failed', error=exc, status=exc.status_code, code=exc.code)
                if not cookie and exc.code == 'INVALID_REQUEST':
                    raise AccountManagerError('当前旧版登录态无法申请设备资料，请先使用 Loomy 2.0 重新登录', status_code=409) from None
                raise AccountManagerError(str(exc), status_code=exc.status_code) from None
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
                await client.aclose()
                self._log(account_id, 'request', 'failed', error=exc)
                raise AccountManagerError('无法启动 Loomy 设备资料授权，请检查登录状态', status_code=502) from None

    async def start_manual(self, account_id):
        """Open consent in the account's persistent, bound sandbox profile."""
        if not sandbox_browser.available():
            self._log(account_id, 'manual_open', 'blocked', code='SANDBOX_UNAVAILABLE')
            raise AccountManagerError('Loomy 沙箱不可用，已阻止设备授权', status_code=503)
        started = await self.start(account_id)
        job = self.jobs.get(account_id)
        if not job:
            raise AccountManagerError('设备授权状态已失效，请重新开始', status_code=409)
        from codebuddy_proxy.loomy_evidence_browser import EvidenceBrowser
        browser = EvidenceBrowser()
        try:
            sandbox = self.sandbox.bind(account_id)
            profile_dir = self.sandbox.browser_profile(account_id)
            await asyncio.wait_for(browser.open(
                started['open_url'], sandbox=sandbox, profile_dir=profile_dir,
                headless=False, restrict=False), 20)
            if not browser.sandboxed:
                raise RuntimeError('沙箱启动状态无法确认')
            async with self.lock:
                if self.jobs.get(account_id) is not job:
                    raise RuntimeError('设备授权状态已改变')
                job['browser'] = browser
            self._log(account_id, 'manual_open', 'sandboxed')
            return {'status': 'pending', 'sandboxed': True, 'expires_in': started['expires_in']}
        except (Exception, asyncio.CancelledError) as exc:
            try:
                await browser.close()
            except Exception:
                pass
            async with self.lock:
                if self.jobs.get(account_id) is job:
                    await self._cancel(account_id, job)
            if isinstance(exc, asyncio.CancelledError):
                raise
            self._log(account_id, 'manual_open', 'failed', error=exc)
            raise AccountManagerError('隔离浏览器启动失败，设备授权已停止', status_code=503) from None

    async def poll(self, account_id):
        account = await self.accounts.get(account_id)
        async with self.lock:
            job = self.jobs.get(account_id)
            if not job:
                return {'status': 'ready' if self.headers(account) else 'empty'}
            if job['identity'] != _identity(account) or time.monotonic() >= job['deadline']:
                await self._cancel(account_id, job)
                self._log(account_id, 'result', 'expired')
                return {'status': 'expired'}
            body = {'requestId': job['id'], 'codeVerifier': job['verifier']}
            started = time.monotonic()
            try:
                result = await protocol.workspace(job['client'], 'device-evidence/result', body, token=job['token'])
                state = result.get('state')
                if state in ('waiting', 'collecting', 'ready'):
                    return {'status': 'pending'}
                if state != 'delivered':
                    if state not in ('skipped', 'failed', 'cancelled', 'expired', 'completed'):
                        raise ValueError('invalid state')
                    await self._cancel(account_id, job)
                    self._log(account_id, 'result', state)
                    return {'status': 'failed' if state == 'completed' else state}
                token, completion, remaining = result.get('deviceToken'), result.get('completionToken'), result.get('remainingMs')
                if (not isinstance(token, str) or not _TOKEN.fullmatch(token) or not isinstance(completion, str) or not _ID.fullmatch(completion)
                        or result.get('consentVersion') != _CONSENT or result.get('sdkVersion') not in _SDK
                        or type(remaining) is not int or not 0 < remaining <= 28 * 60 * 1000):
                    raise ValueError('invalid device evidence')
                now = time.monotonic()
                lifetime = remaining / 1000 - (now - started) - 1
                digest = hashlib.sha256(token.encode()).digest()
                previous = self.ages.get(digest)
                if previous is not None:
                    lifetime = min(lifetime, previous[0] - now)
                if lifetime <= 0:
                    raise ValueError('expired device evidence')
                current = await self.accounts.get(account_id)
                if _identity(current) != job['identity']:
                    await self._cancel(account_id, job)
                    return {'status': 'expired'}
                self.ages = {key: entry for key, entry in self.ages.items() if time.time() - entry[1] <= 3600}
                self.ages[digest] = (now + lifetime, time.time())
                lead = min(180 + secrets.randbelow(181), lifetime / 2)
                self.cache[account_id] = {'identity': job['identity'], 'token': token, 'mono': now, 'wall': time.time(), 'lifetime': lifetime, 'renew_after': now + lifetime - lead}
                self.retry_at.pop(account_id, None)
                if account_id not in self.last_used:
                    self.last_used[account_id] = now
                try:
                    await protocol.workspace(job['client'], 'device-evidence/complete', {**body, 'completionToken': completion}, token=job['token'])
                except (protocol.LoomyError, httpx.HTTPError):
                    pass
                self.jobs.pop(account_id, None)
                await self._close_browser(account_id, job)
                await job['client'].aclose()
                self._log(account_id, 'result', 'ready')
                return {'status': 'ready'}
            except protocol.LoomyError as exc:
                self._log(account_id, 'result', 'failed', error=exc, status=exc.status_code, code=exc.code)
                raise AccountManagerError(str(exc), status_code=exc.status_code) from None
            except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
                await self._cancel(account_id, job)
                self._log(account_id, 'result', 'failed', error=exc)
                raise AccountManagerError('获取 Loomy 设备资料失败，请重新授权', status_code=502) from None

    async def _close_browser(self, account_id, job):
        browser = job.pop('browser', None)
        if browser:
            try:
                await browser.close()
            except Exception:
                self._log(account_id, 'manual_cleanup', 'failed')

    async def _cancel(self, account_id, job):
        self.jobs.pop(account_id, None)
        await self._close_browser(account_id, job)
        try:
            await asyncio.wait_for(protocol.workspace(job['client'], 'device-evidence/cancel', {'requestId': job['id'], 'codeVerifier': job['verifier']}, token=job['token']), 3)
        except (protocol.LoomyError, httpx.HTTPError, asyncio.TimeoutError):
            pass
        finally:
            await job['client'].aclose()

    async def cancel(self, account_id, *, expected=None):
        async with self.lock:
            job = self.jobs.get(account_id)
            if job and (expected is None or expected is job):
                await self._cancel(account_id, job)
        return {'ok': True}

    def note(self, account, *, touch=True):
        """Schedule one consented renewal; never block model execution."""
        ident = account['id']
        if self.closed:
            return
        if not account.get('website_cookie'):
            if ident not in self._missing_session_logged:
                self._missing_session_logged.add(ident)
                self._log(ident, 'silent_refresh', 'skipped', code='WEBSITE_SESSION_MISSING')
            return
        self._missing_session_logged.discard(ident)
        if touch:
            self.last_used[ident] = time.monotonic()
        current = self.headers(account)
        entry = self.cache.get(ident)
        if (ident in self.refresh_tasks or ident in self.jobs
                or time.monotonic() < self.retry_at.get(ident, 0)
                or current and time.monotonic() < entry.get('renew_after', entry['mono'] + entry['lifetime'] / 2)):
            return
        task = asyncio.create_task(self._refresh(ident))
        self.refresh_tasks[ident] = task
        task.add_done_callback(lambda done: self.refresh_tasks.pop(ident, None) if self.refresh_tasks.get(ident) is done else None)

    async def tick(self):
        now = time.monotonic()
        for ident, used in list(self.last_used.items()):
            if now - used > 1800:
                self.last_used.pop(ident, None)
                continue
            try:
                self.note(await self.accounts.get(ident), touch=False)
            except AccountManagerError:
                continue

    async def for_grant(self, account):
        self.note(account)
        task = self.refresh_tasks.get(account['id'])
        if not self.headers(account) and task:
            try:
                await asyncio.wait_for(asyncio.shield(task), 5)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
        return self.headers(account)

    async def _refresh(self, account_id):
        from codebuddy_proxy.loomy_evidence_browser import EvidenceBrowser
        browser = EvidenceBrowser()
        active_job = None
        try:
            if not sandbox_browser.available():
                self._log(account_id, 'silent_refresh', 'blocked', code='SANDBOX_UNAVAILABLE')
                self.retry_at[account_id] = time.monotonic() + 300
                return
            job = await self.start(account_id, silent=True)
            active_job = self.jobs.get(account_id)
            try:
                sandbox = self.sandbox.bind(account_id)
            except (ValueError, AttributeError, OSError) as exc:
                self._log(account_id, 'sandbox_identity', 'failed', error=exc)
                raise
            if not sandbox:
                raise RuntimeError('Loomy 沙箱不可用')
            profile_dir = self.sandbox.browser_profile(account_id)
            await asyncio.wait_for(browser.open(job['open_url'], sandbox=sandbox,
                                                profile_dir=profile_dir), 15)
            if not browser.sandboxed:
                raise RuntimeError('未确认沙箱状态')
            self._log(account_id, 'silent_refresh', 'sandboxed')
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                result = await self.poll(account_id)
                if result['status'] == 'ready':
                    self._log(account_id, 'silent_refresh', 'ready')
                    return
                if result['status'] != 'pending':
                    raise RuntimeError('设备资料后台采集未完成')
                await asyncio.sleep(2)
            raise TimeoutError('设备资料后台采集超时')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Consent failures should not continuously open a browser or retry upstream.
            self.retry_at[account_id] = time.monotonic() + (1800 if getattr(exc, 'status_code', None) == 403 else 300)
            self._log(account_id, 'silent_refresh', 'failed', error=exc, status=getattr(exc, 'status_code', None))
        finally:
            try:
                await browser.close()
            except Exception as exc:
                self._log(account_id, 'silent_cleanup', 'failed', error=exc)
            if active_job:
                async with self.lock:
                    if self.jobs.get(account_id) is active_job:
                        await self._cancel(account_id, active_job)

    async def close(self):
        self.closed = True
        tasks = list(self.refresh_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.refresh_tasks.clear()
        async with self.lock:
            for account_id, job in list(self.jobs.items()):
                await self._cancel(account_id, job)
            self.cache.clear()

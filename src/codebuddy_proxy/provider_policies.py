"""Provider-specific error rules and bounded, account-scoped retry handling."""
import asyncio
import copy
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import json
import math
import random
from pathlib import Path
import re
import time

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json, _root_lock
from codebuddy_proxy.workbuddy_effort import FlashRequestError
from codebuddy_proxy.routing_diagnostics import current_trace, error_fields, safe_text


KINDS = ('rate_limit', 'busy', 'quota', 'quota_window', 'auth', 'error')
# Wait for an existing recovery probe without sending another upstream request.
PROBE_WAIT_SECONDS = 15
DEFAULT_RULES = [{
    'id': 'loomy-429', 'enabled': True, 'provider': 'loomy', 'match': {'http_status': 429},
    'kind': 'rate_limit', 'check_balance': True,
    'retry': {'enabled': True, 'interval_seconds': 1, 'max_retries': 3,
              'max_wait_seconds': 10, 'respect_retry_after': True},
    'on_exhausted': 'return_error',
}]


class PolicyError(ValueError):
    pass


def validate_rules(rules):
    if not isinstance(rules, list) or len(rules) > 100:
        raise PolicyError('异常策略最多 100 条')
    ids = set()
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {'id','enabled','provider','match','kind','check_balance','retry','on_exhausted'}:
            raise PolicyError('异常策略字段无效')
        rid = rule['id']
        if not isinstance(rid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', rid) or rid in ids:
            raise PolicyError('规则 ID 无效或重复')
        ids.add(rid)
        if rule['provider'] not in ('workbuddy','trae','loomy','qoder-cn','qoder-global','dumate','codearts') or rule['kind'] not in KINDS or rule['on_exhausted'] not in ('return_error','switch'):
            raise PolicyError('供应商、业务类型或处理动作无效')
        if type(rule['enabled']) is not bool or type(rule['check_balance']) is not bool:
            raise PolicyError('策略开关必须是布尔值')
        match = rule['match']
        if not isinstance(match, dict) or not match or set(match) - {'http_status','business_code','error_type'}:
            raise PolicyError('至少填写一种错误匹配条件')
        for key, value in match.items():
            if key == 'http_status':
                if type(value) is not int or not 400 <= value <= 599:
                    raise PolicyError('状态码须为 400 至 599')
            elif not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise PolicyError('业务码或错误类型无效')
        retry = rule['retry']
        if not isinstance(retry, dict) or set(retry) != {'enabled','interval_seconds','max_retries','max_wait_seconds','respect_retry_after'}:
            raise PolicyError('重试配置无效')
        if type(retry['enabled']) is not bool or type(retry['respect_retry_after']) is not bool:
            raise PolicyError('重试开关必须是布尔值')
        for key, minimum, maximum in [('interval_seconds',.1,300),('max_wait_seconds',0,300)]:
            value = retry[key]
            if type(value) not in (int,float) or not math.isfinite(value) or not minimum <= value <= maximum:
                raise PolicyError('重试间隔须为 0.1–300 秒，总等待上限为 0–300 秒')
        if type(retry['max_retries']) is not int or not 0 <= retry['max_retries'] <= 10:
            raise PolicyError('额外重试次数须为 0–10')


class ProviderPolicies:
    def __init__(self, root):
        self.path = Path(root) / 'provider-error-policies.json'
        self.lock = _root_lock(Path(root))

    def read(self):
        with self.lock:
            if not self.path.exists():
                return {'version':1, 'revision':0, 'rules':copy.deepcopy(DEFAULT_RULES)}
            try:
                data = json.loads(self.path.read_text('utf-8'))
                if not isinstance(data, dict) or data.get('version') != 1 or type(data.get('revision')) is not int or data['revision'] < 1:
                    raise ValueError()
                validate_rules(data.get('rules'))
                return data
            except (OSError, ValueError, TypeError):
                raise PolicyError('供应商异常策略配置损坏') from None

    def save(self, rules, revision):
        validate_rules(rules)
        with self.lock:
            old = self.read()
            if type(revision) is not int or revision != old['revision']:
                raise PolicyError('策略已被其他操作修改，请重新加载后再保存')
            data = {'version':1, 'revision':revision+1, 'rules':rules}
            _atomic_json(self.path, data)
            return data


@dataclass
class Failure:
    status: int  # 供策略匹配的规范化状态码
    transport_status: int  # 上游实际 HTTP 状态，流内错误可能仍为 200
    code: str | None = None  # 供应商业务错误码
    error_type: str | None = None  # 协议错误类型
    message: str = 'Upstream request failed'  # 脱敏后的错误摘要
    retry_after: str | None = None  # 上游 Retry-After 秒数或 HTTP 日期
    request_id: str | None = None  # 用于关联上游诊断的请求标识

    @classmethod
    def build(cls, status, error, headers=None, transport_status=None, *, secrets=()):
        if isinstance(error,dict) and isinstance(error.get('detail'),dict):
            error = error['detail']
        fields = error_fields(error, secrets=secrets)
        code, kind = fields.get('upstream_code'), fields.get('upstream_error_type')
        logical = status
        if status < 400:
            logical = 429 if code == '429' or kind in ('rate_limit_error','insufficient_quota') else 401 if kind=='authentication_error' else 503 if kind in ('overloaded_error','server_busy') else 502
        return cls(logical, status if transport_status is None else transport_status, code, kind,
                   fields.get('upstream_reason') or 'Upstream request failed',
                   safe_text((headers or {}).get('retry-after'),128),fields.get('upstream_request_id'))

    @classmethod
    def from_exception(cls, exc):
        stored = getattr(exc, 'provider_failure', None)
        if isinstance(stored, cls):
            return stored
        detail = exc.detail if isinstance(exc.detail, dict) else {'message':exc.detail}
        return cls.build(exc.status_code, detail, exc.headers)

    @classmethod
    def from_response(cls, response):
        stored = getattr(response, 'provider_failure', None)
        if isinstance(stored, cls):
            return stored
        if not isinstance(response, JSONResponse):
            return None
        try:
            data = json.loads(response.body)
        except (ValueError, TypeError):
            data = {}
        if response.status_code < 400 and not (isinstance(data,dict) and isinstance(data.get('error'),dict)):
            return None
        return cls.build(response.status_code, data, response.headers)

    def error(self):
        result = {'message':self.message,'type':self.error_type or 'upstream_error'}
        if self.code is not None:
            result['code'] = self.code
        if self.request_id is not None:
            result['request_id'] = self.request_id
        return result

    def delay_hint(self):
        if not self.retry_after:
            return None
        try:
            delay = float(self.retry_after)
        except ValueError:
            try:
                delay = parsedate_to_datetime(self.retry_after).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                return None
        return delay if math.isfinite(delay) and 0 <= delay <= 7*86400 else None

    def response(self, delay=None):
        headers = {'Retry-After':str(max(0,math.ceil(delay)))} if delay is not None else None
        if headers is None and self.delay_hint() is not None:
            headers = {'Retry-After':self.retry_after}
        response = JSONResponse({'error':self.error()},status_code=self.status,headers=headers)
        response.provider_failure = self
        return response


def confirmed_kind(provider, failure):
    kind, text = (failure.error_type or '').lower(), failure.message.lower()
    if provider == 'trae' and failure.status != 401:
        from codebuddy_proxy.trae_errors import terminal_kind
        terminal = terminal_kind(failure.code, failure.message)
        if terminal:
            return terminal
    if provider == 'workbuddy' and failure.code == '11140':
        return 'restricted'
    if provider == 'workbuddy' and failure.code == '6004':
        return 'quota_window'
    if failure.status == 401 or kind == 'authentication_error':
        return 'auth'
    if ((provider == 'workbuddy' and failure.code == '14018') or kind == 'insufficient_quota'
            or any(word in text for word in ('余额不足','积分不足','额度耗尽','额度已用完','额度已用尽','usage quota exhausted','credits exhausted','insufficient balance'))):
        return 'quota'
    return None


def match_rule(document, provider, failure):
    if provider == 'trae' and confirmed_kind(provider, failure) in ('access_rejected', 'bad_request'):
        return None
    rules = [rule for rule in document['rules'] if rule['enabled'] and rule['provider'] == provider]
    def matches(rule):
        values = {'http_status':failure.status,'business_code':failure.code,'error_type':failure.error_type}
        return all(values.get(key) == value for key,value in rule['match'].items())
    for rule in rules:
        if any(key in rule['match'] for key in ('business_code','error_type')) and matches(rule):
            return rule
    if confirmed_kind(provider,failure):
        return None
    return next((rule for rule in rules if matches(rule)),None)


class PolicyRuntime:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.gates = {}
        self.balances = {}
        self.recent_limits = {}

    def key(self, root, revision, target, model):
        return (id(asyncio.get_running_loop()),str(root),revision,target['provider'],target['account_id'],model)

    def note_limit(self, key):
        now = self.clock()
        recent = [stamp for stamp in self.recent_limits.get(key, ()) if stamp > now - 60]
        recent.append(now)
        self.recent_limits[key] = recent[-10:]
        if len(self.recent_limits) > 2000:
            self.recent_limits = {k: v for k, v in self.recent_limits.items() if v and v[-1] > now - 60}

    def recent_limit_count(self, root, revision, target, model):
        key = self.key(root, revision, target, model)
        now = self.clock()
        return sum(stamp > now - 60 for stamp in self.recent_limits.get(key, ()))

    def block(self, key, failure, delay, rule, exhausted=False):
        # A failed probe installs a new gate before its retry loop releases the old one.
        self.release(self.gates.get(key))
        self.gates[key] = {'until':self.clock()+delay,'failure':failure,'rule':rule,'probe':False,'exhausted':exhausted}
        if len(self.gates)>2000:
            self.gates = {k:v for k,v in self.gates.items() if v['until']+300 >= self.clock()}

    def enter(self, key):
        gate = self.gates.get(key)
        if gate is None:
            return None, None
        delay = gate['until'] - self.clock()
        if gate['probe'] or delay > 0:
            response = gate['failure'].response(max(1,delay))
            response.policy_rule = gate['rule']
            response.policy_gate_reason = 'probe_in_progress' if gate['probe'] else 'backoff'
            response.policy_probe_done = gate.get('probe_done')
            response.policy_can_switch = gate['exhausted']
            response.policy_cooldown = max(1,delay)
            return response, None
        gate['probe'] = True
        if gate['exhausted']:
            gate['probe_done'] = asyncio.Event()
        return None, gate

    def release(self, gate):
        if gate is not None:
            gate['probe'] = False
            done = gate.pop('probe_done', None)
            if done is not None:
                done.set()

    def model_status(self, root, revision):
        loop = id(asyncio.get_running_loop())
        now, wall = self.clock(),time.time()
        return [{'provider':key[3],'account_id':key[4],'upstream_model':key[5],
                 'blocked_until':wall+gate['until']-now,'failures':0,'reason':gate['rule']['kind'],
                 'rule_id':gate['rule']['id'],'probing':gate['probe']}
                for key,gate in tuple(self.gates.items()) if key[:3]==(loop,str(root),revision)]

    def clear_quota(self, root, revision, provider, account, model):
        key = (id(asyncio.get_running_loop()), str(root), revision, provider, account, model)
        gate = self.gates.get(key)
        if gate is None or gate['rule']['kind'] != 'quota' or gate['probe']:
            return False
        del self.gates[key]
        return True

    async def balance(self, key, fetch):
        now = self.clock()
        entry = self.balances.get(key)
        if entry is not None and (not entry['task'].done() or now-entry['at'] < 5):
            facts = await asyncio.shield(entry['task'])
            return {**facts, 'shared':True}
        async def query():
            try:
                data = await asyncio.wait_for(fetch(),3)
                remaining = data.get('remaining')
                if type(remaining) not in (int,float) or not math.isfinite(remaining) or remaining < 0:
                    raise ValueError()
                return {'status':'positive' if remaining>0 else 'zero','remaining':remaining,
                        'scope':'account','partial':data.get('partial') is True,'queried_at':time.time()}
            except Exception as exc:
                return {'status':'unknown','scope':'account','error_type':type(exc).__name__,'queried_at':time.time()}
        task = asyncio.create_task(query())
        self.balances[key] = {'task':task,'at':now}
        if len(self.balances)>1000:
            self.balances = {k:v for k,v in self.balances.items() if not v['task'].done() or now-v['at']<60}
        return {**await asyncio.shield(task),'shared':False}


runtime = PolicyRuntime()


async def fetch_balance(manager, target, *, max_age=60):
    from codebuddy_proxy.balance_cache import balance_cache
    return await balance_cache.get(manager.store.root, target['provider'], target['account_id'],
                                   lambda: _fetch_balance(manager, target), max_age=max_age)


async def _fetch_balance(manager, target):
    if target['provider'] == 'codearts':
        from codebuddy_proxy.model_routing import get_codearts_accounts
        from codebuddy_proxy.codearts_gateway import credits_for_account
        accounts = get_codearts_accounts(manager)
        if accounts is None:
            raise ValueError('CodeArts balance is unavailable')
        return await credits_for_account(accounts, target['account_id'])
    if target['provider'] == 'dumate':
        from codebuddy_proxy.model_routing import get_dumate_accounts
        accounts = get_dumate_accounts(manager)
        if accounts is None:
            raise ValueError('DuMate balance is unavailable')
        return await accounts.credits(target['account_id'])
    if target['provider'].startswith('qoder-'):
        from codebuddy_proxy.model_routing import get_qoder_accounts
        result = await get_qoder_accounts(manager, target['provider'][6:]).operate(target['account_id'], 'credits')
        if result['status'] not in ('ok', 'partial'):
            raise ValueError('Qoder balance is unavailable')
        return {**result, 'partial': result['status'] == 'partial'}
    if target['provider']=='loomy':
        from codebuddy_proxy.model_routing import get_loomy_accounts
        return await get_loomy_accounts(manager).credits(target['account_id'])
    from codebuddy_proxy.account_credits import workbuddy_credits, trae_credits
    if target['provider']=='workbuddy':
        return await workbuddy_credits(manager.store.get_client(target['account_id']))
    return await trae_credits(manager.trae_accounts,target['account_id'])


async def standalone_policy(request, provider, body, accounts, account_id, send):
    from codebuddy_proxy.routing_diagnostics import RouteTrace, session_hash
    if (not isinstance(body,dict) or not isinstance(body.get('model'),str) or not body['model'].strip()
            or not isinstance(body.get('messages'),list) or 'stream' in body and type(body['stream']) is not bool):
        return await send(account_id)
    manager = request.app.state.trae_get_account_manager()
    try:
        document = ProviderPolicies(manager.store.root).read()
    except PolicyError as exc:
        raise HTTPException(503,str(exc)) from None
    if not any(rule['enabled'] and rule['provider']==provider for rule in document['rules']):
        return await send(account_id)
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    try:
        if provider=='loomy':
            record = await accounts.get(account_id)
        else:
            from codebuddy_proxy.trae_accounts import selected_record
            from codebuddy_proxy.trae_gateway import prepare_body
            try:
                prepare_body(body,'validation','validation','validation')
            except (ValueError,TypeError,AttributeError):
                raise HTTPException(400,'Invalid Trae chat request') from None
            with accounts.lock:
                record = selected_record(accounts,account_id)
    except AccountManagerError as exc:
        raise HTTPException(409,exc.message) from None
    except ValueError:
        raise HTTPException(409,'供应商账号不可用') from None
    target = {'provider':provider,'account_id':record['id']}
    trace = (current_trace.get() or RouteTrace()).bind(provider=provider,account_id=record['id'],
                public_model=safe_text(body['model'],256),session_hash=session_hash(body,request.headers))
    runner = PolicyRunner(manager.store.root,document,lambda selected:fetch_balance(manager,selected))
    response = await runner.run(lambda:send(record['id']),target,body['model'],trace,False)
    if isinstance(response,StreamingResponse):
        from codebuddy_proxy.model_failover import observe_response
        response = observe_response(response,manager.store.root,body['model'],target,target,[],recorder=lambda outcome:None,trace=trace,
                    classifier=lambda error:runner.stream_outcome(error,target,body['model'],trace,lambda *args:None,False))
    return response


class PolicyRunner:
    def __init__(self, root, document, balance_fetch, state=None, sleep=asyncio.sleep):
        self.root, self.document, self.balance_fetch = root,document,balance_fetch
        self.runtime, self.sleep = state or runtime, sleep

    def match(self, provider, failure):
        return match_rule(self.document,provider,failure)

    async def run(self, send, target, model, trace, allow_switch):
        key = self.runtime.key(self.root,self.document['revision'],target,model)
        retries, waited, balance_checked = 0,0,False
        waited_for_probe = False
        while True:
            blocked, lease = self.runtime.enter(key)
            if blocked is not None:
                rule = blocked.policy_rule
                if (blocked.policy_probe_done is not None and not waited_for_probe
                        and rule['retry']['enabled'] and rule['kind'] in ('busy', 'rate_limit')):
                    from codebuddy_proxy import traffic
                    waited_for_probe = True
                    trace.emit('provider_probe_wait', rule_id=rule['id'], timeout_seconds=PROBE_WAIT_SECONDS)
                    try:
                        with traffic.meter.retry_wait(target['provider'], target['account_id'], model):
                            await asyncio.wait_for(blocked.policy_probe_done.wait(), PROBE_WAIT_SECONDS)
                    except asyncio.TimeoutError:
                        trace.emit('provider_probe_wait_timeout', rule_id=rule['id'])
                    # Re-read the gate on success, cancellation of its owner, or timeout.
                    continue
                switch = rule['on_exhausted']=='switch' and allow_switch and blocked.policy_can_switch
                if switch:
                    blocked.policy_switch_outcome = rule['kind'] if rule['kind'] in ('quota','quota_window','auth') else 'temporary'
                else:
                    blocked.policy_terminal = True
                trace.emit('provider_policy_throttled',rule_id=rule['id'],business_kind=rule['kind'],policy_revision=self.document['revision'],
                           retry_after=blocked.headers.get('retry-after'),gate_reason=blocked.policy_gate_reason,
                           action='switch' if switch else 'return_error')
                return blocked
            call_trace = trace.bind(policy_retry=retries)
            token = current_trace.set(call_trace)
            try:
                try:
                    response = await send()
                except FlashRequestError as exc:
                    # A local capability decision is terminal, never a provider failure.
                    result = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
                    result.policy_terminal = True
                    return result
                except HTTPException as exc:
                    if getattr(exc, 'trae_local_auth', False):
                        raise
                    failure = Failure.from_exception(exc)
                    if self.match(target['provider'],failure) is None:
                        if failure.status == 429 and confirmed_kind(target['provider'], failure) is None:
                            self.runtime.note_limit(key)
                        raise
                    response = failure.response()
                if isinstance(response,StreamingResponse) and any(rule['enabled'] and rule['provider']==target['provider'] for rule in self.document['rules']):
                    from codebuddy_proxy.model_failover import preflight_stream
                    response = await preflight_stream(response,target['provider'],policy_matcher=self.match,only_policy=True)
                failure = Failure.from_response(response)
                rule = self.match(target['provider'],failure) if failure else None
                if failure and failure.status == 429 and confirmed_kind(target['provider'], failure) is None:
                    self.runtime.note_limit(key)
                if rule is None:
                    if failure is None:
                        if lease is not None and self.runtime.gates.get(key) is lease:
                            self.runtime.gates.pop(key,None)
                    elif response.status_code<400 and confirmed_kind(target['provider'],failure):
                        return failure.response()
                    return response
                trace.emit('provider_policy_matched',rule_id=rule['id'],policy_revision=self.document['revision'],
                           business_kind=rule['kind'],upstream_status=failure.transport_status,
                           normalized_status=failure.status,upstream_code=failure.code,
                           upstream_error_type=failure.error_type,upstream_reason=failure.message,retry=retries,
                           check_balance=rule['check_balance'],retry_settings=rule['retry'],on_exhausted=rule['on_exhausted'])
                settings = rule['retry']
                hint = failure.delay_hint() if settings['respect_retry_after'] else None
                backoff = settings['interval_seconds'] * (2 ** retries) * random.uniform(1.0, 1.2)
                delay = max(backoff, hint or 0)
                self.runtime.block(key,failure,delay,rule)
                lease = self.runtime.gates[key]
                lease['probe'] = True
                if rule['check_balance'] and not balance_checked:
                    from codebuddy_proxy import traffic
                    with traffic.meter.retry_wait(target['provider'], target['account_id'], model):
                        facts = await self.runtime.balance(key[:-1],lambda:self.balance_fetch(target))
                    trace.emit('provider_policy_balance',rule_id=rule['id'],**facts)
                    balance_checked = True
                if settings['enabled'] and retries < settings['max_retries'] and waited+delay <= settings['max_wait_seconds']:
                    deadline = self.runtime.clock()+delay
                    lease['until'] = deadline
                    trace.emit('provider_policy_retry',rule_id=rule['id'],policy_revision=self.document['revision'],
                               retry=retries+1,max_retries=settings['max_retries'],delay_seconds=delay,
                               delay_source='retry_after' if hint is not None and hint>=backoff else 'backoff')
                    from codebuddy_proxy import traffic
                    with traffic.meter.retry_wait(target['provider'], target['account_id'], model):
                        await self.sleep(delay)
                        while self.runtime.clock() < deadline:
                            await self.sleep(max(.001,deadline-self.runtime.clock()))
                    retries += 1
                    waited += delay
                    continue
                cooldown = max(10,hint or 0)
                if rule['kind'] in ('quota','quota_window','auth'):
                    from codebuddy_proxy.model_failover import cooldown_seconds
                    cooldown = cooldown_seconds(response,failure.error(),'auth' if rule['kind']=='auth' else 'quota')
                switch = rule['on_exhausted']=='switch' and allow_switch
                trace.emit('provider_policy_finished',rule_id=rule['id'],policy_revision=self.document['revision'],
                           business_kind=rule['kind'],retries=retries,waited_seconds=waited,
                           stop_reason='retry_disabled' if not settings['enabled'] else 'retry_limit' if retries>=settings['max_retries'] else 'wait_budget',
                           action='switch' if switch else 'return_error',cooldown_seconds=cooldown,
                           switch_requested=rule['on_exhausted']=='switch',switch_allowed=allow_switch)
                self.runtime.block(key,failure,cooldown,rule,exhausted=True)
                result = failure.response(cooldown)
                if switch:
                    result.policy_switch_outcome = rule['kind'] if rule['kind'] in ('quota','quota_window','auth') else 'temporary'
                    result.policy_cooldown = cooldown
                else:
                    result.policy_terminal = True
                return result
            finally:
                current_trace.reset(token)
                self.runtime.release(lease)

    def stream_outcome(self, error, target, model, trace, mark_unavailable, allow_switch):
        failure = Failure.build(200,error)
        rule = self.match(target['provider'],failure)
        if failure.status == 429 and confirmed_kind(target['provider'], failure) is None:
            self.runtime.note_limit(self.runtime.key(self.root,self.document['revision'],target,model))
        if rule is None:
            return None
        delay = max(10,failure.delay_hint() or 0)
        if rule['kind'] in ('quota','quota_window','auth'):
            from codebuddy_proxy.model_failover import cooldown_seconds
            delay = cooldown_seconds(failure.response(),failure.error(),'auth' if rule['kind']=='auth' else 'quota')
        self.runtime.block(self.runtime.key(self.root,self.document['revision'],target,model),failure,delay,rule,exhausted=True)
        trace.emit('provider_policy_finished',rule_id=rule['id'],policy_revision=self.document['revision'],
                   business_kind=rule['kind'],action='stream_error_no_replay',retries=0,cooldown_seconds=delay)
        if rule['on_exhausted']=='switch' and allow_switch:
            mark_unavailable(rule['kind'] if rule['kind'] in ('quota','quota_window','auth') else 'temporary',delay)
        return 'policy_handled'

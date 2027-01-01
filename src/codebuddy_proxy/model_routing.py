"""Persistent model-to-provider/account routing for the host proxy."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json, _root_lock


class RoutingError(ValueError):
    pass


def validate_switch_order(model, order):
    if (not isinstance(model, str) or not model.strip() or len(model) > 256
            or not isinstance(order, list) or len(order) > 100):
        raise RoutingError('模型切换顺序无效')
    seen = set()
    for target in order:
        if (not isinstance(target, dict) or set(target) != {'provider', 'account_id'}
                or target.get('provider') not in ('workbuddy', 'trae', 'loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts')
                or not isinstance(target.get('account_id'), str)
                or not 0 < len(target['account_id']) <= 256):
            raise RoutingError('模型切换顺序无效')
        pair = (target['provider'], target['account_id'])
        if pair in seen:
            raise RoutingError('模型切换顺序包含重复账号')
        seen.add(pair)


def default_candidates(options, initial=None):
    pair = (initial.get('provider'), initial.get('account_id')) if initial else None
    return sorted(options, key=lambda item: (item['provider'], item['account_id']) != pair)


class ModelRouting:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / 'model-routing.json'
        self.lock = _root_lock(self.root)

    def read(self):
        with self.lock:
            if not self.path.exists():
                return {}
            try:
                value = json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(value, dict) or value.get('version') != 1 or not isinstance(value.get('routes'), dict):
                    raise ValueError()
                routes = value['routes']
                for model, target in routes.items():
                    if (not isinstance(model, str) or not model.strip() or not isinstance(target, dict)
                            or target.get('provider') not in ('workbuddy', 'trae', 'loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts')
                            or not isinstance(target.get('account_id'), str) or not target['account_id']):
                        raise ValueError()
                return routes
            except (OSError, ValueError, TypeError):
                raise RoutingError('模型路由配置损坏') from None

    def set(self, model, target):
        if not isinstance(model, str) or not model.strip() or len(model) > 256:
            raise RoutingError('模型名称无效')
        with self.lock:
            routes = self.read()
            if target is None:
                routes.pop(model, None)
            else:
                routes[model] = {'provider': target['provider'], 'account_id': target['account_id']}
            _atomic_json(self.path, {'version': 1, 'routes': routes, 'auto_switch': self.read_auto_switch(), 'auto_assign': self.read_auto_assign(), 'switch_order': self.read_switch_order()})
        return routes

    def read_auto_switch(self):
        with self.lock:
            self.read()
            if not self.path.exists():
                return {}
            try:
                value = json.loads(self.path.read_text(encoding='utf-8')).get('auto_switch', {})
                if not isinstance(value, dict) or any(not isinstance(k, str) or not k.strip() or type(v) is not bool for k, v in value.items()):
                    raise ValueError()
                return value
            except (OSError, ValueError, TypeError):
                raise RoutingError('模型路由配置损坏') from None

    def set_auto_switch(self, model, enabled):
        if not isinstance(model, str) or not model.strip() or len(model) > 256 or type(enabled) is not bool:
            raise RoutingError('模型自动切换配置无效')
        with self.lock:
            routes, flags = self.read(), self.read_auto_switch()
            if enabled:
                flags[model] = True
            else:
                flags.pop(model, None)
            _atomic_json(self.path, {'version': 1, 'routes': routes, 'auto_switch': flags, 'auto_assign': self.read_auto_assign(), 'switch_order': self.read_switch_order()})
            return flags

    def read_auto_assign(self):
        with self.lock:
            self.read()
            if not self.path.exists():
                return {}
            try:
                value = json.loads(self.path.read_text(encoding='utf-8')).get('auto_assign', {})
                if not isinstance(value, dict) or any(not isinstance(k, str) or not k.strip() or type(v) is not bool for k, v in value.items()):
                    raise ValueError()
                return value
            except (OSError, ValueError, TypeError):
                raise RoutingError('模型路由配置损坏') from None

    def set_auto_assign(self, model, enabled):
        if not isinstance(model, str) or not model.strip() or len(model) > 256 or type(enabled) is not bool:
            raise RoutingError('模型自动分配配置无效')
        with self.lock:
            routes, flags = self.read(), self.read_auto_assign()
            if enabled:
                flags[model] = True
            else:
                flags.pop(model, None)
            _atomic_json(self.path, {'version': 1, 'routes': routes, 'auto_switch': self.read_auto_switch(), 'auto_assign': flags, 'switch_order': self.read_switch_order()})
            return flags

    def read_switch_order(self):
        with self.lock:
            self.read()
            if not self.path.exists():
                return {}
            try:
                orders = json.loads(self.path.read_text(encoding='utf-8')).get('switch_order', {})
                if not isinstance(orders, dict):
                    raise ValueError()
                for model, order in orders.items():
                    validate_switch_order(model, order)
                return orders
            except (OSError, ValueError, TypeError):
                raise RoutingError('模型切换顺序配置损坏') from None

    def set_switch_order(self, model, order):
        validate_switch_order(model, order)
        with self.lock:
            orders = self.read_switch_order()
            if order:
                orders[model] = order
            else:
                orders.pop(model, None)
            _atomic_json(self.path, {'version': 1, 'routes': self.read(), 'auto_switch': self.read_auto_switch(),
                                    'auto_assign': self.read_auto_assign(), 'switch_order': orders})
            return orders

    def order_candidates(self, model, options, initial=None):
        order = self.read_switch_order().get(model, [])
        ranks = {(item['provider'], item['account_id']): i for i, item in enumerate(order)}
        return sorted(default_candidates(options, initial),
                      key=lambda item: ranks.get((item['provider'], item['account_id']), len(ranks)))


class FailoverState:
    """Process-local model selection and consecutive upstream failures."""
    def __init__(self):
        self.lock = threading.RLock()
        self.models = {}

    @staticmethod
    def pair(target):
        return target['provider'], target['account_id']

    def choose(self, root, model, initial, options):
        key, initial_pair = (str(root), model), self.pair(initial)
        eligible = {self.pair(option) for option in options}
        with self.lock:
            state = self.models.get(key)
            if state is None or state['initial'] != initial_pair:
                state = {'initial': initial_pair, 'current': initial_pair, 'failed': {}, 'counts': {}, 'reasons':{}, 'error_window_start': {}}
                self.models[key] = state
            now = time.time()
            for pair, until in state['failed'].items():
                if until <= now:
                    state['counts'].pop(pair, None)
                    state.get('reasons',{}).pop(pair,None)
            state['failed'] = {pair: until for pair, until in state['failed'].items() if until > now}
            if state['current'] not in eligible:
                state['current'] = initial_pair if initial_pair in eligible else next(
                    (self.pair(o) for o in options if self.pair(o) not in state['failed']), state['current'])
            if state['current'] in state['failed']:
                state['current'] = next((self.pair(o) for o in options if self.pair(o) not in state['failed']), state['current'])
            provider, account_id = state['current']
            return {'provider': provider, 'account_id': account_id}

    def record(self, root, model, initial, target, options, outcome, cooldown=None):
        key, pair = (str(root), model), self.pair(target)
        with self.lock:
            state = self.models.get(key)
            if not state or state['initial'] != self.pair(initial) or state['current'] != pair:
                return {'state_update_applied': False, 'state_update_reason': 'selection_changed'}
            if outcome == 'reasoning_loop':
                # Prefer a different eligible target without blocking the only one.
                other = next((self.pair(o) for o in options if self.pair(o) != pair
                              and self.pair(o) not in state['failed']), pair)
                state['current'] = other
                return {'state_update_applied': True, 'selection_changed': other != pair,
                        'next_provider': other[0], 'next_account_id': other[1]}
            if outcome == 'success':
                state['counts'][pair] = 0
                state.setdefault('error_window_start', {}).pop(pair, None)
                return {'state_update_applied': True, 'failures': 0}
            if outcome not in ('quota', 'quota_window', 'auth', 'restricted', 'access_rejected', 'error', 'temporary'):
                return {'state_update_applied': False, 'state_update_reason': 'unhandled_outcome'}
            if outcome == 'error':
                from codebuddy_proxy.routing_limits import ERROR_WINDOW_SECONDS
                window = state.setdefault('error_window_start', {})
                now = time.time()
                if pair not in window or now - window[pair] > ERROR_WINDOW_SECONDS:
                    state['counts'][pair] = 0
                    window[pair] = now
            state['counts'][pair] = state['counts'].get(pair, 0) + 1
            state.setdefault('reasons',{})[pair] = 'errors' if outcome=='error' else outcome
            from codebuddy_proxy.routing_limits import ERROR_THRESHOLD
            if outcome == 'error' and state['counts'][pair] < ERROR_THRESHOLD:
                return {'state_update_applied': True, 'failures': state['counts'][pair], 'blocked_until': None}
            if outcome == 'access_rejected' and cooldown is None:
                from codebuddy_proxy.routing_limits import TRAE_ACCESS_COOLDOWN
                cooldown = TRAE_ACCESS_COOLDOWN
            delay = cooldown if cooldown is not None else 3600 if outcome in ('quota', 'quota_window') else 86400 if outcome == 'restricted' else 300 if outcome == 'auth' else 10 if outcome == 'temporary' else 60
            state['failed'][pair] = time.time() + delay
            for option in options:
                candidate = self.pair(option)
                if candidate not in state['failed']:
                    state['current'] = candidate
                    break
            return {'state_update_applied': True, 'failures': state['counts'][pair],
                    'blocked_until': state['failed'][pair],
                    'effective_cooldown_seconds': delay,
                    'next_provider': state['current'][0], 'next_account_id': state['current'][1],
                    'selection_changed': state['current'] != pair}

    def describe(self, root, model):
        with self.lock:
            state = self.models.get((str(root), model))
            if state is None:
                return {}
            return {'cooldowns': [{'provider': p, 'account_id': a, 'blocked_until': until,
                                   'failures': state['counts'].get((p, a), 0)}
                                  for (p, a), until in sorted(state['failed'].items())[:20]],
                    'cooldown_count': len(state['failed']), 'cooldowns_truncated': len(state['failed']) > 20,
                    'failback_policy': 'retain_current'}

    def clear(self, root, model):
        with self.lock:
            self.models.pop((str(root), model), None)

    def model_status(self, root, model):
        with self.lock:
            state = self.models.get((str(root),model))
            if state is None:
                return []
            return [{'provider':p,'account_id':a,'blocked_until':state['failed'].get((p,a),0),
                     'failures':state['counts'].get((p,a),0),'reason':state.get('reasons',{}).get((p,a))}
                    for p,a in state['failed'].keys() | state['counts'].keys()]

    def clear_quota(self, root, model, provider, account):
        pair = (provider, account)
        with self.lock:
            state = self.models.get((str(root), model))
            if not state or state.get('reasons', {}).get(pair) != 'quota':
                return False
            state['failed'].pop(pair, None)
            state['counts'].pop(pair, None)
            state['reasons'].pop(pair, None)
            state.get('error_window_start', {}).pop(pair, None)
            return True

    def invalidate_accounts(self, root, models, pairs):
        with self.lock:
            for model in models:
                state = self.models.get((str(root), model))
                if not state:
                    continue
                for pair in pairs:
                    state['failed'].pop(pair, None)
                    state['counts'].pop(pair, None)
                    state.setdefault('error_window_start', {}).pop(pair, None)
                    state.get('reasons',{}).pop(pair,None)

    def clear_auth(self, root, provider, account):
        pair = (provider, account)
        with self.lock:
            for (state_root, _), state in self.models.items():
                if state_root == str(root) and state.get('reasons', {}).get(pair) == 'auth':
                    state['failed'].pop(pair, None)
                    state['counts'].pop(pair, None)
                    state['reasons'].pop(pair, None)

    def available(self, root, model, initial, options, attempted=()):
        self.choose(root, model, initial, options)
        with self.lock:
            state = self.models[(str(root), model)]
            return [option for option in options
                    if self.pair(option) not in state['failed'] and self.pair(option) not in attempted]


failover_state = FailoverState()


def get_loomy_accounts(manager, create=False):
    loomy = getattr(manager, 'loomy_accounts', None)
    if loomy is None and (create or (Path(manager.store.root) / 'loomy' / 'accounts.json').is_file()):
        from codebuddy_proxy.loomy_accounts import LoomyAccounts
        with manager._lock:
            loomy = getattr(manager, 'loomy_accounts', None)
            if loomy is None:
                loomy = LoomyAccounts(manager.store.root)
                manager.loomy_accounts = loomy
    return loomy


def get_dumate_accounts(manager, create=False):
    accounts = getattr(manager, 'dumate_accounts', None)
    if accounts is None and (create or (Path(manager.store.root) / 'dumate' / 'accounts.json').exists()):
        from codebuddy_proxy.dumate_accounts import DumateAccounts
        from contextlib import nullcontext
        with getattr(manager, '_lock', nullcontext()):
            accounts = getattr(manager, 'dumate_accounts', None)
            if accounts is None:
                accounts = DumateAccounts(manager.store.root)
                manager.dumate_accounts = accounts
    return accounts


def get_codearts_accounts(manager, create=False):
    accounts = getattr(manager, 'codearts_accounts', None)
    if accounts is None and (create or (Path(manager.store.root) / 'codearts' / 'accounts.json').exists()):
        from codebuddy_proxy.codearts_accounts import CodeArtsAccounts
        from contextlib import nullcontext
        with getattr(manager, '_lock', nullcontext()):
            accounts = getattr(manager, 'codearts_accounts', None)
            if accounts is None:
                accounts = CodeArtsAccounts(manager.store.root)
                manager.codearts_accounts = accounts
    return accounts


async def add_loomy_default(manager, defaults):
    loomy = get_loomy_accounts(manager)
    accounts = (await loomy.snapshot())['accounts'] if loomy is not None else []
    if len(accounts) == 1:
        defaults['loomy'] = accounts[0]['id']
    dumate = get_dumate_accounts(manager)
    if dumate is not None:
        snapshot = await dumate.snapshot()
        records = snapshot['accounts']
        active = snapshot.get('active_account_id')
        if active and any(record['id'] == active for record in records):
            defaults['dumate'] = active
        elif len(records) == 1:
            defaults['dumate'] = records[0]['id']
    codearts = get_codearts_accounts(manager)
    if codearts is not None:
        snapshot = await codearts.snapshot()
        records = snapshot['accounts']
        active = snapshot.get('active_account_id')
        if active and any(record['id'] == active for record in records):
            defaults['codearts'] = active
        elif len(records) == 1:
            defaults['codearts'] = records[0]['id']
    for region in ('cn', 'global'):
        qoder = get_qoder_accounts(manager, region, create=False)
        if qoder is not None:
            snapshot = await qoder.snapshot()
            records = snapshot['accounts']
            if records:
                defaults['qoder-' + region] = snapshot.get('active_account_id') or records[0]['id']
    return defaults


def get_qoder_accounts(manager, region, create=True):
    attr = 'qoder_accounts' if region == 'cn' else 'qoder_global_accounts'
    accounts = getattr(manager, attr, None)
    if accounts is None and (create or (Path(manager.store.root) / ('qoder-' + region) / 'accounts.json').exists()):
        from codebuddy_proxy.qoder_accounts import QoderAccounts
        from contextlib import nullcontext
        with getattr(manager, '_lock', nullcontext()):
            accounts = getattr(manager, attr, None)
            if accounts is None:
                accounts = QoderAccounts(manager.store.root, region)
                setattr(manager, attr, accounts)
    return accounts


def provider_defaults(manager, pinned_client=None):
    """Capture each provider's default account without changing either store."""
    if pinned_client is not None and hasattr(manager, 'account_id_for_client'):
        work_id = manager.account_id_for_client(pinned_client)
    else:
        work_id = getattr(manager.store, 'active_account_id', None)
    trae = getattr(manager, 'trae_accounts', None)
    trae_id = None
    if trae is not None:
        with trae.lock:
            trae_id = trae._active_id_locked()
    return {'workbuddy': work_id, 'trae': trae_id}


async def list_candidates(app, manager, refresh=False, defaults=None, include_metadata=False, mappings=None,
                          *, failed_accounts=None, workbuddy_only=False):
    """List non-static catalogs, optionally collecting (provider, account_id) failures."""
    from codebuddy_proxy.trae_models import models_for_account
    from codebuddy_proxy.model_mappings import ModelMappings, MappingError, provider_scope
    if mappings is None:
        mappings = ModelMappings(manager.store.root).read()
    work = manager.store.list_accounts()
    if work:
        from codebuddy_proxy.session_routing import SessionRouting
        relogin = await asyncio.to_thread(SessionRouting(manager.store.root).login_required)
        work = [record for record in work if record['id'] not in relogin]
    # 1. A WorkBuddy-only retry must not read or refresh unrelated providers.
    trae_records, loomy_records, dumate_records, codearts_records = [], [], [], []
    if not workbuddy_only:
        trae = getattr(manager, 'trae_accounts', None)
        trae_records = trae.snapshot()['accounts'] if trae is not None else []
        loomy = get_loomy_accounts(manager)
        loomy_records = (await loomy.snapshot())['accounts'] if loomy is not None else []
        dumate = get_dumate_accounts(manager)
        dumate_records = (await dumate.snapshot())['accounts'] if dumate is not None else []
        codearts = get_codearts_accounts(manager)
        codearts_records = (await codearts.snapshot())['accounts'] if codearts is not None else []
    if defaults is not None:
        work = [record for record in work if record['id'] == defaults.get('workbuddy')]
        trae_records = [record for record in trae_records if record['id'] == defaults.get('trae')]
        loomy_records = [record for record in loomy_records if record['id'] == defaults.get('loomy')]
        dumate_records = [record for record in dumate_records if record['id'] == defaults.get('dumate')]
        codearts_records = [record for record in codearts_records if record['id'] == defaults.get('codearts')]
    async def wb(record):
        client = manager.store.get_client(record['id'])
        result = await app.state.admin_workbuddy_models(client, refresh)
        if result.get('catalog', {}).get('source') == 'builtin':
            return None
        return result.get('models'), result.get('catalog', {}).get('source')
    async def tr(record):
        result = await models_for_account(app, trae, record['id'], refresh)
        if result.get('source') == 'static_fallback':
            return None
        return result.get('data'), result.get('source')
    async def lm(record):
        from codebuddy_proxy.loomy_gateway import routing_models_for_account
        result = await routing_models_for_account(loomy, record['id'], refresh)
        return result.get('data'), 'live'
    async def dm(record):
        from codebuddy_proxy.dumate_gateway import models_for_account
        result = await models_for_account(dumate, record['id'], refresh)
        return result.get('data'), 'live'
    async def ca(record):
        from codebuddy_proxy.codearts_gateway import models_for_account
        result = await models_for_account(codearts, record['id'], refresh)
        return result.get('data'), 'live'
    # 2. Keep each account paired with its fetcher even when the request raises.
    sources = [(provider, record, fetch) for provider, records, fetch in (
        ('workbuddy', work, wb), ('trae', trae_records, tr), ('loomy', loomy_records, lm),
        ('dumate', dumate_records, dm), ('codearts', codearts_records, ca),
    ) for record in records]
    for region in (() if workbuddy_only else ('cn', 'global')):
        accounts = get_qoder_accounts(manager, region, create=False)
        if accounts is None:
            continue
        records = (await accounts.snapshot())['accounts']
        async def qd(record, accounts=accounts):
            from codebuddy_proxy.qoder_gateway import models_for_account
            result = await models_for_account(accounts, record['id'], refresh)
            return result['data'], 'live'
        provider = 'qoder-' + region
        sources.extend((provider, r, qd) for r in records if defaults is None or r['id'] == defaults.get(provider))
    results = await asyncio.gather(*(fetch(record) for _, record, fetch in sources), return_exceptions=True)
    models, failed = {}, 0
    for (provider, record, _), result in zip(sources, results, strict=True):
        if isinstance(result, BaseException) or result is None or not isinstance(result[0], list):
            failed += 1
            if failed_accounts is not None:
                failed_accounts.add((provider, record['id']))
            continue
        entries, source = result
        for entry in entries:
            upstream = entry.get('id') if isinstance(entry, dict) else None
            if not isinstance(upstream, str) or not upstream.strip():
                continue
            scope = provider_scope(provider, record.get('backend'))
            model = mappings.get(scope, {}).get(upstream, upstream)
            options = models.setdefault(model, [])
            target = {'provider': provider, 'account_id': record['id'],
                      'label': record.get('nickname') or record.get('uid') or provider,
                      'backend': record.get('backend') if provider == 'workbuddy' else 'trae-cn' if provider == 'trae' else provider,
                      'source': source}
            if model != upstream:
                target['upstream_model'] = upstream
            if include_metadata:
                target['metadata'] = entry
            existing = next((o for o in options if o['provider'] == provider and o['account_id'] == record['id']), None)
            if existing is not None and existing.get('upstream_model', model) != upstream:
                raise MappingError('同一账号的多个模型映射到同一名称，请调整映射')
            if existing is None: options.append(target)
    return models, failed


def automatic_target(model, candidates):
    """Prefer WorkBuddy only when its default account actually offers the model."""
    options = candidates.get(model, [])
    for provider in ('workbuddy', 'trae', 'loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts'):
        option = next((item for item in options if item['provider'] == provider), None)
        if option is not None:
            return {'provider': provider, 'account_id': option['account_id']}
    return None

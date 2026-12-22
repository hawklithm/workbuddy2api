"""Local-only view of the same account/model states used by routing."""
import asyncio
import math
import time

from codebuddy_proxy.model_routing import ModelRouting, failover_state, get_loomy_accounts
from codebuddy_proxy.provider_policies import ProviderPolicies, runtime
from codebuddy_proxy.routing_diagnostics import safe_text
from codebuddy_proxy.session_routing import SessionRouting
from codebuddy_proxy.provider_health import provider_health
from codebuddy_proxy.balance_cache import balance_cache, confirmed_empty
from codebuddy_proxy.model_mappings import ZeroBalanceModels, provider_scope


async def model_cooldowns(manager, model, catalog):
    root = manager.store.root
    config = ModelRouting(root)
    auto_assign = config.read_auto_assign().get(model,False)
    auto_switch = config.read_auto_switch().get(model,False)
    selected = config.read().get(model)
    options = catalog.get('models',{}).get(model,[]) if catalog.get('root')==str(root) else []
    candidates = {(o['provider'],o['account_id']):o for o in options}
    records = {}
    def add(provider, rows):
        for row in rows:
            records[(provider,row['id'])] = {'label':safe_text(row.get('nickname') or row.get('uid') or row.get('phone') or row['id'],200),
                                           'backend':row.get('backend')}
    add('workbuddy',await asyncio.to_thread(manager.store.list_accounts))
    trae = getattr(manager,'trae_accounts',None)
    if trae is not None:
        add('trae',(await asyncio.to_thread(trae.snapshot))['accounts'])
    loomy = get_loomy_accounts(manager)
    if loomy is not None:
        add('loomy',(await loomy.snapshot())['accounts'])
    from codebuddy_proxy.model_routing import get_dumate_accounts
    dumate = get_dumate_accounts(manager)
    if dumate is not None:
        add('dumate', (await dumate.snapshot())['accounts'])
    from codebuddy_proxy.model_routing import get_codearts_accounts
    codearts = get_codearts_accounts(manager)
    if codearts is not None:
        add('codearts', (await codearts.snapshot())['accounts'])
    from codebuddy_proxy.model_routing import get_qoder_accounts
    for region in ('cn', 'global'):
        accounts = get_qoder_accounts(manager, region, create=False)
        if accounts is not None:
            add('qoder-' + region, (await accounts.snapshot())['accounts'])
    relogin = await asyncio.to_thread(SessionRouting(root).login_required)
    session_rows, excluded = await asyncio.to_thread(SessionRouting(root).model_status,model)
    excluded = set(excluded)
    model_rows = failover_state.model_status(root,model)
    policy_rows = runtime.model_status(root,ProviderPolicies(root).read()['revision'])
    sources = {}
    for source,enabled,rows in [('session',auto_assign,session_rows),('model',not auto_assign and auto_switch,model_rows),('policy',True,policy_rows)]:
        for row in rows:
            pair = (row['provider'],row['account_id'])
            if source=='policy' and row['upstream_model']!=candidates.get(pair,{}).get('upstream_model',model):
                continue
            sources.setdefault(pair,[]).append({**{k:row.get(k) for k in ('blocked_until','failures','reason','rule_id','probing')},
                                               'source':source,'enabled':bool(enabled)})
    pairs = records.keys() | candidates.keys() | sources.keys() | excluded
    if selected:
        pairs.add((selected['provider'],selected['account_id']))
    order = config.read_switch_order().get(model,[])
    zero_balance_models = ZeroBalanceModels(root).read()
    ranks = {(o['provider'],o['account_id']):i for i,o in enumerate(order)}
    now = time.time()
    accounts = []
    for pair in sorted(pairs,key=lambda p:(ranks.get(p,len(ranks)),p)):
        rows = list(sources.get(pair,[]))
        provider_delay = provider_health.remaining(root, model, pair[0]) if auto_switch else 0
        if provider_delay:
            rows.append({'blocked_until':now + provider_delay, 'failures':0, 'reason':'errors',
                         'rule_id':None, 'probing':False, 'source':'provider', 'enabled':True})
        for row in rows:
            row['remaining_seconds'] = max(0,math.ceil((row['blocked_until'] or 0)-now))
            row['active'] = row['enabled'] and (row['remaining_seconds']>0 or bool(row['probing']))
        active = [r for r in rows if r['active']]
        cooling = any(r['remaining_seconds']>0 for r in active)
        probing = any(r['probing'] for r in active)
        is_excluded = pair in excluded
        registered, confirmed = pair in records, pair in candidates
        option = candidates.get(pair,{})
        upstream_model = option.get('upstream_model', model)
        scope = provider_scope(pair[0], option.get('backend') or records.get(pair,{}).get('backend'))
        zero_allowed = upstream_model in zero_balance_models.get(scope, ())
        balance, balance_freshness = balance_cache.peek(root, *pair)
        empty = not zero_allowed and confirmed_empty(balance)
        quota_cooling = any(r['reason'] == 'quota' for r in active)
        status = ('login_required' if pair[0] == 'workbuddy' and pair[1] in relogin
                  else 'unavailable' if not registered else 'unconfirmed' if not confirmed else 'excluded' if auto_assign and is_excluded
                  else 'quota_exhausted' if quota_cooling or (empty and balance_freshness == 'fresh')
                  else 'retrying' if probing else 'cooling' if cooling
                  else 'balance_stale' if empty and balance_freshness == 'expired' else 'ready')
        accounts.append({'provider':pair[0],'account_id':pair[1],
                         'label':safe_text(option.get('label'),200) or records.get(pair,{}).get('label') or pair[1],
                         'backend':option.get('backend') or records.get(pair,{}).get('backend'),
                         'upstream_model':upstream_model,'catalog_confirmed':confirmed,
                         'registered':registered,'excluded':is_excluded,'exclusion_active':bool(auto_assign and is_excluded),
                         'cooling':cooling,'probing':probing,'status':status,'can_attempt':status=='ready',
                         'blocked_until':max((r['blocked_until'] or 0 for r in active),default=0) or None,
                         'remaining_seconds':max((r['remaining_seconds'] for r in active),default=0),'sources':rows})
    return {'model':model,'server_time':now,'auto_assign':auto_assign,'auto_switch':auto_switch,
            'catalog_at':catalog.get('at') if catalog.get('root')==str(root) else None,
            'catalog_failed':catalog.get('failed') if catalog.get('root')==str(root) else None,
            'accounts':accounts}

"""Process-local activity, upstream usage with local fallback, and decode speed."""
import asyncio
import codecs
import contextvars
import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager

from fastapi.responses import JSONResponse, StreamingResponse
from codebuddy_proxy.local_tokens import count_request, count_text


class TrafficMeter:
    def __init__(self, clock=time.time, window=120, history=None, account_window=300):
        self.clock, self.window = clock, window
        self.started_at = clock()
        self.lock = threading.RLock()
        self.active = {}
        self.waiting = {}
        self.buckets = {}
        self.totals = [0, 0, 0]
        self.completed = self.excluded_nontext_parts = 0
        self.sources = {'upstream': 0, 'estimated': 0, 'mixed': 0}
        self.decode_seconds = self.decode_tokens = 0
        self.history = history
        self.account_window = account_window
        self.recent_accounts = {}
        self.account_order = {}

    def prune_accounts(self, now):
        self.recent_accounts = {key:value for key,value in self.recent_accounts.items()
                                if value['last_token_at'] >= now-self.account_window}
        present = ({key[:2] for key in self.recent_accounts} | {(a.provider,a.account_id) for a in self.active.values()}
                   | {(a['provider'],a['account_id']) for a in self.waiting.values()})
        self.account_order = {key:None for key in self.account_order if key in present}

    def retain_account(self, activity):
        if activity.last_token_at is None or not any(activity.counts):
            return
        key = (activity.provider,activity.account_id,activity.model,activity.source())
        previous = self.recent_accounts.get(key,{})
        self.recent_accounts[key] = {
            'last_token_at':max(previous.get('last_token_at',0),activity.last_token_at),
            'last_output_at':max(previous.get('last_output_at') or 0,activity.last_output_at or 0) or None,
        }

    def add(self, second, direction, count):
        cutoff = int(self.clock()) - self.window
        if second >= cutoff:
            bucket = self.buckets.setdefault(second, [0, 0, 0])
            bucket[direction] += count
            bucket[2] += count
        self.totals[direction] += count
        self.totals[2] += count
        self.buckets = {s: v for s, v in self.buckets.items() if s >= cutoff}

    def start(self, provider, account_id, model):
        activity = Activity(self, provider, account_id, model)
        with self.lock:
            self.prune_accounts(self.clock())
            self.active[activity.id] = activity
            self.account_order.setdefault((activity.provider,activity.account_id),None)
        return activity

    @contextmanager
    def retry_wait(self, provider, account_id, model):
        ident = uuid.uuid4().hex
        with self.lock:
            self.waiting[ident] = {'provider': provider, 'account_id': account_id or 'unmanaged',
                                   'model': str(model or 'auto'), 'started_at': self.clock()}
            self.account_order.setdefault((provider, account_id or 'unmanaged'), None)
        try:
            yield
        finally:
            with self.lock:
                self.waiting.pop(ident, None)
                self.prune_accounts(self.clock())

    def routing_load(self):
        with self.lock:
            loads = {}
            for activity in self.active.values():
                key = (activity.provider, activity.account_id)
                loads[key] = loads.get(key, 0) + 1
            for item in self.waiting.values():
                key = (item['provider'], item['account_id'])
                loads[key] = loads.get(key, 0) + 1
            return loads

    def snapshot(self):
        with self.lock:
            now = self.clock()
            second = int(now)
            self.buckets = {s: v for s, v in self.buckets.items() if s >= second - self.window}
            groups = {}
            def group(provider, account):
                return groups.setdefault((provider,account),{
                    'provider':provider,'account_id':account,'requests':0,'waiting_requests':0,'models':{},'recent_models':set(),
                    'started_at':None,'last_output_at':None,'active_last_output_at':None,'last_token_at':None,'sources':set(),
                })
            def latest(row, field, value):
                if value is not None:
                    row[field] = max(row[field] if row[field] is not None else value,value)
            sources = dict(self.sources)
            for activity in self.active.values():
                activity.flush(before=second)
                activity.prune()
                source = activity.source()
                sources[source] += 1
                row = group(activity.provider,activity.account_id)
                row['requests'] += 1
                row['sources'].add(source)
                row['models'][activity.model] = row['models'].get(activity.model, 0) + 1
                row['recent_models'].add(activity.model)
                row['started_at'] = min(row['started_at'] if row['started_at'] is not None else activity.started_at, activity.started_at)
                for field in ('last_token_at','last_output_at'):
                    latest(row,field,getattr(activity,field))
                latest(row,'active_last_output_at',activity.last_output_at)
            for wait in self.waiting.values():
                row = group(wait['provider'], wait['account_id'])
                row['waiting_requests'] += 1
                row['recent_models'].add(wait['model'])
            self.prune_accounts(now)
            for (provider,account,model,source),recent in self.recent_accounts.items():
                row = group(provider,account)
                row['recent_models'].add(model); row['sources'].add(source)
                for field in ('last_token_at','last_output_at'):
                    latest(row,field,recent[field])
            accounts = []
            for key in self.account_order:
                if key not in groups:
                    continue
                row = groups[key]
                provenance = row.pop('sources')
                row['usage_source'] = next(iter(provenance)) if len(provenance)==1 else 'mixed' if provenance else None
                row['recent_models'] = sorted(row['recent_models'])
                accounts.append(row)
            return {
                'server_time': now, 'started_at': self.started_at, 'pid': os.getpid(),
                'active_requests': len(self.active), 'waiting_requests': len(self.waiting),
                'active_accounts':sum(a['requests']>0 for a in accounts),
                'account_window_seconds':self.account_window,'accounts':accounts,
                'completed_requests': self.completed, 'excluded_nontext_parts': self.excluded_nontext_parts,
                'tokens': dict(zip(('input_tokens', 'output_tokens', 'total_tokens'), self.totals)),
                'usage_sources': sources, 'tokenizer': 'cl100k_base',
                'estimated': bool(sources['estimated'] or sources['mixed']),
                'average_output_tps': self.decode_tokens / self.decode_seconds if self.decode_seconds > 0 else None,
                # Closed seconds only: the current second is still receiving text.
                'series': [dict(timestamp=s, **dict(zip(
                    ('input_tokens', 'output_tokens', 'total_tokens'), self.buckets.get(s, [0, 0, 0]))))
                    for s in range(max(int(self.started_at), second - self.window), second)],
            }


class Activity:
    def __init__(self, meter, provider, account_id, model):
        self.meter = meter
        self.id = uuid.uuid4().hex
        self.provider, self.account_id, self.model = provider, account_id or 'unmanaged', str(model or 'auto')
        self.started_at = meter.clock()
        self.last_output_at = None
        self.last_token_at = None
        self.first_output_at = None
        self.parts = {}
        self.pending_second = None
        self.tool_names = {}
        self.counts = [0, 0]
        self.reported = [None, None]
        self.tail = [0, 0]
        self.ledger = [{}, {}]
        self.expired = [0, 0]

    def source(self):
        fields = ['estimated' if value is None else ('mixed' if self.tail[d] else 'upstream')
                  for d, value in enumerate(self.reported)]
        return fields[0] if fields[0] == fields[1] else 'mixed'

    def prune(self):
        cutoff = int(self.meter.clock()) - self.meter.window
        for d in (0, 1):
            for second in list(self.ledger[d]):
                if second < cutoff:
                    self.expired[d] += self.ledger[d].pop(second)

    def add_local(self, second, direction, count):
        self.prune()
        self.counts[direction] += count
        self.tail[direction] += count
        self.ledger[direction][second] = self.ledger[direction].get(second, 0) + count
        self.meter.add(second, direction, count)

    def usage(self, direction, value):
        """Replace the estimated prefix with cumulative reported usage, never add both."""
        self.prune()
        if value>0 and (self.reported[direction] is None or value>self.reported[direction]):
            self.last_token_at = self.meter.clock()
        previous = self.counts[direction]
        ledger = self.ledger[direction]
        if previous > 0:
            weights = {None: self.expired[direction], **ledger}
            desired = {s: value * count // previous for s, count in weights.items()}
            remainder = value - sum(desired.values())
            # Spread integer rounding across the largest fractional shares.
            order = sorted(weights, key=lambda s: (value * weights[s] % previous, s if s is not None else -1), reverse=True)
            for second in order[:remainder]:
                desired[second] += 1
            expired = desired.pop(None)
            for second, count in ledger.items():
                self.meter.add(second, direction, desired[second] - count)
            self.meter.add(int(self.meter.clock()) - self.meter.window - 1,
                           direction, expired - self.expired[direction])
            self.ledger[direction], self.expired[direction] = desired, expired
        elif value > 0:
            # Without observable text, only the report arrival time is known.
            second = int(self.meter.clock())
            self.ledger[direction] = {second: value}
            self.meter.add(second, direction, value)
        self.counts[direction] = value
        self.reported[direction] = value
        self.tail[direction] = 0

    def request(self, count, excluded):
        with self.meter.lock:
            if self.id in self.meter.active:
                self.add_local(int(self.meter.clock()), 0, count)
                if count>0:
                    self.last_token_at = self.meter.clock()
                self.meter.excluded_nontext_parts += excluded

    def flush(self, before=None):
        if self.pending_second is not None and (before is None or self.pending_second < before):
            count = sum(count_text(''.join(parts)) for parts in self.parts.values())
            self.add_local(self.pending_second, 1, count)
            self.parts.clear()
            self.pending_second = None

    def append(self, key, text, now):
        if isinstance(text, str) and text:
            self.flush(before=int(now))
            self.pending_second = int(now)
            self.parts.setdefault(key, []).append(text)
            self.last_output_at = now
            self.last_token_at = now
            if self.first_output_at is None:
                self.first_output_at = now

    def feed(self, chunk):
        if not isinstance(chunk, dict):
            return
        with self.meter.lock:
            if self.id not in self.meter.active:
                return
            now = self.meter.clock()
            for position, choice in enumerate(chunk.get('choices') or []):
                if not isinstance(choice, dict):
                    continue
                delta = choice.get('delta') or choice.get('message') or {}
                if not isinstance(delta, dict):
                    continue
                index = choice.get('index') if type(choice.get('index')) is int else position
                for kind in ('content', 'reasoning_content'):
                    content = delta.get(kind)
                    if isinstance(content, list):
                        content = ''.join(p.get('text', '') for p in content if isinstance(p, dict) and isinstance(p.get('text'), str))
                    self.append((index, kind), content, now)
                calls = delta.get('tool_calls') or []
                if isinstance(delta.get('function_call'), dict):
                    calls = [{'index':0, 'function':delta['function_call']}]
                for slot, call in enumerate(calls):
                    if not isinstance(call, dict):
                        continue
                    function = call.get('function') or call.get('function_call') or {}
                    if not isinstance(function, dict):
                        continue
                    for field in ('name', 'arguments'):
                        text = function.get(field)
                        if field == 'arguments' and isinstance(text, (dict, list)):
                            text = json.dumps(text, ensure_ascii=False, separators=(',', ':'))
                        tool_index = call.get('index') if type(call.get('index')) is int else slot
                        key = (index, 'tool', tool_index, field)
                        if field == 'name' and isinstance(text, str):
                            sent = self.tool_names.get(key, '')
                            text = text[len(sent):] if text.startswith(sent) else ('' if sent.startswith(text) else text)
                            self.tool_names[key] = sent + text
                        self.append(key, text, now)
            candidates = [chunk['usage']] if isinstance(chunk.get('usage'), dict) else []
            candidates += [choice['usage'] for choice in chunk.get('choices') or []
                           if isinstance(choice, dict) and isinstance(choice.get('usage'), dict)]
            values = [next((usage[key] for usage in candidates for key in aliases
                            if type(usage.get(key)) is int and usage[key] >= 0), None)
                      for aliases in (('prompt_tokens', 'input_tokens'), ('completion_tokens', 'output_tokens'))]
            if any(type(value) is int and value >= 0 for value in values):
                if values[1] is not None:
                    self.flush()
                for direction, value in enumerate(values):
                    if type(value) is int and value >= 0:
                        self.usage(direction, value)

    def finish(self, *, persist=True):
        completed = False
        with self.meter.lock:
            self.flush()
            if self.meter.active.pop(self.id, None) is not None:
                self.meter.retain_account(self)
                self.meter.prune_accounts(self.meter.clock())
                completed = True
                self.tool_names.clear()
                self.meter.completed += 1
                self.meter.sources[self.source()] += 1
                if self.first_output_at is not None:
                    elapsed = self.meter.clock() - self.first_output_at
                    if elapsed > 0:
                        self.meter.decode_seconds += elapsed
                        self.meter.decode_tokens += self.counts[1]
        if completed and persist:
            self.persist()
        return completed

    def persist(self):
        if self.meter.history is not None:
            try:
                self.meter.history(self)
            except Exception:
                logging.getLogger(__name__).exception('Could not persist token history')

    async def finish_async(self):
        if self.finish(persist=False) and self.meter.history is not None:
            # Remove activity synchronously; disk waits must not stall other requests.
            await asyncio.shield(asyncio.to_thread(self.persist))


meter = TrafficMeter()
current_activity = contextvars.ContextVar('traffic_activity', default=None)


def observe_chunk(chunk):
    activity = current_activity.get()
    if activity is not None:
        activity.feed(chunk)


async def observe_request(body):
    activity = current_activity.get()
    if activity is not None:
        count, excluded = await asyncio.to_thread(count_request, body)
        activity.request(count, excluded)


async def track(provider, account_id, model, call):
    """Track one actual account attempt, including its deferred stream lifetime."""
    activity = meter.start(provider, account_id, model)
    token = current_activity.set(activity)
    try:
        response = await call()
    except BaseException:
        await activity.finish_async()
        raise
    finally:
        current_activity.reset(token)
    if not isinstance(response, StreamingResponse):
        # WorkBuddy and Trae are measured before aggregation/protocol conversion.
        if provider in ('loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts') and isinstance(response, JSONResponse):
            try:
                activity.feed(json.loads(response.body))
            except ValueError:
                pass
        await activity.finish_async()
        return response

    original = response.body_iterator
    async def stream():
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        pending = ''
        try:
            while True:
                token = current_activity.set(activity)
                try:
                    raw = await anext(original)
                except StopAsyncIteration:
                    break
                finally:
                    current_activity.reset(token)
                if provider in ('loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts'):
                    pending += decoder.decode(raw) if isinstance(raw, bytes) else raw
                    lines = pending.split('\n')
                    pending = lines.pop()
                    for line in lines:
                        if line.startswith('data:'):
                            try:
                                activity.feed(json.loads(line[5:]))
                            except ValueError:
                                pass
                    # Do not retain arbitrarily large/malformed provider events.
                    if len(pending) > 1024 * 1024:
                        pending = ''
                yield raw
            if provider in ('loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts') and pending.startswith('data:'):
                try:
                    activity.feed(json.loads(pending[5:] + decoder.decode(b'', final=True)))
                except ValueError:
                    pass
        finally:
            try:
                await original.aclose()
            finally:
                await activity.finish_async()
    response.body_iterator = stream()
    return response

"""Observe routed responses without replaying an in-flight request."""
import json
import codecs
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from fastapi.responses import JSONResponse, StreamingResponse

from codebuddy_proxy.model_routing import failover_state
from codebuddy_proxy.reasoning import ReasoningLoopGuard
from codebuddy_proxy.routing_diagnostics import error_fields, safe_text


def error_outcome(error, provider=None):
    if not isinstance(error, dict):
        return 'error'
    fields = error_fields(error)
    code = fields.get('upstream_code')
    text = ' '.join(fields.get(key,'') for key in ('upstream_error_type','upstream_reason')).lower()
    if provider in ('trae', 'trae-global'):
        from codebuddy_proxy.trae_errors import terminal_kind
        terminal = terminal_kind(code, text)
        if terminal:
            return terminal
    if (provider == 'workbuddy' and str(code) == '6004') or '超出频率限制' in text:
        return 'quota_window'
    if provider == 'workbuddy' and str(code) == '11140':
        return 'restricted'
    if provider in ('trae', 'trae-global') and code in ('1001', '20101', '12153'):
        return 'auth'
    if provider == 'trae' and code == '4011':
        return 'temporary'
    if provider == 'dumate' and str(code) == 'user_rate_limit_exceeded':
        return 'temporary'
    if provider == 'codearts':
        if str(code) == 'TM.00001041':
            return 'temporary'
        if str(code).startswith(('APIG.0301', 'APIG.0303', 'STS5.')) or str(code) == 'invalid_grant':
            return 'auth'
    if provider in ('qoder-cn', 'qoder-global'):
        if str(code) == '10605' or 'rate_limit_error' in text:
            return 'temporary'
        if 'authentication_error' in text:
            return 'auth'
    if provider == 'trae' and code == '4008':
        # The gateway synthesizes rate_limit_error even for a bare 4008.
        # Only an explicit burst-limit message justifies a short cooldown.
        reason = fields.get('upstream_reason', '').lower()
        burst = ('rate limit', 'too many requests', '请求过于频繁', '请求频率过高')
        quota = ('quota', '额度', '余额不足', 'credits exhausted', 'premium usage limit')
        if any(word in reason for word in burst) and not any(word in reason for word in quota):
            return 'temporary'
        return 'quota'
    if ((provider == 'trae' and str(code) == '1005')
            or (provider == 'workbuddy' and str(code) == '14018')
            or any(word in text for word in ('insufficient_quota', 'quota exceeded', 'credits exhausted', '余额不足', '额度耗尽', '额度已用尽', '额度已用完', '积分不足'))):
        return 'quota'
    return 'error'


def no_candidate_response(response, attempted_count, candidate_count, reason, reason_code='no_remaining_candidate', *, retry_headers=None):
    from codebuddy_proxy.provider_policies import Failure
    failure = Failure.from_response(response)
    if failure is None:
        return response
    upstream = failure.error()
    error = {**upstream,'message':f'自动切换已尝试 {attempted_count} 个账号。{reason}。最后上游错误：{failure.message}'}
    headers = {key:value for key,value in response.headers.items() if key!='content-length'}
    if retry_headers:
        headers.update({key.lower(): value for key, value in retry_headers.items()})
    payload = {'error':error,'routing':{'reason':reason_code,'attempted_count':attempted_count,
               'candidate_count':candidate_count,'detail':reason,'upstream_error':upstream}}
    original = json.loads(response.body)
    if isinstance(original,dict) and original.get('type') == 'error':
        payload['type'] = 'error'
    return JSONResponse(payload,
                        status_code=response.status_code,headers=headers,background=response.background)


def cooldown_seconds(response, error, outcome):
    return cooldown_details(response, error, outcome)['cooldown_seconds']


def cooldown_details(response, error, outcome):
    if outcome == 'temporary':
        from codebuddy_proxy.provider_policies import Failure
        delay = Failure(429, 429, retry_after=response.headers.get('retry-after')).delay_hint()
        return {'cooldown_seconds': max(10, min(delay if delay is not None else 10, 86400)),
                'cooldown_source': 'temporary_retry_after' if delay is not None else 'temporary_default'}
    if outcome == 'restricted':
        return {'cooldown_seconds': 86400, 'cooldown_source': 'account_restricted'}
    if outcome not in ('quota', 'quota_window'):
        return {'cooldown_seconds': 300 if outcome == 'auth' else 60, 'cooldown_source': 'default_' + outcome}
    retry_after = response.headers.get('retry-after', '')
    delay = None
    source = 'retry_after'
    if retry_after:
        try:
            delay = float(retry_after)
        except ValueError:
            try:
                delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                pass
    if delay is None and isinstance(error, dict):
        message = str(error.get('message', ''))
        match = re.search(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*UTC([+-]\d{1,2})', message)
        if match:
            try:
                zone = timezone(timedelta(hours=int(match.group(2))))
                delay = datetime.strptime(match.group(1), '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone).timestamp() - time.time()
                source = 'reset_time'
            except ValueError:
                pass
    if delay is None or not 0 < delay <= 7 * 86400:
        return {'cooldown_seconds': 3600, 'cooldown_source': 'default_quota',
                'retry_after': safe_text(retry_after, 128)}
    return {'cooldown_seconds': max(1, int(delay)), 'cooldown_source': source,
            'retry_after': safe_text(retry_after, 128)}


def expose_model(response, upstream, public):
    if upstream == public:
        return response
    def project(data):
        if not isinstance(data, dict): return data
        for obj in (data, data.get('response'), data.get('message')):
            if isinstance(obj, dict) and obj.get('model') == upstream:
                obj['model'] = public
        return data
    if isinstance(response, JSONResponse):
        try:
            data = project(json.loads(response.body))
            headers = {k: v for k, v in response.headers.items() if k.lower() != 'content-length'}
            return JSONResponse(data, status_code=response.status_code, headers=headers, background=response.background)
        except (ValueError, TypeError):
            return response
    if not isinstance(response, StreamingResponse): return response
    original = response.body_iterator
    async def rewrite():
        pending = ''
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        try:
            async for raw in original:
                pending += decoder.decode(raw) if isinstance(raw, bytes) else raw
                lines = pending.split('\n'); pending = lines.pop()
                for line in lines:
                    if line.startswith('data:') and line[5:].strip() != '[DONE]':
                        try: line = 'data: ' + json.dumps(project(json.loads(line[5:].strip())), ensure_ascii=False)
                        except (ValueError, TypeError): pass
                    yield line + '\n'
                if len(pending) > 1024 * 1024:
                    yield pending; pending = ''
            pending += decoder.decode(b'', final=True)
            if pending: yield pending
        finally:
            await original.aclose()
    response.body_iterator = rewrite()
    return response


async def preflight_stream(response, provider, policy_matcher=None, only_policy=False):
    """Hold only pre-content SSE; explicit quota/auth rejection is safe to retry."""
    if not isinstance(response, StreamingResponse):
        return response
    iterator = response.body_iterator
    buffered, pending = [], ''
    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    size = 0
    try:
        async for raw in iterator:
            buffered.append(raw)
            text = decoder.decode(raw) if isinstance(raw, bytes) else raw
            size += len(text)
            pending += text
            lines = pending.split('\n')
            pending = lines.pop()
            commit = size > 65536
            for line in lines:
                if commit:
                    break
                if not line.startswith('data:'):
                    continue
                value = line[5:].strip()
                if not value:
                    continue
                if value == '[DONE]':
                    commit = True
                    break
                try:
                    data = json.loads(value)
                except ValueError:
                    commit = True
                    break
                error = data.get('error') if isinstance(data, dict) else None
                if not error and isinstance(data, dict) and data.get('type') == 'response.failed':
                    error = (data.get('response') or {}).get('error')
                outcome = error_outcome(error, provider) if error else None
                if outcome in ('access_rejected', 'bad_request'):
                    await iterator.aclose()
                    from codebuddy_proxy.provider_policies import Failure
                    status = 403 if outcome == 'access_rejected' else 400
                    result = JSONResponse({'error': error}, status_code=status)
                    result.provider_failure = Failure.build(status, error, transport_status=response.status_code)
                    return result
                policy_failure, rule = None, None
                if error and policy_matcher is not None:
                    from codebuddy_proxy.provider_policies import Failure
                    policy_failure = Failure.build(response.status_code,error,response.headers)
                    rule = policy_matcher(provider,policy_failure)
                if rule is not None or (not only_policy and outcome in ('quota', 'quota_window', 'auth', 'restricted', 'temporary')):
                    await iterator.aclose()
                    if rule is not None:
                        return policy_failure.response()
                    retry_after = response.headers.get('retry-after')
                    headers = {'Retry-After': retry_after} if retry_after else None
                    return JSONResponse({'error': error}, status_code=429 if outcome in ('quota', 'quota_window', 'temporary') else 403, headers=headers)
                if error:
                    commit = True
                    break
                if isinstance(data,dict) and data.get('type') in ('response.created','response.in_progress','message_start'):
                    continue
                choices = data.get('choices') if isinstance(data, dict) else None
                if not isinstance(choices, list) or any(
                    not isinstance(choice, dict)
                    or choice.get('finish_reason') is not None
                    or not isinstance(choice.get('delta'), dict)
                    or any(key != 'role' for key in choice['delta'])
                    for choice in choices
                ):
                    commit = True
                    break
            if commit:
                break
    except BaseException:
        await iterator.aclose()
        raise

    async def replay():
        try:
            for chunk in buffered:
                yield chunk
            async for chunk in iterator:
                yield chunk
        finally:
            await iterator.aclose()
    response.body_iterator = replay()
    return response


def observe_response(response, root, model, initial, target, options, recorder=None, trace=None, classifier=None):
    def record(outcome, error=None, stage='completed', error_type=None, **details):
        if trace is not None:
            failure = getattr(response, 'provider_failure', None)
            if failure:
                details['upstream_status'] = failure.transport_status
            trace.emit('model_route_response', outcome=outcome, stage=stage,
                       http_status=response.status_code, error_type=error_type, **error_fields(error), **details)
        # 1. 只有会话记录器能处理拒绝，禁止进入通用账号轮换。
        if outcome == 'bad_request' or (outcome == 'access_rejected' and recorder is None):
            return
        if recorder is not None:
            recorder(outcome)
        else:
            failover_state.record(root, model, initial, target, options, outcome)

    if not isinstance(response, StreamingResponse):
        status = response.status_code
        if status < 400:
            record('success')
        else:
            error = None
            try:
                data = json.loads(response.body)
                error = data.get('error', data.get('detail', {}))
                if isinstance(error, dict) and isinstance(error.get('error'), dict):
                    error = error['error']
                outcome = error_outcome(error, target['provider'])
            except (ValueError, TypeError, AttributeError):
                outcome = 'error'
            if outcome == 'quota' or status in (401, 403, 429) or status >= 500:
                record(outcome, error=error, stage='http_response')
            elif trace is not None:
                trace.emit('model_route_response', outcome=outcome, stage='http_response',
                           http_status=status, state_update_skipped='non_switchable_status', **error_fields(error))
        return response

    original = response.body_iterator
    async def observed():
        pending = ''
        guard = ReasoningLoopGuard()
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        outcome = 'success'
        completed = False
        recorded = False
        done_seen = finish_seen = False
        chunks_emitted = bytes_emitted = 0
        started = time.monotonic()
        def stream_details():
            return {'stream_done_seen': done_seen, 'stream_finish_seen': finish_seen,
                    'chunks_emitted': chunks_emitted, 'bytes_emitted': bytes_emitted,
                    'elapsed_ms': round((time.monotonic() - started) * 1000)}
        try:
            async for raw in original:
                chunks_emitted += 1
                bytes_emitted += len(raw) if isinstance(raw, bytes) else len(raw.encode('utf-8'))
                text = decoder.decode(raw) if isinstance(raw, bytes) else raw
                pending += text
                lines = pending.split('\n')
                pending = lines.pop()
                if len(pending) > 65536:
                    guard.disabled = True
                    pending = pending[-65536:]
                for line in lines:
                    if not line.startswith('data:'):
                        continue
                    value = line[5:].strip()
                    if value == '[DONE]':
                        done_seen = True
                        continue
                    try:
                        data = json.loads(value)
                    except (ValueError, TypeError):
                        guard.disabled = True
                        continue
                    if not isinstance(data, dict):
                        guard.disabled = True
                        continue
                    guard.feed(data)
                    choices = data.get('choices')
                    if data.get('type') in ('response.completed', 'message_stop') or (isinstance(choices, list) and any(isinstance(c, dict) and c.get('finish_reason') is not None for c in choices)):
                        finish_seen = True
                    error = data.get('error')
                    if not error and data.get('type') == 'response.failed':
                        error = (data.get('response') or {}).get('error') or {}
                    if error is not None:
                        found = (classifier(error) if classifier is not None and not recorded else None) or error_outcome(error, target['provider'])
                        fields = error_fields(error)
                        if found == 'error' and (fields.get('upstream_code') == '408'
                                                or fields.get('upstream_error_type') == 'timeout_error'):
                            found = 'stream_timeout'
                        elif found == 'temporary' and target['provider'] == 'trae' and fields.get('upstream_code') in ('4011', '4008'):
                            found = 'trae_rate_limit'
                        if outcome != 'quota':
                            outcome = found
                        if not recorded:
                            record(outcome, error=error, stage='sse_error', **stream_details())
                            recorded = True
                # Finish the current event, including fragmented UTF-8, before
                # emitting an error. Never retry a stream after forwarding data.
                if (not recorded and not done_seen and not finish_seen
                        and lines and lines[-1] in ('', '\r')):
                    period = guard.period()
                    if period:
                        # The network read can include the start of the next event.
                        # Keep only complete events when terminating this stream.
                        newline = b'\n' if isinstance(raw, bytes) else '\n'
                        raw = raw[:raw.rfind(newline) + 1]
                        bytes_emitted -= len(pending.encode()) + len(decoder.getstate()[0])
                        error = {'code': 'reasoning_loop', 'type': 'server_error',
                                 'message': '[workbuddy2api:reasoning_loop] 检测到持续重复的推理，已停止本次生成。'}
                        record('reasoning_loop', error=error, stage='reasoning_loop',
                               period_chars=period, window_chars=max(guard.WINDOW, period * guard.MIN_CYCLES),
                               **stream_details())
                        recorded = True
                        yield raw
                        failure = 'data: ' + json.dumps({'error': error}, ensure_ascii=False) + '\n\ndata: [DONE]\n\n'
                        yield failure.encode() if isinstance(raw, bytes) else failure
                        return
                yield raw
            completed = True
        except Exception as exc:
            if not recorded:
                record('error', stage='stream_exception', error_type=type(exc).__name__, **stream_details())
            raise
        except BaseException as exc:
            if not recorded and (done_seen or finish_seen):
                record('success', **stream_details())
            elif not recorded and trace is not None:
                trace.emit('model_route_response', outcome='cancelled', stage='stream_cancelled',
                           error_type=type(exc).__name__, cancellation_source='unknown', **stream_details())
            raise
        finally:
            if completed and not recorded:
                record(outcome, **stream_details())
            close = getattr(original, 'aclose', None)
            if close is not None:
                await close()
    response.body_iterator = observed()
    return response

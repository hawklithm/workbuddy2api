/** Cordis host plugin for the local workbuddy2api route. No Harness package imports. */
import { createHash, randomUUID } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'

export const name = 'workbuddy-low-balance'
const loopMarker = '[workbuddy2api:reasoning_loop] '

// Fail closed on visible text, tool calls and unknown stream records. A retry
// starts a fresh model attempt in the same step, never a second tool batch.
function reasoningOnly(stream) {
  if (!Array.isArray(stream)) return false
  return stream.some(part => part.type === 'reasoning-chunks') && stream.every(part => {
    if (part.type === 'reasoning-chunks') return true
    if (part.type !== 'chunk') return false
    const chunk = part.chunk
    return chunk.type === 'usage' || chunk.type === 'finish'
      || (chunk.type === 'block-start' && chunk.blockType === 'reasoning')
      || (chunk.type === 'block-end' && chunk.block?.type === 'reasoning')
  })
}

function local(request) {
  if (request.provider !== 'workbuddy' || !request.sessionId || !request.model) return false
  try {
    const url = new URL(request.baseURL)
    return url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)
      && url.port === '8787' && /^\/v1\/?$/.test(url.pathname)
  } catch { return false }
}

// Retain at least the newest complete unit. The native engine revalidates both
// boundaries and the full surface, and refuses summaries which do not shrink it.
export function compactRange(session) {
  const nodes = session.surface.nodes
  if (nodes.length < 2) return null
  const start = session.eventAt(nodes[0])?.type === 'system/message' ? 1 : 0
  let open = 0
  let end = -1
  for (let i = start; i < nodes.length; i++) {
    const event = session.eventAt(nodes[i])
    if (!event || event.seq !== nodes[i]) return null
    if (event.type === 'assistant/message') {
      open += event.data.message.content.filter(block => block.type === 'tool-call').length
    } else if (event.type === 'tool/result') {
      if (--open < 0) return null
    }
    if (!open && i < nodes.length - 1) end = i
  }
  return open || end < start ? null : [nodes[start], nodes[end]]
}

async function post(action, key, body, signal) {
  const response = await fetch('http://127.0.0.1:8787/admin/api/dsh-compact/' + action, {
    method: 'POST', redirect: 'error', signal: AbortSignal.any([signal, AbortSignal.timeout(3000)]),
    headers: { 'Content-Type': 'application/json', 'X-Account-Manager': '1', 'X-Dsh-Compact-Key': key },
    body: JSON.stringify(body),
  })
  if (!response.ok) throw new Error('control HTTP ' + response.status)
  return response.json()
}

export function apply(ctx) {
  const lifetime = new AbortController()
  const pending = new Map()
  const active = new Map()
  const attempts = new WeakMap()
  const budgets = new WeakMap()
  const retryHeaders = new Map()
  const keyPath = process.env.WORKBUDDY_DSH_KEY_FILE || join(homedir(), '.workbuddy2api', 'accounts', 'dsh-compact.key')
  let warnAfter = 0
  function warn(message) {
    if (Date.now() < warnAfter) return
    warnAfter = Date.now() + 60000
    ctx.logger.warn('workbuddy-low-balance: ' + message)
  }

  ctx.on('llm-pi-ai/request-headers', (request, headers, next) => {
    const result = next()
    const id = String(request.sessionId)
    const retry = retryHeaders.get(id)
    if (!request.purpose) {
      pending.delete(id)
      retryHeaders.delete(id)
    }
    if (!local(request)) return result
    if (request.purpose === 'compaction') {
      if (!result.has('x-deepseek-harness-session-id')) result.set('x-deepseek-harness-session-id', String(request.sessionId))
      result.set('x-deepseek-harness-purpose', 'compaction')
    } else if (!request.purpose) {
      if (result.has('x-deepseek-harness-session-id') && result.get('x-deepseek-harness-session-id') !== id) return result
      result.set('x-deepseek-harness-session-id', id)
      if (retry?.model === request.model) result.set('x-deepseek-harness-loop-retry', String(retry.count))
      pending.set(id, request.model)
      if (pending.size > 4096) pending.delete(pending.keys().next().value)
    }
    return result
  })

  // A native pressure/manual compaction already handled this step.
  ctx.on('session/event', (session, event) => {
    if (event.type === 'compaction/start') pending.delete(String(session.id))
    if (event.type === 'assistant/attempt') {
      const { turn, step, stream } = event.data
      attempts.set(session, { turn, step, safe: reasoningOnly(stream) })
    }
    if (event.type === 'step/end' || event.type === 'turn/end') {
      attempts.delete(session)
      retryHeaders.delete(String(session.id))
    }
  }, { global: true })

  ctx.on('agent/request-error', async ({ agent, turn, step, provider, failure, signal }, next) => {
    const session = agent.session
    const id = String(session.id)
    const model = pending.get(id)
    if (provider !== 'workbuddy' || !model || failure.code !== 'PI_AI_ERROR'
        || !failure.message.startsWith(loopMarker)) return next()
    const attempt = attempts.get(session)
    attempts.delete(session)
    const abort = AbortSignal.any([signal, lifetime.signal])
    if (abort.aborted || !attempt?.safe || attempt.turn !== turn || attempt.step !== step) return

    const now = Date.now()
    const previous = budgets.get(session)
    const recent = (previous?.recent ?? []).filter(time => now - time < 600000)
    const sameStep = previous?.turn === turn && previous.step === step && previous.model === model
    const count = sameStep ? previous.count + 1 : 1
    if (count > 2 || recent.length >= 4) {
      warn('reasoning loop retry budget exhausted')
      return
    }
    const retryId = sameStep ? previous.retryId : randomUUID()
    budgets.set(session, { turn, step, model, count, retryId, recent: [...recent, now] })
    if (count === 2) {
      const engine = ctx.get('agentPresets')?.serviceFor(agent, 'compaction') ?? ctx.get('compaction')
      try {
        const range = engine && compactRange(session)
        if (range) await engine.compactRegion(...range, agent, AbortSignal.any([abort, AbortSignal.timeout(240000)]))
      } catch {
        if (!abort.aborted) warn('loop compaction unavailable, retrying with original context')
      }
    }
    const current = agent.model.current()
    if (abort.aborted || current?.provider !== provider || current.model !== model) return
    const retry = { retryId, turn, step, retry: count }
    session.append('llm/retry', { ...retry, provider, mode: 'normal', policyKey: 'workbuddy-reasoning-loop',
      maxRetries: 2, delayMs: 0, failure })
    session.append('llm/retry-started', retry)
    retryHeaders.set(id, { model, count })
    return { kind: 'retry' }
  }, { global: true, prepend: true })

  async function check(agent, selection, signal, running) {
    const id = String(agent.session.id)
    const model = pending.get(id)
    if (!model || selection?.provider !== 'workbuddy' || selection.model !== model) return
    const engine = ctx.get('agentPresets')?.serviceFor(agent, 'compaction') ?? ctx.get('compaction')
    if (!engine || signal.aborted) return
    let key
    try { key = (await readFile(keyPath, 'ascii')).trim() }
    catch (error) {
      if (error.code !== 'ENOENT') warn('cannot read local control key')
      return
    }
    if (!/^[a-f0-9]{64}$/.test(key) || signal.aborted) return
    const session_hash = createHash('sha256').update('session-routing-v1|' + id.trim()).digest('hex')
    const query = { session_hash, model }
    const { event_id } = await post('claim', key, { ...query, idle: !running }, signal)
    if (!event_id) return
    let status = 'skipped'
    try {
      const current = agent.model.current()
      if (signal.aborted || pending.get(id) !== model || current?.provider !== 'workbuddy'
          || current.model !== model || agent.status !== (running ? 'running' : 'idle')) {
        status = 'busy'
      } else {
        const abort = AbortSignal.any([signal, AbortSignal.timeout(240000)])
        let result
        if (running) {
          const range = compactRange(agent.session)
          if (range) result = await engine.compactRegion(...range, agent, abort)
        } else {
          result = await engine.compactNow(agent, abort)
        }
        if (result && !abort.aborted && result.shadowedSeqs?.length) {
          status = 'success'
          pending.delete(id)
        }
      }
    } catch (error) {
      status = error?.code === 'busy' ? 'busy' : 'failed'
      if (status === 'failed' && !signal.aborted) warn('compaction failed, retaining account')
    }
    const receipt = await post('result', key, { ...query, event_id, status }, lifetime.signal)
    if (!receipt.accepted) warn('expired or superseded compaction')
  }

  async function run(agent, selection, signal, running) {
    if (active.has(agent)) await active.get(agent)
    if (active.has(agent) || lifetime.signal.aborted || !pending.has(String(agent.session.id))) return
    const job = check(agent, selection, AbortSignal.any([signal, lifetime.signal]), running)
      .catch(() => { if (!signal.aborted) warn('local compaction check unavailable') })
    active.set(agent, job)
    try { await job } finally { active.delete(agent) }
  }

  ctx.on('agent/pre-step', async ({ agent, modelSelection, signal }, next) => {
    const decision = await next()
    if (decision.kind === 'enter' && !signal.aborted) await run(agent, modelSelection, signal, true)
    return decision
  }, { global: true })
  ctx.on('agent/status', ({ agent, status }) => {
    if (status === 'idle' && pending.has(String(agent.session.id))) {
      void run(agent, agent.model.current(), lifetime.signal, false)
    }
  }, { global: true })
  ctx.effect(() => async () => {
    lifetime.abort()
    pending.clear()
    retryHeaders.clear()
    await Promise.allSettled(active.values())
  }, name)
}

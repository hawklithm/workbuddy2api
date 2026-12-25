import assert from 'node:assert/strict'
import { apply } from './workbuddy-low-balance.mjs'

const hooks = {}
const records = []
const session = {
  id: 'local', surface: { nodes: [] },
  append: (type, data) => records.push({type, data}),
}
const selection = {provider:'workbuddy', model:'m'}
const agent = {session, model:{current:() => selection}}
const ctx = {
  on: (name, callback) => { hooks[name] = callback },
  get: () => undefined, effect: () => {}, logger: {warn: () => {}},
}
apply(ctx)
const failure = {code:'PI_AI_ERROR', message:'[workbuddy2api:reasoning_loop] test'}
const local = { ...selection, sessionId:session.id, baseURL:'http://localhost:8787/v1' }
const reasoning = [{type:'chunk', chunk:{type:'block-start', blockType:'reasoning'}},
  {type:'reasoning-chunks', texts:['synthetic']}]
function request(metadata = local) {
  const headers = new Headers()
  hooks['llm-pi-ai/request-headers'](metadata, headers, () => headers)
  return headers.get('x-deepseek-harness-loop-retry')
}
async function attempt(step, stream = reasoning, changes = {}) {
  hooks['session/event'](session, {type:'assistant/attempt', data:{turn:1, step, stream}})
  const action = await hooks['agent/request-error']({
    agent, turn:1, step, provider:'workbuddy', failure, signal:new AbortController().signal, ...changes,
  }, () => ({kind:'delegated'}))
  return action?.kind
}

request({...local, baseURL:'https://example.org/v1'})
assert.equal(await attempt(1), 'delegated')
assert.equal(request(), null)
assert.equal(await attempt(1, reasoning, {failure:{...failure, message:'other error'}}), 'delegated')
assert.equal(await attempt(1, reasoning, {signal:AbortSignal.abort()}), undefined)
for (const extra of [{type:'text-chunks'}, {type:'tool-call-chunks'}, {type:'unknown'},
  {type:'chunk', chunk:{type:'block-start', blockType:'tool-call'}}]) {
  assert.equal(await attempt(1, [...reasoning, extra]), undefined)
}
assert.equal(records.length, 0)
for (const step of [1,2]) {
  assert.equal(await attempt(step), 'retry')
  assert.equal(request(), '1')
  assert.equal(await attempt(step), 'retry')
  assert.equal(request(), '2')
  assert.equal(await attempt(step), undefined)
  assert.equal(request(), null)
}
assert.equal(await attempt(3), undefined)
assert.equal(records.filter(e => e.type === 'llm/retry').length, 4)
assert.equal(request(), null)

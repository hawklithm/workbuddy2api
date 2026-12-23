// Executed as stdin in the DSH checkout by test_dsh_compact.py, using its source aliases.
import assert from 'node:assert/strict'
import { Context } from '@deepseek-ai/cordis'
import Loader from '@deepseek-ai/cordis-plugin-loader'
import Group from '@deepseek-ai/cordis-plugin-group'
import AgentPresets from '@deepseek-ai/dsh-agent-preset-registry'
import AgentLoop from '@deepseek-ai/dsh-agent-loop'
import { mountAgentLoopTestDependencies } from '@deepseek-ai/dsh-agent-loop-testkit'
import { createUserMessage, LlmAdapter } from '@deepseek-ai/dsh-llm'
import TokenMeter from '@deepseek-ai/dsh-token-meter'
import { BasicCompactionEngine } from '@deepseek-ai/dsh-compaction-basic'
import { defineContentToolFixture } from '@deepseek-ai/dsh-tool-testkit'
import { textResponse, toolCallResponse } from './packages/core/agent-loop/tests/mock-adapter.ts'
import { imageOffloadProjection } from '@deepseek-ai/dsh-compaction-image-offload/projection'
const plugin = await import(process.env.COMPACT_PLUGIN)
const headerPlugin = await import(new URL('./workbuddy-session-header.mjs', process.env.COMPACT_PLUGIN))
const endpoint = process.env.TEST_SERVER
const assigned = process.env.TEST_ASSIGNED !== '0'
const send = globalThis.fetch
const receipts = []
const claims = []
globalThis.fetch = async (url, init) => {
  assert.ok(url.startsWith('http://127.0.0.1:8787/admin/api/dsh-compact/'))
  const response = await send(endpoint + new URL(url).pathname, init)
  if (url.endsWith('/claim')) claims.push([JSON.parse(init.body).idle, await response.clone().json()])
  if (url.endsWith('/result')) receipts.push([JSON.parse(init.body).status, await response.clone().json()])
  return response
}

for (const mode of ['running', 'idle', 'failed']) {
  const running = mode !== 'idle'
  const ctx = new Context()
  try {
    await mountAgentLoopTestDependencies(ctx)
    ctx.sessions.registerMessageProjection(imageOffloadProjection)
    await ctx.plugin(AgentLoop, {})
    await ctx.plugin(TokenMeter)
    if (running) {
      ctx.baseUrl = new URL('file:///').href
      await ctx.plugin(Loader)
      ctx.loader.builtins.group = Group
      ctx.loader.builtins.compactor = BasicCompactionEngine
      await ctx.plugin(AgentPresets, {default:'standard'})
      await ctx.agentPresets.register({id:'standard', plugins:[{
        name:'cordis:group', group:true, isolate:{compaction:true},
        config:[{name:'cordis:compactor',config:{auto:true}}],
      }]})
    } else {
      await ctx.plugin(BasicCompactionEngine, { auto: true })
    }
    await ctx.plugin(headerPlugin)
    await ctx.plugin(plugin)
    const agentId = mode + '-task'
    const calls = []
    const results = []
    const prior = receipts.length
    const before = claims.length
    class Adapter extends LlmAdapter {
      async resolveModel(provider, model) {
        return { provider, id: model, name: model, context: { contextWindow: 100000 } }
      }
      async *stream(options) {
        const headers = new Headers({'Content-Type': 'application/json'})
        const request = { provider:'workbuddy', model:'m', sessionId:options.sessionId,
          baseURL:'http://localhost:8787/v1', purpose:options.purpose }
        ctx.waterfall('llm-pi-ai/request-headers', request, headers, () => headers)
        assert.equal(headers.get('x-deepseek-harness-session-id'), agentId)
        const response = await send(endpoint + '/v1/chat/completions', {
          method:'POST', headers, body:JSON.stringify({model:'m', messages:[]}),
        })
        const reply = await response.json()
        assert.equal(response.status, 200, JSON.stringify(reply))
        calls.push([options.purpose ?? 'main', reply.account])
        if (options.purpose === 'compaction') {
          assert.equal(headers.get('x-deepseek-harness-purpose'), 'compaction')
          if (mode === 'failed') throw new Error('synthetic summary failure')
          yield* textResponse('short checkpoint')
        } else if (calls.length === 1 && running) {
          yield* toolCallResponse('call-1', 'echo', { input:'ping' })
        } else {
          if (running) {
            assert.ok(JSON.stringify(options.messages).includes(mode === 'failed' ? 'test history' : 'short checkpoint'))
            assert.ok(JSON.stringify(options.messages).includes('pong'))
          }
          yield* textResponse('done')
        }
      }
    }
    ctx.llm.registerAdapter(['workbuddy'], new Adapter())
    ctx.tools.register(defineContentToolFixture({
      name:'echo', description:'echo', parameters:{ input:{ type:'string' } },
      async execute() { return [{type:'text', text:'pong'}] },
    }))
    const agent = await ctx.agentLoop.create(agentId, {provider:'workbuddy', model:'m'})
    if (running) {
      await ctx.agentPresets.mount(agent.ctx)
      assert.equal(ctx.get('compaction'), undefined)
      assert.ok(ctx.agentPresets.serviceFor(agent, 'compaction'))
    }
    ctx.on('session/event', (_session, event) => {
      if (event.type === 'compaction/start') results.push([event.data.turn, agent.status])
      if (event.type === 'compaction/end' && event.data.error && mode !== 'failed') console.error(event.data.error)
      if (event.type === 'turn/end' && event.data.reason.kind === 'error') console.error(event.data.reason)
    })
    agent.followup(createUserMessage({content:[{type:'text', text:'test history '.repeat(400)}],source:{kind:'user'}}))
    await agent.whenIdle()
    if (mode === 'running') {
      // Account B is also below threshold. The idle check must not claim a second summary.
      for (let i=0; i<100 && claims.length < before + 2; i++) await new Promise(resolve => setTimeout(resolve, 20))
      assert.deepEqual(claims[before + 1], [true, {}])
    }
    for (let i=0; i<100 && receipts.length === prior; i++) await new Promise(resolve => setTimeout(resolve, 20))
    console.log(JSON.stringify({agentId, calls, results, receipt:receipts[prior]}))
    assert.deepEqual(results, [running ? [1, 'running'] : [null, 'idle']])
    assert.deepEqual(receipts[prior], [mode === 'failed' ? 'failed' : 'success', {accepted:true, switch_pending:assigned && mode !== 'failed'}])
    const expected = [['main','a'], ['compaction','a']]
    if (running) expected.push(['main',assigned && mode !== 'failed' ? 'b' : 'a'])
    assert.deepEqual(calls, expected)
    assert.equal(agent.session.snapshotEvents().filter(e => e.type === 'compaction/summary').length, mode === 'failed' ? 0 : 1)
  } finally { await ctx.fiber.dispose() }
}

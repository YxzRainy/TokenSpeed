import { modelName } from '../src/modelName.ts'
import assert from 'node:assert/strict'
import test from 'node:test'
import { realCodexSessions } from '../src/codexMetrics.ts'
import { conversationDuration, conversationReference, conversationsForSession } from '../src/conversationMetrics.ts'
import { localAgent, localAgents, nativeCalls, nativeConversations, nativeRequestDuration, nativeRequestSpeed, nativeSessions, listenerStatus, agentSource, sourceLabel, selectedNativeSession, sessionStorageKey } from '../src/localAgentMetrics.ts'
import type { NativeLocalAgent } from '../src/localAgentMetrics.ts'
import type { AgentSession, ConversationSummary, Measurement, WorkBuddyState } from '../src/types.ts'

const call = (agent: NativeLocalAgent, extra: Partial<Measurement> = {}): Measurement => ({
  id: 'same-request', connection_id: 'local', connection_name: '本机', model: 'model', protocol: 'responses',
  status: 'success', source: `${agent}_local`, timing_source: `${agent}_local`, duration_scope: 'request',
  started_at: '2026-11-01T12:00:00Z', end_time: '2026-11-01T12:00:02Z', duration_ms: 2000,
  input_tokens: 200, output_tokens: 100, avg_tps: 50, ...extra,
})
const session = (agent: NativeLocalAgent, extra: Partial<AgentSession> = {}): AgentSession => ({
  id: 'same-session', agent, source: `${agent}_local`, calls: [call(agent)],
  tools: [], turns: [], capabilities: [], request_count: 1, last_seen: '2026-11-01T12:00:02Z', ...extra,
})
const conversation = (agent: ConversationSummary['agent'], turn = 'same-turn', extra: Partial<ConversationSummary> = {}): ConversationSummary => ({
  id: `${agent}:same-session:${turn}`, agent, source: `${agent}_local`, session_id: 'same-session', root_turn_id: turn,
  started_at: '2026-11-01T12:00:00Z', end_time: '2026-11-01T12:00:02Z', last_seen: '2026-11-01T12:00:02Z',
  status: 'completed', duration_ms: 2000, duration_scope: 'conversation', boundary_complete: true,
  usage_complete: false, input_tokens: null, output_tokens: null, cache_read_tokens: null,
  total_tokens: null, reasoning_tokens: null, uncached_input_tokens: null, avg_tps: null,
  call_count: 0, subagent_count: 0, calls: [], models: [], ...extra,
})

test('all platform choices persist independently and unknown saved choices safely default', () => {
  assert.deepEqual(localAgents, ['codex', 'workbuddy', 'qoder', 'cursor', 'opencode', 'zcode', 'kimi', 'minimax',
    'claude', 'deepseek', 'lmstudio', 'antigravity'])
  for (const agent of localAgents) assert.equal(localAgent(agent), agent)
  assert.equal(new Set(localAgents.map(sessionStorageKey)).size, localAgents.length)
  for (const value of [null, '', 'trae', 'kimicode', 'TRAE CN', 'Cursor', 'unknown']) assert.equal(localAgent(value), 'codex')
})

test('same native IDs across platforms never mix sessions, requests or turns', () => {
  const nativeAgents = localAgents.filter(agent => agent !== 'codex')
  const sessions = nativeAgents.map(agent => session(agent))
  const codex: AgentSession = { ...session('cursor'), agent: 'codex', source: 'codex_local', calls: [] }
  const conversations = localAgents.flatMap(agent => [conversation(agent), conversation(agent, 'next-turn')])
  assert.deepEqual(realCodexSessions([...sessions, codex]), [codex])
  assert.equal(conversationsForSession(conversations, codex).length, 2)
  for (const agent of nativeAgents) {
    const selected = nativeSessions(agent, [...sessions, codex])
    assert.equal(selected.length, 1)
    assert.equal(selected[0].agent, agent)
    assert.deepEqual(nativeCalls(agent, selected[0]).map(item => item.source), [`${agent}_local`])
    const turns = nativeConversations(agent, conversations, selected[0])
    assert.deepEqual(turns.map(item => item.root_turn_id), ['same-turn', 'next-turn'])
    assert.ok(turns.every(item => item.agent === agent))
  }
})

test('simultaneous turns and reused turn IDs in another session remain separate and selectable', () => {
  for (const agent of ['deepseek', 'cursor', 'opencode', 'zcode', 'kimi', 'minimax'] as const) {
    const first = session(agent)
    const second = session(agent, { id: 'second-session', last_seen: '2026-11-01T12:01:00Z' })
    const sessions = [first, second]
    assert.equal(selectedNativeSession(agent, sessions)?.id, second.id)
    assert.equal(selectedNativeSession(agent, sessions, first.id)?.id, first.id)
    assert.deepEqual(sessions.map(item => item.id), ['same-session', 'second-session'])
    const turns = [conversation(agent), conversation(agent, 'next-turn'), conversation(agent, 'same-turn', { id: 'other-conversation', session_id: second.id })]
    const own = nativeConversations(agent, turns, first)
    assert.equal(own.length, 2)
    assert.equal(new Set(own.map(conversationReference)).size, 2)
    assert.equal(nativeConversations(agent, turns, second).length, 1)
    assert.equal(nativeConversations(agent, [conversation(agent, 'same-turn', { source: 'proxy' })], first).length, 0)
  }
})

test('DeepSeek native turn boundaries stay visible and timed without inventing model calls or usage', () => {
  const turn = conversation('deepseek')
  const own = nativeConversations('deepseek', [turn], session('deepseek', { calls: [], request_count: 0 }))
  assert.equal(own.length, 1)
  assert.equal(own[0].call_count, 0)
  assert.equal(conversationDuration(own[0]), 2000)
  assert.equal(own[0].total_tokens, null)
  assert.equal(own[0].avg_tps, null)
})

test('Claude follows a measured session but keeps manual pins and empty histories accessible', () => {
  const current = session('claude', { id: 'current', capabilities: [], last_seen: '2026-11-02T12:00:00Z' })
  const measured = session('claude', { id: 'measured', capabilities: ['用量'], last_seen: '2026-11-01T12:00:00Z' })
  assert.equal(selectedNativeSession('claude', [current, measured]), measured)
  assert.equal(selectedNativeSession('claude', [current, measured], current.id), current)
  assert.equal(selectedNativeSession('claude', [current]), current)
})

test('new platform calls require exact provenance and complete request timing', () => {
  for (const agent of ['deepseek', 'cursor', 'opencode', 'zcode', 'kimi', 'minimax'] as const) {
    assert.equal(nativeRequestSpeed(call(agent)), 50)
    for (const change of [
      { source: 'proxy' }, { timing_source: 'otel' }, { duration_scope: 'conversation' },
      { duration_ms: null }, { duration_ms: Infinity }, { duration_ms: 0 },
      { started_at: undefined }, { end_time: undefined }, { avg_tps: 5000 },
      { output_tokens: null }, { output_tokens: NaN }, { status: 'error' }, { transport: 'cli_buffered' },
    ] satisfies Partial<Measurement>[]) assert.equal(nativeRequestSpeed(call(agent, change)), null, JSON.stringify(change))
    const missingUsage = call(agent, { input_tokens: null, output_tokens: null, total_tokens: null, avg_tps: null })
    assert.equal(nativeRequestDuration(missingUsage), 2000)
    assert.equal(nativeRequestSpeed(missingUsage), null)
    assert.equal(nativeCalls(agent, session(agent, { calls: [missingUsage] })).length, 1)
  }
})

test('only a verified reader may report listening, independent of stored history', () => {
  const info: WorkBuddyState = { status: 'watching', installed: true, supported: true, message: '已读取', capabilities: [], listening: true, running: true }
  for (const agent of localAgents) {
    const state = { observing: true, sessions: [], [agent]: info, diagnostics: { codex_conversations: info } }
    assert.equal(agentSource(state, agent), info)
    assert.equal(listenerStatus(info, true, true), '监听中')
    assert.equal(listenerStatus({ ...info, usage_available: false }, true, true), '待用量')
    assert.equal(listenerStatus(undefined, true, true), '未确认')
    assert.equal(listenerStatus(info, false, true), '已暂停')
    assert.equal(listenerStatus(info, true, false), '已断开')
    assert.equal(listenerStatus({ ...info, listening: false, received: 500 }, true, true), '未监听')
    assert.equal(listenerStatus({ ...info, running: false }, true, true), '未运行')
    assert.equal(listenerStatus({ ...info, running: null }, true, true), '未确认')
    assert.equal(listenerStatus({ ...info, running: undefined }, true, true), '未确认')
    for (const status of ['paused', 'waiting', 'unavailable', 'not_installed', 'unknown', 'stopped'] as const)
      assert.notEqual(listenerStatus({ ...info, status }, true, true), '监听中')
  }
  assert.equal(sourceLabel('kimi', info), 'Work 记录')
  assert.equal(sourceLabel('minimax', info), '本机记录')
  assert.equal(sourceLabel('workbuddy', { ...info, read_mode: 'log' }), '本机日志')
})

test('model captions preserve versions, punctuation, and unrelated model IDs', () => {
  assert.equal(modelName('gpt-6.3-astra'), 'GPT-6.3-Astra')
  assert.equal(modelName('GPT-6.2-SOL'), 'GPT-6.2-Sol')
  assert.equal(modelName('gpt-6.1 terra'), 'GPT-6.1 Terra')
  assert.equal(modelName('gpt-5.6-luna'), 'GPT-5.6-Luna')
  assert.equal(modelName('minimax/MiniMax-M4'), 'MiniMax-M4')
  assert.equal(modelName('vendor/mymodel-xl'), 'vendor/mymodel-xl')
  assert.equal(modelName('GPT-6.3-Astra'), 'GPT-6.3-Astra')
})

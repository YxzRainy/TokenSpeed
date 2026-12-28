import assert from 'node:assert/strict'
import test from 'node:test'
import { localAgent, realWorkBuddySessions } from '../src/workbuddyMetrics.ts'
import { realCodexSessions } from '../src/codexMetrics.ts'
import { conversationsForSession } from '../src/conversationMetrics.ts'
import { realQoderSessions, selectedQoderSession, qoderCalls, qoderDisplayConversation, qoderDisplaySession, qoderModelName, qoderRequestDuration, qoderRequestSpeed, qoderSpeedMissingLabel, qoderStatusLabel } from '../src/qoderMetrics.ts'
import type { AgentSession, ConversationSummary, Measurement, QoderState } from '../src/types.ts'

const call = (extra: Partial<Measurement> = {}): Measurement => ({
  id: 'qoder-request', connection_id: 'qoder-local', connection_name: '本机 Qoder CN',
  model: 'actual-model', protocol: 'responses', source: 'qoder_local', timing_source: 'qoder_local',
  duration_scope: 'request', status: 'success', output_tokens: 100, duration_ms: 2000, avg_tps: 50,
  started_at: '2026-11-01T12:00:00Z', end_time: '2026-11-01T12:00:02Z', ...extra,
})
const session = (extra: Partial<AgentSession> = {}): AgentSession => ({
  id: 'qoder:local-session', agent: 'qoder', source: 'qoder_local', calls: [call()],
  capabilities: [], tools: [], turns: [], request_count: 1, last_seen: '2026-11-01T12:00:02Z', ...extra,
})
const info = (extra: Partial<QoderState> = {}): QoderState => ({
  status: 'watching', installed: true, supported: true, capabilities: [], message: '本机观察中', ...extra,
})

test('Qoder CN is a persistent supported Agent choice without changing the default', () => {
  assert.equal(localAgent('qoder'), 'qoder')
  assert.equal(localAgent('workbuddy'), 'workbuddy')
  for (const value of [null, '', 'Qoder CN', 'unknown']) assert.equal(localAgent(value), 'codex')
})

test('Qoder sessions and conversations stay isolated from other clients and synthetic calls', () => {
  const local = session()
  const other = [session({ agent: 'workbuddy', source: 'workbuddy_local' }), session({ agent: 'codex', source: 'codex_local' }), session({ source: 'proxy' }), session({ id: 'subscription-test:run' })]
  assert.deepEqual(realQoderSessions([...other, local]).map(item => item.id), [local.id])
  assert.deepEqual(realWorkBuddySessions([local]), [])
  assert.deepEqual(realCodexSessions([local]), [])
  const conversations = [
    { id: 'qoder-turn', agent: 'qoder', session_id: local.id },
    { id: 'codex-turn', agent: 'codex', session_id: local.id },
    { id: 'other-qoder-turn', agent: 'qoder', session_id: 'other-session' },
  ] as ConversationSummary[]
  assert.deepEqual(conversationsForSession(conversations, local).map(item => item.id), ['qoder-turn'])
  for (const item of other) assert.deepEqual(qoderCalls(item), [])
})

test('Qoder follows latest activity and pinning without mutating the source list', () => {
  const source = [session({ id: 'first' }), session({ id: 'latest', last_seen: '2026-11-01T12:00:10Z' })]
  assert.equal(selectedQoderSession(source)?.id, 'latest')
  assert.equal(selectedQoderSession(source, 'first')?.id, 'first')
  assert.equal(selectedQoderSession(source, 'removed')?.id, 'latest')
  assert.deepEqual(source.map(item => item.id), ['first', 'latest'])
  const calls = [call({ id: 'old' }), call({ id: 'missing', output_tokens: null, duration_ms: null, avg_tps: null, end_time: '2026-11-01T12:00:11Z' })]
  assert.deepEqual(qoderCalls(session({ calls })).map(item => item.id), ['missing', 'old'])
  assert.equal(qoderRequestSpeed(qoderCalls(session({ calls }))[0]), null)
  assert.deepEqual(calls.map(item => item.id), ['old', 'missing'])
})

test('Qoder speeds require native complete request timing and exact output usage', () => {
  assert.equal(qoderRequestSpeed(call({ ttft_ms: 10 })), 50)
  assert.equal(qoderRequestDuration(call()), 2000)
  assert.equal(qoderRequestSpeed(call({ output_tokens: 0, avg_tps: 0 })), 0)
  for (const extra of [
    { source: 'workbuddy_local' }, { timing_source: 'otel' }, { duration_scope: 'turn' },
    { duration_scope: undefined }, { started_at: undefined }, { end_time: undefined },
    { end_time: '2026-11-01T11:59:59Z' }, { transport: 'cli_buffered' },
    { avg_tps: 5000 }, { avg_tps: NaN }, { output_tokens: 1.5 }, { output_tokens: null },
    { duration_ms: Infinity }, { duration_ms: -1 }, { duration_ms: 0 },
    { status: 'error' }, { status: 'incomplete' }, { status: 'cancelled' },
  ] satisfies Partial<Measurement>[]) assert.equal(qoderRequestSpeed(call(extra)), null, JSON.stringify(extra))
  assert.equal(qoderSpeedMissingLabel(call({ duration_ms: null })), '缺少计时')
  assert.equal(qoderSpeedMissingLabel(call({ output_tokens: null })), '未提供用量')
})

test('Qoder timing and call counts remain available when native usage is omitted', () => {
  const partial = call({ output_tokens: null, input_tokens: null, total_tokens: null, avg_tps: null })
  const calls = qoderCalls(session({ calls: [partial] }))
  assert.equal(calls.length, 1)
  assert.equal(qoderRequestDuration(calls[0]), 2000)
  assert.equal(qoderRequestSpeed(calls[0]), null)
  assert.equal(qoderSpeedMissingLabel(calls[0]), '未提供用量')
  assert.equal(calls[0].output_tokens, null)
})

test('Qoder model names use the local cache in sessions and every conversation without changing stored aliases', () => {
  const labels = { qmodel_latest: 'Qwen4-Max-Preview', dfmodel: 'DeepSeek-Flash' }
  const original = session({ model: 'qmodel_latest', calls: [call({ model: 'qmodel_latest' })] })
  const conversation = { id: 'turn', models: ['qmodel_latest', 'dfmodel', 'unknown'], calls: [call({ model: 'qmodel_latest' })] } as ConversationSummary
  const displayed = qoderDisplaySession(original, labels)
  const displayedConversation = qoderDisplayConversation(conversation, labels)
  assert.equal(displayed.model, 'Qwen4-Max-Preview')
  assert.equal(displayed.calls[0].model, 'Qwen4-Max-Preview')
  assert.deepEqual(displayedConversation.models, ['Qwen4-Max-Preview', 'DeepSeek-Flash', 'unknown'])
  assert.equal(displayedConversation.calls[0].model, 'Qwen4-Max-Preview')
  assert.equal(original.model, 'qmodel_latest')
  assert.equal(original.calls[0].model, 'qmodel_latest')
  assert.deepEqual(conversation.models, ['qmodel_latest', 'dfmodel', 'unknown'])
  assert.equal(qoderModelName('qmodel_latest', undefined), 'qmodel_latest')
  assert.equal(qoderModelName('__proto__', labels), '__proto__')
})

test('Qoder call list excludes CLI bridge, demos and records from other sources', () => {
  const calls = [call(), call({ id: 'demo', model: 'tokenspeed-demo' }), call({ id: 'cli', transport: 'cli_buffered' }), call({ id: 'proxy', source: 'proxy' }), call({ id: 'demo-connection', connection_id: 'demo-local' })]
  assert.deepEqual(qoderCalls(session({ calls })).map(item => item.id), ['qoder-request'])
})

test('Qoder status distinguishes absent, unsupported and paused monitoring', () => {
  assert.equal(qoderStatusLabel(undefined, true), '正在检查本机')
  assert.equal(qoderStatusLabel(info(), true), '正在观察')
  assert.equal(qoderStatusLabel(info({ status: 'not_installed', installed: false }), true), '未检测到 Qoder CN')
  assert.equal(qoderStatusLabel(info({ status: 'unavailable', supported: false }), true), '暂不可采集')
  assert.equal(qoderStatusLabel(info(), false), '已暂停观察')
})

import assert from 'node:assert/strict'
import test from 'node:test'
import { requestOutputTokens } from '../src/codexMetrics.ts'
import { localAgent, realWorkBuddySessions, selectedWorkBuddySession, workbuddyCalls, workbuddyCallTrend, workbuddyRequestDuration, workbuddyRequestSpeed, workbuddySpeedMissingLabel, workbuddyStatusLabel } from '../src/workbuddyMetrics.ts'
import type { AgentSession, Measurement, WorkBuddyState } from '../src/types.ts'

const call = (extra: Partial<Measurement> = {}): Measurement => ({
  id: 'workbuddy-request', connection_id: 'workbuddy-local', connection_name: '本机 WorkBuddy',
  model: 'actual-model', protocol: 'responses', source: 'workbuddy_local', timing_source: 'workbuddy_local',
  duration_scope: 'request', status: 'success', output_tokens: 100, duration_ms: 2000, avg_tps: 50,
  started_at: '2026-11-01T12:00:00Z', end_time: '2026-11-01T12:00:02Z', ...extra,
})
const session = (extra: Partial<AgentSession> = {}): AgentSession => ({
  id: 'workbuddy:local-session', agent: 'workbuddy', source: 'workbuddy_local', calls: [call()],
  capabilities: [], tools: [], turns: [], request_count: 1, last_seen: '2026-11-01T12:00:02Z', ...extra,
})
const info = (extra: Partial<WorkBuddyState> = {}): WorkBuddyState => ({
  status: 'watching', installed: true, supported: true, capabilities: [], message: '本机观察中', ...extra,
})

test('local Agent choice defaults to Codex and accepts explicit local platforms', () => {
  for (const value of [null, '', 'CODEX', 'unknown']) assert.equal(localAgent(value), 'codex')
  assert.equal(localAgent('claude'), 'claude')
  assert.equal(localAgent('codex'), 'codex')
  assert.equal(localAgent('workbuddy'), 'workbuddy')
})

test('WorkBuddy selection stays isolated from Codex, CLI benchmarks and unknown sources', () => {
  const local = session()
  const codex = session({ id: 'codex', agent: 'codex', source: 'otel' })
  const testRun = session({ id: 'subscription-test:test', source: 'workbuddy_local' })
  const proxy = session({ id: 'proxy', source: 'proxy' })
  assert.deepEqual(realWorkBuddySessions([codex, testRun, proxy, local]).map(item => item.id), [local.id])
  assert.deepEqual(workbuddyCalls(codex), [])
  assert.deepEqual(workbuddyCalls(proxy), [])
})

test('WorkBuddy follows latest activity, honors pinning and does not mutate sessions', () => {
  const first = session({ id: 'first' })
  const second = session({ id: 'second', last_seen: '2026-11-01T12:00:10Z' })
  const source = [first, second]
  assert.equal(selectedWorkBuddySession(source)?.id, 'second')
  assert.equal(selectedWorkBuddySession(source, 'first')?.id, 'first')
  assert.equal(selectedWorkBuddySession(source, 'deleted')?.id, 'second')
  assert.deepEqual(source.map(item => item.id), ['first', 'second'])
})

test('WorkBuddy request speed uses complete request timing and native token usage', () => {
  const current = call({ ttft_ms: 10 })
  assert.equal(workbuddyRequestSpeed(current), 50)
  assert.equal(workbuddyRequestDuration(current), 2000)
  assert.equal(requestOutputTokens(current), 100)
  assert.equal(workbuddyRequestSpeed(call({ avg_tps: 5000 })), null)
})

test('WorkBuddy trend shows only verified calls in completion order, with their own effort', () => {
  const first = call({ request_effort: 'high' })
  const second = call({ end_time: '2026-11-01T12:00:08Z', request_effort: 'max', output_tokens: 120, avg_tps: 60 })
  const items = [second, call({ status: 'error' }), call({ source: 'proxy' }), call({ avg_tps: 500 }), first]
  const points = workbuddyCallTrend(items)
  assert.deepEqual(points.map(point => point.value), [50, 60])
  assert.match(points[0].detail, /推理 高/)
  assert.match(points[1].detail, /推理 Max/)
  assert.doesNotMatch(workbuddyCallTrend([call()])[0].detail, /推理/)
  assert.equal(workbuddyCallTrend(Array(40).fill(first)).length, 32)
  assert.equal(items[0], second)
})

test('latest incomplete WorkBuddy measurement remains visible and never borrows an older speed', () => {
  const old = call({ id: 'old' })
  const latest = call({ id: 'latest', output_tokens: 300, duration_ms: null, avg_tps: null,
    started_at: '2026-11-01T12:01:00Z', end_time: '2026-11-01T12:01:02Z' })
  const source = session({ calls: [old, latest] })
  const calls = workbuddyCalls(source)
  assert.deepEqual(calls.map(item => item.id), ['latest', 'old'])
  assert.equal(workbuddyRequestSpeed(calls[0]), null)
  assert.equal(workbuddySpeedMissingLabel(calls[0]), '缺少计时')
  assert.equal(requestOutputTokens(calls[0]), 300)
  assert.equal(workbuddyRequestSpeed(calls[1]), 50)
  assert.deepEqual(source.calls.map(item => item.id), ['old', 'latest'])
})

test('first response, turn duration and unproven provenance never become request speed', () => {
  for (const extra of [
    { source: 'otel' }, { source: 'subscription_test' }, { timing_source: 'cli_buffered' },
    { timing_source: undefined }, { duration_scope: 'turn' }, { duration_scope: undefined },
    { duration_ms: null, ttft_ms: 20 }, { started_at: undefined }, { end_time: undefined },
    { end_time: 'invalid' }, { end_time: '2026-11-01T11:59:59Z' }, { transport: 'cli_buffered' },
  ] satisfies Partial<Measurement>[]) assert.equal(workbuddyRequestSpeed(call(extra)), null, JSON.stringify(extra))
})

test('invalid or missing WorkBuddy values stay unavailable instead of producing fake rates', () => {
  for (const duration of [NaN, Infinity, -1, 0]) assert.equal(workbuddyRequestSpeed(call({ duration_ms: duration })), null)
  for (const tokens of [NaN, Infinity, -1, 1.5, null]) assert.equal(workbuddyRequestSpeed(call({ output_tokens: tokens })), null)
  for (const speed of [NaN, Infinity, -1, null]) assert.equal(workbuddyRequestSpeed(call({ avg_tps: speed })), null)
  assert.equal(workbuddySpeedMissingLabel(call({ output_tokens: null })), '未提供用量')
  assert.equal(workbuddyRequestDuration(call({ output_tokens: null })), 2000)
  assert.equal(workbuddyRequestSpeed(call({ output_tokens: 0, avg_tps: 0 })), 0)
})

test('failed WorkBuddy calls keep known usage and timing but do not count as successful speed', () => {
  for (const status of ['error', 'cancelled', 'incomplete', 'running']) {
    const current = call({ status })
    assert.equal(workbuddyRequestSpeed(current), null)
    assert.equal(workbuddyRequestDuration(current), 2000)
    assert.equal(requestOutputTokens(current), 100)
  }
})

test('native WorkBuddy call list excludes synthetic, proxy and buffered records', () => {
  const calls = [call(), call({ id: 'demo', model: 'tokenspeed-demo-fast' }),
    call({ id: 'proxy', source: 'proxy' }), call({ id: 'cli', transport: 'cli_buffered' }),
    call({ id: 'demo-connection', connection_id: 'demo-local' })]
  assert.deepEqual(workbuddyCalls(session({ calls })).map(item => item.id), ['workbuddy-request'])
})

test('WorkBuddy status distinguishes paused, absent and unsupported collectors', () => {
  assert.equal(workbuddyStatusLabel(undefined, true), '正在检查本机')
  assert.equal(workbuddyStatusLabel(info(), true), '正在观察')
  assert.equal(workbuddyStatusLabel(info({ status: 'not_installed', installed: false }), true), '未检测到 WorkBuddy')
  assert.equal(workbuddyStatusLabel(info({ status: 'unavailable', supported: false }), true), '暂不可采集')
  assert.equal(workbuddyStatusLabel(info(), false), '已暂停观察')
  assert.equal(workbuddyStatusLabel(info({ status: 'paused' }), true), '已暂停观察')
})

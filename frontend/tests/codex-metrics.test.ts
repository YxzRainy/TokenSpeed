import assert from 'node:assert/strict'
import test from 'node:test'
import { observedCalls, realCodexSessions, requestDuration, requestOutputTokens, requestSpeed, requestSpeedMissingLabel, requestSpeedUnavailableReason, selectedCodexSession, timedObservedCalls } from '../src/codexMetrics.ts'
import type { AgentSession, Measurement } from '../src/types.ts'

const call = (extra: Partial<Measurement> = {}): Measurement => ({
  id: 'real-call', connection_id: 'otel', connection_name: 'Agent 遥测', model: 'actual-model',
  protocol: 'responses', source: 'otel', status: 'success', started_at: '2026-10-31T12:00:00Z',
  output_tokens: 100, ...extra,
})
const session = (extra: Partial<AgentSession> = {}): AgentSession => ({
  id: 'real-session', agent: 'codex', source: 'otel', calls: [call()],
  capabilities: [], tools: [], turns: [], request_count: 1, last_seen: '2026-10-31T12:00:00Z', ...extra,
})
const traceCall = (extra: Partial<Measurement> = {}): Measurement => call({
  id: 'observed-trace', source: 'otel_trace', timing_source: 'codex_trace_observed',
  output_tokens: 99, duration_ms: 10000, avg_tps: 9.9,
  started_at: '2026-10-31T12:00:00Z', end_time: '2026-10-31T12:00:10Z', ...extra,
})

test('automatic home ignores a newer subscription benchmark and demo/anonymous sources', () => {
  const real = session()
  const benchmark = session({ id: 'subscription-test:new', source: 'subscription_test', last_seen: '2026-10-31T13:00:00Z', calls: [call({ source: 'subscription_test', avg_tps: 17 })] })
  const anonymous = session({ id: 'proxy-unattributed:test', source: 'proxy' })
  const demo = session({ id: 'demo-session', calls: [call({ model: 'tokenspeed-demo-fast' })] })
  const buffered = session({ id: 'cli-session', calls: [call({ transport: 'cli_buffered' })] })
  assert.deepEqual(realCodexSessions([benchmark, demo, anonymous, buffered, real]).map(item => item.id), ['real-session'])
  assert.equal(selectedCodexSession([benchmark, real])?.id, real.id)
})

test('home follows newest real activity and honors a pinned session', () => {
  const first = session({ id: 'first' })
  const second = session({ id: 'second', last_seen: '2026-10-31T13:00:00+00:00' })
  assert.equal(selectedCodexSession([first, second])?.id, 'second')
  assert.equal(selectedCodexSession([first, second], 'first')?.id, 'first')
  assert.equal(selectedCodexSession([first, second], 'deleted')?.id, 'second')
})

test('latest call keeps unknown speed and does not borrow an older good sample', () => {
  const old = call({ id: 'old', duration_ms: 2000, avg_tps: 50 })
  const recent = call({ id: 'recent', started_at: '2026-10-31T12:01:00Z', ttft_ms: 100 })
  const noise = call({ id: 'transport-only', output_tokens: null, started_at: '2026-10-31T12:02:00Z' })
  const calls = observedCalls(session({ calls: [old, noise, recent] }))
  assert.deepEqual(calls.map(item => item.id), ['recent', 'old'])
  assert.equal(requestSpeed(calls[0]), null)
  assert.equal(requestSpeed(calls[1]), 50)
})

test('request speed requires a successful measured whole request', () => {
  assert.equal(requestSpeed(call({ duration_ms: 2000, avg_tps: 50 })), 50)
  assert.equal(requestSpeed(call({ ttft_ms: 20 })), null)
  assert.equal(requestSpeed(call({ duration_ms: 20, avg_tps: null })), null)
  assert.equal(requestSpeed(call({ duration_ms: 2000, avg_tps: 50, status: 'error' })), null)
  assert.equal(requestSpeed(call({ duration_ms: 2000, avg_tps: 50, transport: 'cli_buffered' })), null)
  assert.equal(requestSpeed(call({ duration_ms: 2000, avg_tps: 50, output_tokens: null })), null)
})

test('a correlated whole trace keeps per-call speed, output and duration independent of first response', () => {
  const traced = call({ timing_source: 'otel_trace_correlated', duration_ms: 3200, avg_tps: 31.25, ttft_ms: 20 })
  assert.equal(requestSpeed(traced), 31.25)
  assert.equal(requestOutputTokens(traced), 100)
  assert.equal(requestDuration(traced), 3200)
  assert.equal(requestSpeedUnavailableReason(traced), null)
})

test('a first-response-only sample visibly lacks timing and cannot become a per-call speed', () => {
  const firstOnly = call({ duration_ms: null, ttft_ms: 200, avg_tps: 500 })
  assert.equal(requestSpeed(firstOnly), null)
  assert.equal(requestDuration(firstOnly), null)
  assert.equal(requestSpeedMissingLabel(firstOnly), '缺少计时')
  assert.match(requestSpeedUnavailableReason(firstOnly)!, /首响应时间不能作为请求总耗时/)
  assert.equal(requestOutputTokens(firstOnly), 100)
})

test('missing usage is separate from timing, and provider reasons stay available', () => {
  const missingUsage = call({ duration_ms: 2000, avg_tps: 50, output_tokens: null })
  assert.equal(requestDuration(missingUsage), 2000)
  assert.equal(requestOutputTokens(missingUsage), null)
  assert.equal(requestSpeed(missingUsage), null)
  assert.equal(requestSpeedMissingLabel(missingUsage), '未提供')
  assert.match(requestSpeedUnavailableReason(missingUsage)!, /输出 token/)
  const reason = '客户端未发送完整请求 trace。'
  assert.equal(requestSpeedUnavailableReason(call({ speed_unavailable_reason: reason })), reason)
})

test('invalid values do not render as measured timing, usage or speed', () => {
  for (const duration of [Number.NaN, Number.POSITIVE_INFINITY, -1]) {
    const invalid = call({ duration_ms: duration, avg_tps: 50 })
    assert.equal(requestDuration(invalid), null)
    assert.equal(requestSpeed(invalid), null)
  }
  for (const tokens of [Number.NaN, Number.POSITIVE_INFINITY, -1, 1.5]) {
    const invalid = call({ output_tokens: tokens, duration_ms: 2000, avg_tps: 50 })
    assert.equal(requestOutputTokens(invalid), null)
    assert.equal(requestSpeed(invalid), null)
  }
  for (const speed of [Number.NaN, Number.POSITIVE_INFINITY, -1]) {
    assert.equal(requestSpeed(call({ duration_ms: 2000, avg_tps: speed })), null)
  }
})

test('zero output remains a measured zero while failed or buffered calls never gain a speed', () => {
  const zero = call({ output_tokens: 0, duration_ms: 1000, avg_tps: 0 })
  assert.equal(requestOutputTokens(zero), 0)
  assert.equal(requestSpeed(zero), 0)
  const failed = call({ status: 'error', duration_ms: 1200, avg_tps: 50 })
  assert.equal(requestDuration(failed), 1200)
  assert.equal(requestSpeed(failed), null)
  assert.match(requestSpeedUnavailableReason(failed)!, /未成功完成/)
  const buffered = call({ transport: 'cli_buffered', duration_ms: 1200, avg_tps: 50 })
  assert.equal(requestDuration(buffered), null)
  assert.equal(requestOutputTokens(buffered), null)
  assert.equal(requestSpeed(buffered), null)
})

test('observed trace speed stays separate from native totals, throughput and old subscription tests', () => {
  const native = call({ id: 'native-sse', output_tokens: 250, ttft_ms: 90 })
  const current = session({ calls: [native], trace_calls: [traceCall()], request_count: 1, output_tokens: 250, throughput_tps: 4.5 })
  const original = structuredClone(current)
  const traces = timedObservedCalls(current)
  assert.equal(requestSpeed(traces[0]), 9.9)
  assert.equal(requestOutputTokens(traces[0]), 99)
  assert.equal(requestDuration(traces[0]), 10000)
  assert.equal(traces[0].ttft_ms, undefined)
  assert.equal(observedCalls(current).length, 1)
  assert.equal(observedCalls(current)[0].output_tokens, 250)
  assert.equal(requestSpeed(observedCalls(current)[0]), null)
  assert.equal(current.request_count, 1)
  assert.equal(current.output_tokens, 250)
  assert.equal(current.throughput_tps, 4.5)
  assert.deepEqual(current, original)
  const oldTest = session({ id: 'subscription-test:old', source: 'subscription_test', calls: [call({ source: 'subscription_test', avg_tps: 17 })], trace_calls: [traceCall()] })
  assert.deepEqual(timedObservedCalls(oldTest), [])
  assert.equal(selectedCodexSession([oldTest, current])?.id, current.id)
})

test('trace observations require exact provenance and complete finite measurements', () => {
  assert.deepEqual(timedObservedCalls(null), [])
  assert.deepEqual(timedObservedCalls(session()), [])
  for (const extra of [
    { source: 'otel' }, { source: 'subscription_test' }, { timing_source: 'otel_trace_correlated' },
    { timing_source: undefined }, { transport: 'cli_buffered' }, { status: 'incomplete' },
    { avg_tps: null }, { avg_tps: Number.POSITIVE_INFINITY }, { duration_ms: null },
    { output_tokens: null }, { duration_ms: 0 }, { end_time: undefined },
    { end_time: 'invalid' }, { end_time: '2026-10-31T11:59:59Z' },
    { started_at: undefined }, { model: 'tokenspeed-demo-fast' },
  ] satisfies Partial<Measurement>[]) {
    assert.deepEqual(timedObservedCalls(session({ trace_calls: [traceCall(extra)] })), [], JSON.stringify(extra))
  }
  assert.deepEqual(timedObservedCalls(session({ agent: 'claude', trace_calls: [traceCall()] })), [])
  assert.deepEqual(timedObservedCalls(session({ source: 'unknown', trace_calls: [traceCall()] })), [])
  assert.deepEqual(timedObservedCalls(session({ id: 'proxy-unattributed:sample', trace_calls: [traceCall()] })), [])
})

test('complete trace observations are newest first without reordering native or source arrays', () => {
  const earlier = traceCall({ id: 'earlier' })
  const later = traceCall({ id: 'later', started_at: '2026-10-31T12:00:10Z', end_time: '2026-10-31T12:00:20Z' })
  const current = session({ trace_calls: [earlier, later] })
  assert.deepEqual(timedObservedCalls(current).map(item => item.id), ['later', 'earlier'])
  assert.deepEqual(current.trace_calls?.map(item => item.id), ['earlier', 'later'])
  assert.equal(observedCalls(current)[0].id, 'real-call')
})

test('a trace-first Codex session is visible only with a strictly valid complete trace', () => {
  const valid = session({ id: 'trace-first-real', source: 'otel_trace', calls: [], trace_calls: [traceCall()] })
  const invalid = session({ id: 'trace-first-incomplete', source: 'otel_trace', calls: [], trace_calls: [traceCall({ duration_ms: null })], last_seen: '2026-10-31T13:00:00Z' })
  assert.deepEqual(realCodexSessions([invalid, valid]).map(item => item.id), ['trace-first-real'])
  assert.equal(selectedCodexSession([invalid, valid])?.id, valid.id)
  assert.equal(timedObservedCalls(valid).length, 1)
  assert.equal(observedCalls(valid).length, 0)
})

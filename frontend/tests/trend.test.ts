import assert from 'node:assert/strict'
import test from 'node:test'
import { cachePercent, compactCount, turnTrend } from '../src/trend.ts'
import type { ConversationSummary, CodexTokenWindow, DailyUsage } from '../src/types.ts'

const turn = (second: number, extra: Partial<ConversationSummary> = {}): ConversationSummary => ({
  id: String(second), source: 'codex_local', agent: 'codex', session_id: 'session',
  last_seen: '2026-10-01T10:00:00Z', end_time: new Date(1_800_000_000_000 + second * 1000).toISOString(),
  status: 'completed', duration_ms: 1000, duration_scope: 'conversation', boundary_complete: true,
  input_tokens: 100, output_tokens: second, total_tokens: 100 + second, avg_tps: second,
  cache_read_tokens: null, reasoning_tokens: null, uncached_input_tokens: null, call_count: 1,
  subagent_count: 0, usage_complete: true, models: ['test'], calls: [], ...extra,
})

test('chart orders finished turns and drops invalid readings without mutating the input', () => {
  const turns = [turn(7), turn(4, { status: 'running' }), turn(8, { avg_tps: 10 }),
    turn(1, { duration_ms: null }), turn(3), turn(0), turn(6, { status: 'error' })]
  assert.deepEqual(turnTrend(turns, 'speed').map(p => p.value), [0, 3, 7])
  assert.equal(turns[0].id, '7')
  assert.deepEqual(turnTrend([turn(1, { avg_tps: null })], 'duration').map(p => p.value), [1])
  assert.equal(turnTrend(Array.from({ length: 50 }, (_, i) => turn(i)), 'speed').length, 32)
})

test('windowed chart follows the count and bounds of the aggregate even if other pages are newer', () => {
  const usage: CodexTokenWindow = {
    total_tokens: 205, target_tokens: 100_000_000, output_tokens: 5, duration_ms: 2000, avg_tps: 2.5,
    session_count: 1, skipped_turns: 0, estimated: false, turn_count: 2,
    start_time: turn(0).end_time!, end_time: turn(3).end_time!,
  }
  const turns = [turn(4), turn(1), turn(3), turn(2), turn(3, { total_tokens: null })]
  assert.deepEqual(turnTrend(turns, 'speed', usage).map(p => p.value), [2, 3])
  assert.deepEqual(turnTrend(turns, 'speed', { ...usage, turn_count: 0 }), [])
  const chart = [1, 3].map(second => ({ end_time: turn(second).end_time!, avg_tps: second, models: ['gpt-6.3-astra'] }))
  assert.deepEqual(turnTrend(turns, 'speed', { ...usage, chart }).map(p => p.value), [1, 3])
  assert.deepEqual(turnTrend([], 'speed', { ...usage, chart }).map(p => p.value), [1, 3])
  assert.deepEqual(turnTrend(turns, 'speed', { ...usage, chart: [] }), [])
})

test('daily cache share uses input only and unknowns stay unavailable', () => {
  const usage: DailyUsage = { total_tokens: 112, input_tokens: 100, cache_read_tokens: 80, output_tokens: 12, response_count: 4, missing_totals: 0 }
  assert.equal(cachePercent(usage), 80)
  assert.equal(cachePercent({ ...usage, cache_read_tokens: 0 }), 0)
  for (const cache_read_tokens of [null, 101, -1]) assert.equal(cachePercent({ ...usage, cache_read_tokens }), null)
  assert.equal(cachePercent({ ...usage, input_tokens: 0 }), null)
  assert.equal(cachePercent({ ...usage, missing_totals: 1 }), null)
})

test('count formatting distinguishes empty, zero and large totals', () => {
  assert.equal(compactCount(null), '—')
  assert.equal(compactCount(0), '0')
  assert.equal(compactCount(5678), '5,678')
  assert.equal(compactCount(270321), '270.32K')
  assert.equal(compactCount(120200000), '120.2M')
  assert.equal(compactCount(1_000_000_000), '1,000M')
  assert.equal(compactCount(1_000_760_000), '1,000.76M')
  assert.equal(compactCount(2_011_302_000), '2,011.3M')
})

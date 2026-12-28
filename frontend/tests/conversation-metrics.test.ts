import assert from 'node:assert/strict'
import test from 'node:test'
import { realCodexSessions } from '../src/codexMetrics.ts'
import { tierSpeedView } from '../src/codexSpeed.ts'
import { codexDashboardTurns, conversationTokenBreakdown, primaryModels, reasoningEffortLabel, serviceTierLabel, visibleLiveTurns } from '../src/conversationMetrics.ts'
import { latestLocalReading, speedComparison, conversationDuration, conversationSpeed, conversationSpeedLabel, conversationTimingLabel, conversationsForSession, liveCodexTurns, mergeConversationPages, tokenCount, ungroupedCalls } from '../src/conversationMetrics.ts'
import type { AgentSession, ConversationSummary, Measurement } from '../src/types.ts'

const call = (id: string): Measurement => ({ id, connection_id: 'local', connection_name: '本机', model: 'model', protocol: 'responses', status: 'success' })
const session = (extra: Partial<AgentSession> = {}): AgentSession => ({ id: 'root-session', agent: 'codex', source: 'codex_local', calls: [], capabilities: [], tools: [], turns: [], request_count: 0, ...extra })
const conversation = (extra: Partial<ConversationSummary> = {}): ConversationSummary => ({
  id: 'root-turn', agent: 'codex', session_id: 'root-session', root_turn_id: 'root-turn',
  started_at: '2026-11-01T10:00:00Z', end_time: '2026-11-01T10:00:10Z', last_seen: '2026-11-01T10:00:10Z',
  status: 'completed', duration_ms: 10000, duration_scope: 'conversation', avg_tps: 10,
  input_tokens: 900, cache_read_tokens: 800, output_tokens: 100, reasoning_tokens: 20,
  total_tokens: 1000, uncached_input_tokens: 100, call_count: 2, subagent_count: 1,
  usage_complete: true, boundary_complete: true, models: ['model'], calls: [call('a'), call('b')], source: 'codex_local', ...extra,
})

test('root conversations stay isolated by agent and session, newest first without mutation', () => {
  const first = conversation()
  const latest = conversation({ id: 'latest', started_at: '2026-11-01T11:00:00Z' })
  const otherSession = conversation({ id: 'other', session_id: 'another-session' })
  const otherAgent = conversation({ id: 'workbuddy', agent: 'workbuddy' })
  const source = [first, otherSession, otherAgent, latest]
  assert.deepEqual(conversationsForSession(source, session()).map(item => item.id), ['latest', 'root-turn'])
  assert.deepEqual(source.map(item => item.id), ['root-turn', 'other', 'workbuddy', 'latest'])
  assert.deepEqual(conversationsForSession(source, null), [])
  assert.deepEqual(conversationsForSession(undefined, session()), [])
})

test('conversation speed uses output over wall time and rejects a total-token or average-call rate', () => {
  assert.equal(conversationSpeed(conversation()), 10)
  assert.equal(conversationSpeed(conversation({ avg_tps: 100 })), null)
  assert.equal(conversationSpeed(conversation({ avg_tps: 17.5 })), null)
  assert.equal(conversationSpeed(conversation({ total_tokens: 900000 })), 10)
  assert.equal(conversationSpeed(conversation({ output_tokens: 0, avg_tps: 0 })), 0)
})

test('latest valid speed follows the app and respects active, incomplete and corrected readings', () => {
  const turn = conversation({ agent: 'kimi', source: 'kimi_local', id: 'old' })
  const fresh = { ...turn, id: 'other', session_id: 'other', started_at: '2026-11-01T10:01:00Z' }
  const pending = { ...fresh, id: 'pending', root_turn_id: 'pending', avg_tps: null }
  assert.equal(latestLocalReading([pending, turn]), turn)
  assert.equal(latestLocalReading([pending]), pending)
  assert.equal(latestLocalReading([turn], fresh), fresh)
  assert.equal(latestLocalReading([fresh], turn), fresh)
  assert.equal(latestLocalReading([turn], fresh, turn.root_turn_id), turn)
  assert.equal(latestLocalReading([pending, turn], { ...fresh, agent: 'minimax' }), turn)
  for (const extra of [{ usage_complete: false }, { status: 'error' as const }, { status: 'cancelled' as const }]) {
    const correction = { ...fresh, ...extra }
    assert.equal(latestLocalReading([correction, turn], fresh), turn)
    assert.equal(conversationSpeed(correction), null)
  }
  assert.equal(speedComparison({ ...turn, speed_baseline: { turn_count: 11, avg_tps: 5 } }, 10), null)
})

test('expanded token shares use total input for cache and total output for reasoning', () => {
  const compact = conversation({ calls: [] })
  const calls = [
    { ...call('a'), input_tokens: 800, cache_read_tokens: 800, output_tokens: 80, reasoning_tokens: 10 },
    { ...call('b'), input_tokens: 100, cache_read_tokens: 0, output_tokens: 20, reasoning_tokens: 10 },
  ]
  assert.equal(conversationTokenBreakdown(compact).reasoningShare, null)
  assert.deepEqual(conversationTokenBreakdown(compact, calls), {
    input: 900, output: 100, cached: 800, uncached: 100, reasoning: 20,
    cacheHitRate: 800 / 900 * 100, reasoningShare: 20,
  })
  assert.equal(conversationTokenBreakdown(conversation({ calls, cache_read_tokens: 900, uncached_input_tokens: 0 })).cacheHitRate, 100)
})

test('zero cache or reasoning counts are measured zeroes, zero denominators have no rate', () => {
  const zero = conversation({
    cache_read_tokens: 0, uncached_input_tokens: 900, reasoning_tokens: 0,
    call_count: 1, calls: [{ ...call('a'), output_tokens: 100, reasoning_tokens: 0 }],
  })
  assert.equal(conversationTokenBreakdown(zero).cacheHitRate, 0)
  assert.equal(conversationTokenBreakdown(zero).reasoningShare, 0)
  const empty = conversationTokenBreakdown({ ...zero, input_tokens: 0, uncached_input_tokens: 0, output_tokens: 0,
    calls: [{ ...call('a'), output_tokens: 0, reasoning_tokens: 0 }] })
  assert.equal(empty.uncached, 0)
  assert.equal(empty.cacheHitRate, null)
  assert.equal(empty.reasoningShare, null)
})

test('missing fields, partial turns and stale responses cannot imply whole-turn shares', () => {
  const first = { ...call('a'), output_tokens: 80, reasoning_tokens: 20 }
  const second = { ...call('b'), output_tokens: 20, reasoning_tokens: 0 }
  const partial = conversationTokenBreakdown(conversation({ uncached_input_tokens: null,
    calls: [first, { ...second, reasoning_tokens: null }] }))
  assert.equal(partial.cached, 800)
  assert.equal(partial.uncached, null)
  assert.equal(partial.reasoning, 20)
  assert.equal(partial.cacheHitRate, null)
  assert.equal(partial.reasoningShare, null)
  const incomplete = conversationTokenBreakdown(conversation({ usage_complete: false, calls: [first, second] }))
  assert.equal(incomplete.cacheHitRate, null)
  assert.equal(incomplete.reasoningShare, null)
  for (const change of [{ cache_read_tokens: null }, { uncached_input_tokens: 0 }, { input_tokens: 700 }]) {
    assert.equal(conversationTokenBreakdown(conversation(change)).cacheHitRate, null)
  }
  for (const calls of [[first], [first, { ...second, reasoning_tokens: 21 }], [first, { ...second, output_tokens: 23 }]]) {
    assert.equal(conversationTokenBreakdown(conversation({ calls })).reasoningShare, null)
  }
})

test('unknown or incomplete wall boundaries cannot become whole-conversation timing', () => {
  for (const extra of [{ duration_scope: 'unknown' as const }, { boundary_complete: false }, { duration_ms: NaN }, { duration_ms: Infinity }, { duration_ms: -1 }]) {
    assert.equal(conversationDuration(conversation(extra)), null)
    assert.equal(conversationSpeed(conversation(extra)), null)
  }
  for (const extra of [{ avg_tps: null }, { avg_tps: NaN }, { avg_tps: -1 }, { output_tokens: null }, { output_tokens: 1.5 }, { duration_ms: 0 }]) assert.equal(conversationSpeed(conversation(extra)), null)
})

test('observed WorkBuddy call intervals keep honest labels without implying a task boundary', () => {
  const observed = conversation({ agent: 'workbuddy', duration_scope: 'observed_calls', boundary_complete: false })
  assert.equal(conversationDuration(observed), 10000)
  assert.equal(conversationSpeed(observed), 10)
  assert.equal(conversationTimingLabel(observed), '已观测调用耗时')
  assert.equal(conversationSpeedLabel(observed), '调用观测均速')
  assert.equal(conversationTimingLabel(conversation()), '总耗时')
})

test('fallback hides exact grouped records without guessing trace/native relationships', () => {
  const native = call('a')
  const trace = { ...call('independent-trace'), output_tokens: 100 }
  const unknown = call('unknown')
  assert.deepEqual(ungroupedCalls([native, trace, unknown], [conversation()]).map(item => item.id), ['independent-trace', 'unknown'])
})

test('Codex root sessions are selectable before they have individually timed calls', () => {
  assert.deepEqual(realCodexSessions([session()]).map(item => item.id), ['root-session'])
  assert.deepEqual(realCodexSessions([session({ id: 'subscription-test:fake' })]), [])
  for (const value of [NaN, Infinity, -1, 1.5, null, undefined]) assert.equal(tokenCount(value), null)
  assert.equal(tokenCount(0), 0)
})

test('paged histories isolate five platforms and sessions even with identical native IDs', () => {
  const all = ['codex', 'workbuddy', 'qoder', 'deepseek', 'cursor'].map(agent => conversation({ agent: agent as ConversationSummary['agent'], id: 'shared-turn', source: `${agent}_local`, session_id: 'shared-session' }))
  for (const agent of ['codex', 'workbuddy', 'qoder', 'deepseek', 'cursor']) {
    const current = mergeConversationPages(agent, 'shared-session', [], all)
    assert.equal(current.length, 1)
    assert.equal(current[0].agent, agent)
    assert.deepEqual(mergeConversationPages(agent, 'different-session', current, all), [])
  }
})

test('live refresh updates the same turn and preserves loaded older pages without duplicates', () => {
  const old = conversation({ id: 'old', started_at: '2026-10-01T10:00:00Z' })
  const active = conversation({ id: 'active', status: 'running', started_at: '2026-11-01T11:00:00Z' })
  const completed = { ...active, status: 'completed' as const }
  const merged = mergeConversationPages('codex', 'root-session', [old, active], [completed, conversation()])
  assert.deepEqual(merged.map(item => item.id), ['active', 'root-turn', 'old'])
  assert.equal(merged[0].status, 'completed')
  assert.equal(active.status, 'running')
  assert.equal(mergeConversationPages('codex', 'root-session', merged, [old]).length, 3)
})

test('model history spans sessions and drops a turn when later records attribute it to multiple models', () => {
  const active = conversation({ id: 'active', single_model: 'model', started_at: '2026-11-01T11:00:00Z' })
  const older = conversation({ id: 'older', single_model: 'model', session_id: 'other-session' })
  const otherModel = conversation({ id: 'other-model', single_model: 'another-model', models: ['another-model'] })
  const firstPage = mergeConversationPages('codex', '', [], [active, older, otherModel], 'model')
  assert.deepEqual(firstPage.map(item => item.id), ['active', 'older'])

  const mixed = { ...active, single_model: null, models: ['model', 'another-model'] }
  assert.deepEqual(mergeConversationPages('codex', '', firstPage, [mixed], 'model'), [older])
  assert.deepEqual(mergeConversationPages('codex', 'root-session', [], firstPage, 'model'), [active])
})

test('live Codex turns include concurrent sessions and drop completed or superseded turns', () => {
  const now = Date.parse('2026-11-01T10:10:00Z')
  const running = conversation({ id: 'running', status: 'running', last_seen: '2026-11-01T10:09:54Z' })
  const other = { ...running, id: 'other', session_id: 'other-session', started_at: '2026-11-01T10:08:00Z' }
  const stale = { ...running, id: 'stale', session_id: 'stale-session', last_seen: '2026-11-01T09:00:00Z' }
  const anotherClient = conversation({ ...running, id: 'workbuddy', agent: 'workbuddy' })
  const completed = conversation({ id: 'completed', started_at: '2026-11-01T10:09:00Z' })
  assert.deepEqual(liveCodexTurns([running, other, stale, anotherClient], now).map(turn => turn.id), ['other', 'running'])
  assert.deepEqual(liveCodexTurns([completed, running, other], now).map(turn => turn.id), ['other'])
})

test('Astra live row and filtered panel use one reading even when history lags', () => {
  const now = Date.parse('2026-11-01T10:00:15Z')
  const model = 'gpt-6.3-astra'
  const turn = conversation({ status: 'running', boundary_complete: false, end_time: undefined, models: [model], single_model: model })
  const next = { ...turn, duration_ms: 12500, avg_tps: 8 }
  const other = { ...turn, id: 'other', session_id: 'other-session', single_model: 'other', models: ['other'] }
  for (const history of [[], [turn], [next]]) {
    const result = codexDashboardTurns([other, next], history, '', model, now)
    assert.equal(result.live.length, 2)
    assert.deepEqual(result.conversations, [next])
    assert.equal(result.live.find(t => t.id === turn.id), result.conversations[0])
  }
  assert.deepEqual(codexDashboardTurns([turn], [next], '', model, now).conversations, [next])
  assert.deepEqual(codexDashboardTurns([turn], [], 'other-session', model, now).conversations, [])
  const mixed = { ...turn, single_model: null, models: [model, 'other'], last_seen: '2026-11-01T10:00:14Z' }
  assert.deepEqual(codexDashboardTurns([mixed], [turn], '', model, now).conversations, [])
})

test('live monitor includes concurrent starts beyond history and retires finished sessions', () => {
  const now = Date.parse('2026-11-01T10:00:15Z')
  const active = conversation({ status: 'running', boundary_complete: false, end_time: undefined, single_model: 'model' })
  const waiting = { ...active, id: 'waiting', session_id: 'b', models: [], single_model: null,
    calls: [], call_count: 0, output_tokens: null, avg_tps: null }
  const mixed = { ...active, id: 'mixed', session_id: 'c', models: ['model', 'other'], single_model: null }
  const current = [active, waiting, mixed]
  const { live } = codexDashboardTurns([], [active], '', 'model', now, current)
  assert.equal(visibleLiveTurns(live, 'model').length, 3)
  assert.equal(visibleLiveTurns(live, 'model').find(turn => turn.session_id === 'b')?.avg_tps, null)
  assert.equal(live[0].duration_ms, 15000)
  assert.equal(conversationSpeed(live[0]), 100 / 15)
  assert.equal(codexDashboardTurns([], [active], '', 'model', now, [waiting, mixed]).live.length, 2)
  assert.equal(codexDashboardTurns([], [conversation()], '', 'model', now, current).live.length, 2)
  assert.equal(codexDashboardTurns([], [active], '', 'model', now, []).live.length, 0)
})

test('pinning a conversation leaves concurrent sessions in the live count and list', () => {
  const now = Date.parse('2026-11-01T10:00:15Z')
  const current = ['a', 'b', 'c', 'd'].map(id => conversation({
    id, session_id: id, status: 'running', boundary_complete: false, single_model: 'model',
  }))
  const { live, conversations } = codexDashboardTurns([], [], 'b', 'model', now, current)
  assert.deepEqual(conversations.map(t => t.session_id), ['b'])
  assert.deepEqual(visibleLiveTurns(live, 'model').map(t => t.session_id), ['a', 'b', 'c', 'd'])
  assert.equal(visibleLiveTurns(live, 'different-model').length, 0)
})

test('reasoning level reflects the recorded setting, independent of token counts', () => {
  assert.equal(reasoningEffortLabel(conversation({ reasoning_effort: 'high' })), '高')
  assert.equal(reasoningEffortLabel(conversation({ reasoning_effort: 'xhigh' })), '超高')
  assert.equal(reasoningEffortLabel(conversation({ reasoning_effort: 'max' })), 'Max')
  assert.equal(reasoningEffortLabel(conversation({ reasoning_effort: 'ultra' })), 'Ultra')
  assert.equal(reasoningEffortLabel(conversation({ reasoning_effort: 'persistent' })), '持续')
  assert.equal(reasoningEffortLabel(conversation({ reasoning_effort: 'none' })), '关闭')
  assert.equal(reasoningEffortLabel(conversation({ reasoning_tokens: 500 })), '未记录')
  assert.equal(reasoningEffortLabel(conversation({ reasoning_effort: 'max', request_effort: 'medium' })), '中')
  assert.deepEqual(primaryModels(conversation({ models: ['codex-auto-review', 'model'] })), ['model'])
  assert.deepEqual(primaryModels(conversation({ models: ['helper', 'model'], primary_models: ['model'] })), ['model'])
  assert.deepEqual(primaryModels(conversation({ models: ['codex-auto-review'], primary_models: [] })), [])
})

test('Fast is a per-turn service tier independent of effort and measured speed', () => {
  assert.equal(serviceTierLabel(conversation({ service_tier: 'priority', reasoning_effort: 'low' })), 'Fast')
  assert.equal(serviceTierLabel(conversation({ service_tier: 'default', reasoning_effort: 'max' })), '标准')
  assert.equal(serviceTierLabel(conversation({ reasoning_effort: 'max', avg_tps: 500 })), null)
  assert.equal(serviceTierLabel(conversation({ service_tier: 'unknown' })), null)
  assert.equal(serviceTierLabel(conversation({ service_tier: 'fast' })), 'Fast')
  assert.equal(serviceTierLabel(conversation({ service_tier: 'ultrafast' })), 'Ultrafast')
})

test('Fast speed and chart share explicit local tiers, the selected model and the pin', () => {
  const fast = conversation({ service_tier: 'fast', single_model: 'model' })
  const priority = { ...fast, id: 'priority', session_id: 'other', service_tier: 'priority',
    duration_ms: 2500, avg_tps: 40, started_at: '2026-11-01T10:00:07Z' }
  const turns = [priority, fast, fast,
    ...['default', 'ultrafast', 'unknown', null].map((service_tier, i) => ({ ...priority, id: String(i), service_tier })),
    conversation({ id: 'partial', service_tier: 'fast', usage_complete: false }),
    conversation({ id: 'cancel', service_tier: 'fast', status: 'cancelled' }),
    conversation({ id: 'stale', service_tier: 'fast', status: 'running' }),
    conversation({ id: 'not-codex', service_tier: 'fast', agent: 'workbuddy' }),
  ]
  const options = { tier: 'fast' as const, turns, sessionId: '', model: '', live: [] }
  assert.deepEqual(tierSpeedView(options).turns, [priority, fast])
  assert.equal(tierSpeedView({ ...options, sessionId: fast.session_id }).latest, fast)
  assert.equal(tierSpeedView({ ...options, model: 'other' }).latest, undefined)
  assert.equal(tierSpeedView({ ...options, tier: 'all', sessionId: fast.session_id }).latest, fast)
})

test('live speeds supersede measured turns only when readable and never fall back to other modes', () => {
  const completed = conversation({ service_tier: 'priority', single_model: 'model' })
  const running = conversation({ id: 'live', service_tier: 'fast', single_model: 'model', status: 'running',
    started_at: '2026-11-01T10:01:00Z', end_time: undefined, boundary_complete: false })
  const options = { tier: 'fast' as const, turns: [completed], sessionId: '', model: '', live: [running] }
  assert.equal(tierSpeedView(options).latest, running)
  const pending = { ...running, avg_tps: null, output_tokens: null }
  assert.equal(tierSpeedView({ ...options, live: [pending] }).latest, completed)
  assert.equal(tierSpeedView({ ...options, tier: 'all', turns: [], live: [pending] }).latest, pending)
  const server = { ...options, snapshot: { older: [completed] }, live: [], turns: [] }
  assert.equal(tierSpeedView(server).latest, completed)
  assert.equal(tierSpeedView({ ...server, model: 'none' }).latest, undefined)
  assert.equal(tierSpeedView({ ...server, turns: [{ ...completed, service_tier: 'default' }] }).latest, undefined)
})

test('standard, Fast and Ultrafast have independent samples, mixed and missing tiers stay in all', () => {
  const standard = conversation({ id: 'std', service_tier: 'default', request_effort: 'max' })
  const fast = conversation({ id: 'fast', service_tier: 'priority', request_effort: 'low' })
  const ultra = conversation({ id: 'ultra', service_tier: 'ultrafast' })
  const mixed = { ...fast, id: 'mixed', service_tier_mixed: true }
  const turns = [standard, fast, ultra, mixed, conversation({ request_effort: 'max' })]
  const options = { turns, sessionId: '', model: '', live: [] }
  assert.equal(serviceTierLabel(mixed), '混合')
  assert.equal(tierSpeedView({ ...options, tier: 'all' }).turns.length, 5)
  assert.deepEqual(tierSpeedView({ ...options, tier: 'fast' }).turns, [fast])
  assert.deepEqual(tierSpeedView({ ...options, tier: 'standard' }).turns, [standard])
  assert.deepEqual(tierSpeedView({ ...options, tier: 'ultrafast' }).turns, [ultra])
  assert.equal(tierSpeedView({ ...options, tier: 'standard', turns: [fast] }).latest, undefined)
})

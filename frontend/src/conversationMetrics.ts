import { timestamp } from './codexMetrics.ts'
import type { AgentSession, ConversationSummary, Measurement } from './types.ts'

export function tokenCount(value: number | null | undefined): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null
}

// A turn can have complete output usage even when only some responses report
// reasoning. Check the responses loaded on expansion against the same totals.
function hasFullReasoning(turn: ConversationSummary, calls: Measurement[]) {
  if (!turn.usage_complete || !turn.call_count || calls.length !== turn.call_count) return false
  let output = 0
  let reasoning = 0
  for (const call of calls) {
    const part = tokenCount(call.reasoning_tokens)
    const total = tokenCount(call.output_tokens)
    if (part == null || total == null || part > total) return false
    output += total
    reasoning += part
  }
  return output === turn.output_tokens && reasoning === turn.reasoning_tokens
}

export function conversationTokenBreakdown(turn: ConversationSummary, calls = turn.calls) {
  const input = tokenCount(turn.input_tokens)
  const cached = tokenCount(turn.cache_read_tokens)
  const uncached = tokenCount(turn.uncached_input_tokens)
  const output = tokenCount(turn.output_tokens)
  const reasoning = tokenCount(turn.reasoning_tokens)

  // The server withholds the uncached count if any cache read is missing.
  const cacheComplete = turn.usage_complete && input != null && cached != null
    && uncached != null && cached + uncached === input

  return {
    input, output, cached, reasoning,
    uncached: cacheComplete ? uncached : null,
    cacheHitRate: cacheComplete && input > 0 ? cached / input * 100 : null,
    reasoningShare: reasoning != null && output != null && output > 0 && hasFullReasoning(turn, calls)
      ? reasoning / output * 100 : null,
  }
}

export function conversationReference(conversation: ConversationSummary): string {
  return (conversation.root_turn_id || conversation.id).slice(-8)
}

export function conversationsForSession(conversations: ConversationSummary[] | undefined, session: AgentSession | null): ConversationSummary[] {
  if (!session) return []
  return (conversations || []).filter(item => item.agent === session.agent && item.session_id === session.id)
    .sort((a, b) => timestamp(b.started_at || b.observed_at || b.last_seen) - timestamp(a.started_at || a.observed_at || a.last_seen))
}

export function liveCodexTurns(conversations: ConversationSummary[] | undefined, now: number): ConversationSummary[] {
  const latest = new Map<string, ConversationSummary>()
  for (const turn of conversations ?? []) {
    if (turn.agent !== 'codex' || turn.source !== 'codex_local') continue
    const previous = latest.get(turn.session_id)
    if (!previous || timestamp(turn.started_at || turn.observed_at) > timestamp(previous.started_at || previous.observed_at))
      latest.set(turn.session_id, turn)
  }
  // A missing stop record can leave old turns marked running indefinitely.
  return [...latest.values()].filter(turn => {
    const age = now - timestamp(turn.last_seen)
    return turn.status === 'running' && age >= -5000 && age < 15 * 60 * 1000
  }).sort((a, b) => timestamp(b.started_at) - timestamp(a.started_at))
}

export function mergeConversationPages(agent: string, sessionId: string, previous: ConversationSummary[], incoming: ConversationSummary[], model = ''): ConversationSummary[] {
  const records = new Map<string, ConversationSummary>()
  for (const item of [...previous, ...incoming]) {
    if (item.agent === agent && (!sessionId || item.session_id === sessionId) && item.source === `${agent}_local`) records.set(item.id, item)
  }
  return [...records.values()]
    .filter(item => !model || item.single_model === model)
    .sort((a, b) => timestamp(b.started_at || b.observed_at || b.last_seen) - timestamp(a.started_at || a.observed_at || a.last_seen) || b.id.localeCompare(a.id))
}

// The live snapshot and the paged history are sampled at different times.
// Use a single reading per turn, including while the history request is pending.
export function codexDashboardTurns(snapshot: ConversationSummary[] | undefined, history: ConversationSummary[], sessionId: string, model: string, now: number, current?: ConversationSummary[]) {
  const records = new Map(history.map(turn => [turn.id, turn]))
  for (const turn of snapshot ?? []) {
    if (turn.agent !== 'codex' || turn.source !== 'codex_local') continue
    const prior = records.get(turn.id)
    if (prior && timestamp(prior.last_seen) > timestamp(turn.last_seen)) continue
    if (prior && prior.last_seen === turn.last_seen && turn.status === 'running'
      && (prior.boundary_complete || (prior.duration_ms ?? 0) > (turn.duration_ms ?? 0))) continue
    records.set(turn.id, turn)
  }
  // The server scans all sessions. A stale history page must not bring a
  // finished turn back, or hide one that started before the first page.
  const candidates = current?.map(turn => {
    const newer = records.get(turn.id)
    return newer && (timestamp(newer.last_seen) > timestamp(turn.last_seen)
      || newer.last_seen === turn.last_seen && newer.boundary_complete) ? newer : turn
  })
  const live = liveCodexTurns(candidates ?? [...records.values()], now).map(turn => {
    const start = timestamp(turn.started_at)
    if (!current || !start || turn.duration_scope !== 'conversation') return turn
    const duration = Math.max(turn.duration_ms ?? 0, now - start)
    const speed = conversationSpeed(turn) != null && turn.output_tokens != null && duration > 0
      ? turn.output_tokens * 1000 / duration : null
    return { ...turn, duration_ms: duration, avg_tps: speed }
  })
  const page = history.map(turn => records.get(turn.id)!)
  const conversations = sessionId || model ? mergeConversationPages('codex', sessionId, page, live, model) : []
  return { conversations, live }
}

// Pinning a session scopes history only. The live tab monitors concurrent sessions.
export function visibleLiveTurns(turns: ConversationSummary[], model: string) {
  return turns.filter(turn => !model || turn.models.includes(model) || !turn.models.length)
}

export function primaryModels(turn: ConversationSummary) {
  if (turn.agent !== 'codex') return turn.models
  // A compact legacy snapshot lacks the per-thread breakdown.
  return turn.primary_models ?? turn.models.filter(model => model !== 'codex-auto-review')
}

const effortLabels: Record<string, string> = {
  none: '关闭', minimal: '极低', low: '低', medium: '中', high: '高', xhigh: '超高',
  max: 'Max', ultra: 'Ultra', persistent: '持续',
}

export function reasoningEffortLabel(turn: Pick<ConversationSummary, 'request_effort' | 'reasoning_effort'>) {
  const effort = turn.request_effort || turn.reasoning_effort
  return effort && Object.hasOwn(effortLabels, effort) ? effortLabels[effort] : '未记录'
}

export const tierLabels = { all: '全部', standard: '标准', fast: 'Fast', ultrafast: 'Ultrafast', mixed: '混合', unknown: '未知' } as const

export function serviceTier(turn: ConversationSummary) {
  if (turn.service_tier_mixed) return 'mixed'
  if (turn.service_tier === 'priority' || turn.service_tier === 'fast') return 'fast'
  if (turn.service_tier === 'ultrafast') return 'ultrafast'
  if (turn.service_tier === 'default') return 'standard'
  return 'unknown'
}

export function serviceTierLabel(turn: ConversationSummary) {
  const key = serviceTier(turn)
  return key === 'unknown' ? null : tierLabels[key]
}

export function conversationDuration(conversation: ConversationSummary | undefined): number | null {
  if (!conversation || conversation.duration_scope === 'unknown'
    || conversation.duration_scope === 'conversation' && !conversation.boundary_complete
      && !(conversation.status === 'running' && timestamp(conversation.started_at) > 0)) return null
  const duration = conversation.duration_ms
  return typeof duration === 'number' && Number.isFinite(duration) && duration >= 0 ? duration : null
}

export function conversationSpeed(conversation: ConversationSummary | undefined): number | null {
  const duration = conversationDuration(conversation)
  const output = tokenCount(conversation?.output_tokens)
  const reported = conversation?.avg_tps
  if (!conversation || conversation.status === 'error' || conversation.status === 'cancelled'
    || conversation.usage_complete === false || duration == null || duration <= 0 || output == null
    || typeof reported !== 'number' || !Number.isFinite(reported) || reported < 0) return null
  const expected = output / (duration / 1000)
  return Math.abs(reported - expected) <= Math.max(0.01, expected * 0.001) ? expected : null
}

// A fixed session never receives a reading from a different session. When
// following an app, the last good turn may be outside the visible history page.
export function latestLocalReading(turns: ConversationSummary[], recentSpeed?: ConversationSummary, activeTurnId?: string) {
  const active = activeTurnId ? turns.find(turn => turn.root_turn_id === activeTurnId) : undefined
  if (active && conversationSpeed(active) != null) return active
  const measured = turns.find(turn => conversationSpeed(turn) != null)
  const newest = turns[0]
  if (recentSpeed && (!newest || recentSpeed.agent === newest.agent) && conversationSpeed(recentSpeed) != null
    && !turns.some(turn => turn.id === recentSpeed.id)) {
    const time = (turn: ConversationSummary) => timestamp(turn.started_at || turn.observed_at || turn.last_seen)
    if (!measured || time(recentSpeed) > time(measured)) return recentSpeed
  }
  // A prompt without a reply has no numbers. Keep the last observed output
  // or duration visible for clients that never report a reliable speed.
  return measured ?? turns.find(turn => conversationDuration(turn) != null || tokenCount(turn.output_tokens) != null)
    ?? active ?? newest
}

export function speedComparison(turn: ConversationSummary, speed: number | null) {
  const baseline = turn.speed_baseline
  if (!baseline || !Number.isInteger(baseline.turn_count) || baseline.turn_count < 1 || baseline.turn_count > 10
    || !Number.isFinite(baseline.avg_tps) || baseline.avg_tps < 0) return null
  const average = baseline.avg_tps
  const delta = speed != null && average > 0 ? (speed / average - 1) * 100 : null
  return { count: baseline.turn_count, average, percent: delta == null || !Number.isFinite(delta) ? null : Math.round(delta * 10) / 10 }
}

export function conversationTimingLabel(conversation: ConversationSummary | undefined): string {
  if (conversation?.agent === 'lmstudio' && conversation.duration_scope === 'observed_calls') return '生成耗时'
  return conversation?.duration_scope === 'observed_calls' ? '已观测调用耗时' : '总耗时'
}

export function conversationSpeedLabel(conversation: ConversationSummary | undefined): string {
  return conversation?.duration_scope === 'observed_calls' ? '调用观测均速' : '整体输出速度'
}

export function ungroupedCalls(calls: Measurement[], conversations: ConversationSummary[]): Measurement[] {
  const grouped = new Set(conversations.flatMap(item => item.calls.map(call => call.id)))
  return calls.filter(call => !grouped.has(call.id))
}

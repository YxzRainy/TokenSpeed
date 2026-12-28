import type { AgentSession, Measurement } from './types'

export function timestamp(value: string | undefined): number {
  const parsed = value ? Date.parse(value) : NaN
  return Number.isFinite(parsed) ? parsed : 0
}

export function isObservedCall(call: Measurement): boolean {
  return call.source !== 'subscription_test'
    && call.transport !== 'cli_buffered'
    && call.timing_source !== 'cli_buffered'
    && !call.model?.startsWith('tokenspeed-demo')
    && !call.connection_id?.startsWith('demo-')
}

export function realCodexSessions(sessions: AgentSession[]): AgentSession[] {
  return sessions.filter(session => {
    const hasTrace = timedObservedCalls(session).length > 0
    return session.agent === 'codex'
      && (['otel', 'merged', 'proxy', 'codex_local'].includes(session.source) || session.source === 'otel_trace' && hasTrace)
      && !/^(subscription-test:|proxy-unattributed:|unattributed:|trace:)/.test(session.id)
      && (!session.calls?.length || session.calls.some(isObservedCall) || hasTrace)
  })
    .sort((a, b) => timestamp(b.last_seen) - timestamp(a.last_seen))
}

export function selectedCodexSession(sessions: AgentSession[], pinned = ''): AgentSession | null {
  const observed = realCodexSessions(sessions)
  return observed.find(session => session.id === pinned) || observed[0] || null
}

export function observedCalls(session: AgentSession | null): Measurement[] {
  return (session?.calls || []).filter(call => isObservedCall(call)
    && (call.output_tokens != null || call.ttft_ms != null || call.duration_ms != null
      || ['error', 'incomplete', 'running', 'cancelled'].includes(call.status)))
    .sort((a, b) => timestamp(b.end_time || b.started_at) - timestamp(a.end_time || a.started_at))
}

export function timedObservedCalls(session: AgentSession | null): Measurement[] {
  if (!session || session.agent !== 'codex'
    || !['otel', 'merged', 'proxy', 'otel_trace'].includes(session.source)
    || /^(subscription-test:|proxy-unattributed:|unattributed:|trace:)/.test(session.id)) return []
  return (session.trace_calls || []).filter(call => call.source === 'otel_trace'
    && call.timing_source === 'codex_trace_observed'
    && requestSpeed(call) != null
    && timestamp(call.started_at) > 0
    && timestamp(call.end_time) >= timestamp(call.started_at))
    .sort((a, b) => timestamp(b.end_time) - timestamp(a.end_time))
}

export function requestSpeed(call: Measurement | undefined): number | null {
  const duration = requestDuration(call)
  if (!call || call.status !== 'success'
    || requestOutputTokens(call) == null || duration == null || duration <= 0
    || typeof call.avg_tps !== 'number' || call.avg_tps < 0) return null
  return Number.isFinite(call.avg_tps) ? call.avg_tps : null
}

export function requestDuration(call: Measurement | undefined): number | null {
  const duration = call?.duration_ms
  return call && isObservedCall(call) && typeof duration === 'number'
    && Number.isFinite(duration) && duration >= 0 ? duration : null
}

export function requestOutputTokens(call: Measurement | undefined): number | null {
  const tokens = call?.output_tokens
  return call && isObservedCall(call) && typeof tokens === 'number'
    && Number.isInteger(tokens) && tokens >= 0 ? tokens : null
}

export function requestSpeedMissingLabel(call: Measurement | undefined): string {
  const duration = requestDuration(call)
  return duration == null || duration <= 0 ? '缺少计时' : '未提供'
}

export function requestSpeedUnavailableReason(call: Measurement | undefined): string | null {
  if (requestSpeed(call) != null) return null
  if (call?.speed_unavailable_reason?.trim()) return call.speed_unavailable_reason
  if (!call || !isObservedCall(call)) return '本机调用的测量数据不完整。'
  if (call.status !== 'success') return '调用未成功完成，无法计算请求平均速度。'
  const duration = requestDuration(call)
  if (duration == null || duration <= 0) return '缺少完整请求计时；首响应时间不能作为请求总耗时。'
  if (requestOutputTokens(call) == null) return '未提供输出 token 用量，无法计算请求平均速度。'
  return '未提供可用的请求平均速度。'
}

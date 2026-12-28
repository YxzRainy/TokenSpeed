import { requestDuration, requestOutputTokens, requestSpeed, timestamp } from './codexMetrics.ts'
import { reasoningEffortLabel } from './conversationMetrics.ts'
import { modelName } from './modelName.ts'
import type { ChartPoint } from './trend.ts'
import type { AgentSession, Measurement, WorkBuddyState } from './types'

export { localAgent } from './localAgentMetrics.ts'
export type { LocalAgent } from './localAgentMetrics.ts'

export function realWorkBuddySessions(sessions: AgentSession[]): AgentSession[] {
  return sessions.filter(session => session.agent === 'workbuddy' && session.source === 'workbuddy_local'
    && !/^(subscription-test:|proxy-unattributed:|unattributed:|trace:|demo-)/.test(session.id))
    .sort((a, b) => timestamp(b.last_seen) - timestamp(a.last_seen))
}

export function selectedWorkBuddySession(sessions: AgentSession[], pinned = ''): AgentSession | null {
  const observed = realWorkBuddySessions(sessions)
  return observed.find(session => session.id === pinned) || observed[0] || null
}

export function workbuddyCalls(session: AgentSession | null): Measurement[] {
  if (!session || realWorkBuddySessions([session]).length === 0) return []
  return (session.calls || []).filter(call => call.source === 'workbuddy_local'
    && call.transport !== 'cli_buffered'
    && !call.model?.startsWith('tokenspeed-demo')
    && !call.connection_id?.startsWith('demo-'))
    .sort((a, b) => timestamp(b.end_time || b.started_at) - timestamp(a.end_time || a.started_at))
}

export function workbuddyRequestDuration(call: Measurement | undefined): number | null {
  if (!call || call.source !== 'workbuddy_local' || call.timing_source !== 'workbuddy_local'
    || call.duration_scope !== 'request' || timestamp(call.started_at) <= 0
    || timestamp(call.end_time) < timestamp(call.started_at)) return null
  return requestDuration(call)
}

export function workbuddyRequestSpeed(call: Measurement | undefined): number | null {
  const duration = workbuddyRequestDuration(call)
  const tokens = requestOutputTokens(call)
  const speed = requestSpeed(call)
  if (duration == null || duration <= 0 || tokens == null || speed == null) return null
  const expected = tokens / (duration / 1000)
  return Math.abs(speed - expected) <= Math.max(0.01, expected * 0.001) ? speed : null
}

// A WorkBuddy task often consists of many calls in just one turn.
export function workbuddyCallTrend(calls: Measurement[]): ChartPoint[] {
  return calls.flatMap(call => {
    const value = workbuddyRequestSpeed(call)
    if (value == null) return []
    const time = timestamp(call.end_time)
    const label = new Date(time).toLocaleTimeString('zh-CN', { hour12: false })
    const effort = call.request_effort && `推理 ${reasoningEffortLabel(call)}`
    return [{ time, label, detail: [modelName(call.model), effort, label].filter(Boolean).join(' · '), value }]
  }).sort((a, b) => a.time - b.time).slice(-32)
}

export function workbuddySpeedMissingLabel(call: Measurement | undefined): string {
  return workbuddyRequestDuration(call) == null ? '缺少计时' : requestOutputTokens(call) == null ? '未提供用量' : '未提供'
}

export function workbuddyStatusLabel(info: WorkBuddyState | undefined, observing: boolean): string {
  if (!observing || info?.status === 'paused') return '已暂停观察'
  if (!info) return '正在检查本机'
  return { stopped: '未运行', unknown: '未确认', watching: '正在观察', waiting: '等待新活动', not_installed: '未检测到 WorkBuddy', unavailable: '暂不可采集', paused: '已暂停观察' }[info.status]
}

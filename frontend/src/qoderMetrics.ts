import { requestDuration, requestOutputTokens, requestSpeed, timestamp } from './codexMetrics.ts'
import type { AgentSession, ConversationSummary, Measurement, QoderState } from './types'

type ModelLabels = Record<string, string> | undefined

export function qoderModelName(model: string | undefined, labels: ModelLabels): string | undefined {
  if (!model || !labels || !Object.hasOwn(labels, model)) return model
  const label = labels[model]
  return typeof label === 'string' && label.trim() ? label : model
}

export function qoderDisplayCall(call: Measurement, labels: ModelLabels): Measurement {
  return { ...call, model: qoderModelName(call.model, labels) || call.model }
}

export function qoderDisplaySession(session: AgentSession, labels: ModelLabels): AgentSession {
  return { ...session, model: qoderModelName(session.model, labels), calls: session.calls.map(call => qoderDisplayCall(call, labels)) }
}

export function qoderDisplayConversation(conversation: ConversationSummary, labels: ModelLabels): ConversationSummary {
  return { ...conversation, models: conversation.models.map(model => qoderModelName(model, labels) || model), calls: conversation.calls.map(call => qoderDisplayCall(call, labels)) }
}

export function realQoderSessions(sessions: AgentSession[]): AgentSession[] {
  return sessions.filter(session => session.agent === 'qoder' && session.source === 'qoder_local'
    && !/^(subscription-test:|proxy-unattributed:|unattributed:|trace:|demo-)/.test(session.id))
    .sort((a, b) => timestamp(b.last_seen) - timestamp(a.last_seen))
}

export function selectedQoderSession(sessions: AgentSession[], pinned = ''): AgentSession | null {
  const observed = realQoderSessions(sessions)
  return observed.find(session => session.id === pinned) || observed[0] || null
}

export function qoderCalls(session: AgentSession | null): Measurement[] {
  if (!session || realQoderSessions([session]).length === 0) return []
  return (session.calls || []).filter(call => call.source === 'qoder_local'
    && call.transport !== 'cli_buffered'
    && !call.model?.startsWith('tokenspeed-demo')
    && !call.connection_id?.startsWith('demo-'))
    .sort((a, b) => timestamp(b.end_time || b.started_at) - timestamp(a.end_time || a.started_at))
}

export function qoderRequestDuration(call: Measurement | undefined): number | null {
  if (!call || call.source !== 'qoder_local' || call.timing_source !== 'qoder_local'
    || call.duration_scope !== 'request' || timestamp(call.started_at) <= 0
    || timestamp(call.end_time) < timestamp(call.started_at)) return null
  return requestDuration(call)
}

export function qoderRequestSpeed(call: Measurement | undefined): number | null {
  const duration = qoderRequestDuration(call)
  const tokens = requestOutputTokens(call)
  const speed = requestSpeed(call)
  if (duration == null || duration <= 0 || tokens == null || speed == null) return null
  const expected = tokens / (duration / 1000)
  return Math.abs(speed - expected) <= Math.max(0.01, expected * 0.001) ? speed : null
}

export function qoderSpeedMissingLabel(call: Measurement | undefined): string {
  return qoderRequestDuration(call) == null ? '缺少计时' : requestOutputTokens(call) == null ? '未提供用量' : '未提供'
}

export function qoderStatusLabel(info: QoderState | undefined, observing: boolean): string {
  if (!observing || info?.status === 'paused') return '已暂停观察'
  if (!info) return '正在检查本机'
  return { stopped: '未运行', unknown: '未确认', watching: '正在观察', waiting: '等待新活动', not_installed: '未检测到 Qoder CN', unavailable: '暂不可采集', paused: '已暂停观察' }[info.status]
}

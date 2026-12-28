import { requestDuration, requestOutputTokens, requestSpeed, timestamp } from './codexMetrics.ts'
import { conversationsForSession } from './conversationMetrics.ts'
import type { AgentState, AgentSession, ConversationSummary, Measurement, WorkBuddyState } from './types'

export const localAgentNames = {
  codex: 'ChatGPT', workbuddy: 'WorkBuddy', qoder: 'Qoder CN',
  cursor: 'Grok Build', opencode: 'OpenCode 2', zcode: 'ZCode', kimi: 'Kimi',
  minimax: 'MiniMax Code', claude: 'Claude',
  deepseek: 'DeepSeek Harness', lmstudio: 'LM Studio',
  antigravity: 'Antigravity',
} as const
export type LocalAgent = keyof typeof localAgentNames
export const localAgents = Object.keys(localAgentNames) as LocalAgent[]
export type NativeLocalAgent = Exclude<LocalAgent, 'codex'>

export function localAgent(value: string | null): LocalAgent {
  return localAgents.includes(value as LocalAgent) ? value as LocalAgent : 'codex'
}

export function sessionStorageKey(agent: LocalAgent): string {
  return `tokenspeed.${agent}.session`
}

export function nativeSessions(agent: NativeLocalAgent, sessions: AgentSession[]): AgentSession[] {
  return sessions.filter(session => session.agent === agent && session.source === `${agent}_local`
    && !/^(subscription-test:|proxy-unattributed:|unattributed:|trace:|demo-)/.test(session.id))
    .sort((a, b) => timestamp(b.last_seen) - timestamp(a.last_seen))
}

export function selectedNativeSession(agent: NativeLocalAgent, sessions: AgentSession[], pinned = ''): AgentSession | null {
  const observed = nativeSessions(agent, sessions)
  const selected = observed.find(session => session.id === pinned)
  if (selected) return selected
  if (agent === 'claude') {
    const measured = observed.find(session => session.capabilities?.includes('用量'))
    if (measured) return measured
  }
  return observed[0] || null
}

export function nativeCalls(agent: NativeLocalAgent, session: AgentSession | null): Measurement[] {
  if (!session || !nativeSessions(agent, [session]).length) return []
  return (session.calls || []).filter(call => call.source === `${agent}_local`
    && call.transport !== 'cli_buffered' && !call.model?.startsWith('tokenspeed-demo')
    && !call.connection_id?.startsWith('demo-'))
    .sort((a, b) => timestamp(b.end_time || b.started_at) - timestamp(a.end_time || a.started_at))
}

export function nativeConversations(agent: NativeLocalAgent, conversations: ConversationSummary[] | undefined, session: AgentSession | null): ConversationSummary[] {
  if (!session || !nativeSessions(agent, [session]).length) return []
  return conversationsForSession(conversations, session).filter(item => item.source === `${agent}_local`)
}

export function isNativeSource(source?: string) {
  return localAgents.some(agent => agent !== 'codex' && source === agent + '_local')
}

export function nativeRequestDuration(call: Measurement | undefined): number | null {
  if (!call || !isNativeSource(call.source)
    || call.timing_source !== call.source || call.duration_scope !== 'request') return null
  if (call.source === 'lmstudio_local' && timestamp(call.end_time) > 0) return requestDuration(call)
  if (timestamp(call.started_at) <= 0 || timestamp(call.end_time) < timestamp(call.started_at)) return null
  return requestDuration(call)
}

export function nativeRequestSpeed(call: Measurement | undefined): number | null {
  const duration = nativeRequestDuration(call)
  const tokens = requestOutputTokens(call)
  const speed = requestSpeed(call)
  if (duration == null || duration <= 0 || tokens == null || speed == null) return null
  const expected = tokens / (duration / 1000)
  return Math.abs(speed - expected) <= Math.max(0.01, expected * 0.001) ? speed : null
}

export function agentSource(state: AgentState, agent: LocalAgent) {
  return agent === 'codex' ? state.diagnostics?.codex_conversations as WorkBuddyState | undefined : state[agent]
}

export function listenerStatus(info: WorkBuddyState | undefined, observing: boolean, connected: boolean | null) {
  if (connected === null) return '连接中'
  if (!connected) return '已断开'
  if (!observing || info?.status === 'paused') return '已暂停'
  if (info?.running === false || info?.status === 'stopped') return '未运行'
  if (info?.running !== true || info.status === 'unknown') return '未确认'
  if (info.status === 'unavailable') return '读取失败'
  if (info.status === 'waiting' || info.status === 'not_installed') return '待记录'
  if (info.status === 'watching' && info.usage_available === false) return '待用量'
  return info.status === 'watching' && info.listening === true ? '监听中' : '未监听'
}

export function sourceLabel(agent: LocalAgent, info?: WorkBuddyState) {
  if (agent === 'kimi') return 'Work 记录'
  return info?.read_mode === 'log' ? '本机日志' : '本机记录'
}

export function nativeDescription(agent: NativeLocalAgent, info?: WorkBuddyState): string {
  if (agent === 'claude') return '仅统计 Claude 的本地 Code 会话，普通聊天不计入。'
  if (agent === 'deepseek') return '按本机主会话的回合和步骤读取模型用量，只在起止记录匹配时计算耗时。'
  if (agent === 'lmstudio') return '每个会话只读取带时间的最近一轮。输出速度按所选响应的生成 token 数除以客户端报告的总生成耗时计算。'
  if (agent === 'antigravity') return '按主会话中的用户输入和模型响应步骤统计用量，同一步只计一次。记录没有完整调用计时。'
  if (agent === 'cursor') return 'Grok Build 的用量记录缺少请求标识。仅在模型和请求时间段都能唯一匹配时计入。'
  if (agent === 'kimi') return '按 Kimi 桌面版本机 Work 的模型调用逐步统计，输入含缓存。普通云端聊天不计入。'
  if (agent === 'minimax') return '读取本机主对话的用量和整轮耗时，不含后台子任务。单次响应没有独立计时。'
  if (agent === 'qoder') return info?.usage_available ? '从项目会话读取用量，按回合和请求标识关联日志。' : '等待项目会话提供真实用量，忽略日志中的占位零值。'
  if (agent === 'workbuddy') return '从本机日志读取已完成调用的用量和耗时，运行状态随客户端更新。'
  if (agent === 'opencode') return '按原生会话和用户轮次关联模型响应，输入包含缓存，输出包含推理。完整记录到达后显示本轮用量与耗时。'
  if (agent === 'zcode') return '按 ZCode 的会话、回合和模型调用统计，排除自动生成标题的请求。'
  return ''
}

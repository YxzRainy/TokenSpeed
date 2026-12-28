import { Disclosure } from './Disclosure'
import { useState } from 'react'
import type { ReactNode } from 'react'
import { ChevronDown } from 'lucide-react'
import { date } from './api'
import { modelName } from './modelName'
import { SessionMenu } from './ChoiceMenu'
import { CallRecordDisclosure, ConversationPanel } from './ConversationPanel'
import { ungroupedCalls } from './conversationMetrics'
import { localAgentNames, nativeCalls, nativeDescription, nativeSessions, selectedNativeSession, sessionStorageKey } from './localAgentMetrics'
import type { NativeLocalAgent } from './localAgentMetrics'
import type { AgentSession, AgentState } from './types'
import { OlderConversations, useSessionConversations, useSessionDetails } from './SessionConversationHistory'
import './codex-dashboard.css'

export type LocalDashboardProps = {
  state: AgentState
  header: (filters: ReactNode) => ReactNode
  emptyAction: ReactNode
  details: (session: AgentSession) => ReactNode
}

export function NativeAgentDashboard({ agent, state, header, emptyAction, details }: LocalDashboardProps & { agent: NativeLocalAgent }) {
  const storageKey = sessionStorageKey(agent)
  const [pinned, setPinned] = useState(() => { try { return localStorage.getItem(storageKey) || '' } catch { return '' } })
  const [showDetails, setShowDetails] = useState(false)
  const name = localAgentNames[agent]
  const sessions = nativeSessions(agent, state.sessions || [])
  const allSessions = agent === 'minimax' && !sessions.some(item => item.id === pinned)
  const session = useSessionDetails(allSessions ? null : selectedNativeSession(agent, sessions, pinned))
  const calls = nativeCalls(agent, session)
  const history = useSessionConversations(session, state.conversations, '', allSessions ? 'minimax' : undefined)
  const conversations = history.conversations
  const info = state[agent]
  const version = info?.version || session?.client_version
  const closed = info?.running === false || info?.status === 'unknown'
  const emptyMessage = history.pending ? '正在读取会话' : session ? '等待新对话'
    : closed ? nativeDescription(agent, info) : info?.message || `正在检查本机 ${name} 的对话记录。`
  const choose = (value: string) => {
    setPinned(value); setShowDetails(false)
    try { if (value) localStorage.setItem(storageKey, value); else localStorage.removeItem(storageKey) } catch { /* The choice still works without local storage. */ }
  }
  return <>
    {header(<SessionMenu agent={agent} follow={agent === 'minimax' ? '全部会话' : agent === 'claude' && sessions.some(item => item.capabilities?.includes('用量')) ? '最近有用量的会话' : undefined} value={pinned} onChoose={choose}
      sessions={sessions.map(item => ({ id: item.id, model: modelName(item.model) || name, hint: date(item.last_seen) }))} />)}
    {session && (agent === 'cursor' || agent === 'claude' || info?.usage_available === false) && <p className="activity-note">{agent === 'claude' && closed ? '正在显示本机历史。' : ''}{nativeDescription(agent, info)}</p>}
    <ConversationPanel older={<OlderConversations history={history} />} key={session?.id || `${agent}-empty`}
      recentSpeed={session?.id === pinned ? undefined : state.latest_speeds?.[agent]}
      conversations={conversations} model={calls[0]?.model || session?.model || `本机 ${name}`}
      version={version ? `${name} ${version}` : '本地监控'}
      empty={<div className="codex-waiting">
        <p>{emptyMessage}</p>
        {!history.pending && emptyAction}
      </div>} />
    <CallRecordDisclosure key={`${session?.id}-ungrouped`} title="未归组记录" calls={ungroupedCalls(calls, conversations)} hint="未关联到回合的响应。" />
    {session && <Disclosure className="codex-session-details" open={showDetails} onOpenChange={setShowDetails} lazy><summary>会话详情<ChevronDown size={16} /></summary>{details(session)}</Disclosure>}
  </>
}

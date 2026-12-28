import { Disclosure } from './Disclosure'
import { useState } from 'react'
import type { LocalDashboardProps } from './NativeAgentDashboard'
import { ChevronDown } from 'lucide-react'
import { date } from './api'
import { modelName } from './modelName'
import { SessionMenu } from './ChoiceMenu'
import { CallRecordDisclosure, ConversationPanel } from './ConversationPanel'
import { ungroupedCalls } from './conversationMetrics'
import { realQoderSessions, selectedQoderSession, qoderCalls, qoderDisplayCall, qoderDisplayConversation, qoderDisplaySession, qoderModelName } from './qoderMetrics'
import { OlderConversations, useSessionConversations, useSessionDetails } from './SessionConversationHistory'
import './codex-dashboard.css'

function savedSession() {
  try { return localStorage.getItem('tokenspeed.qoder.session') || '' } catch { return '' }
}

export function QoderDashboard({ state, header, emptyAction, details }: LocalDashboardProps) {
  const [pinned, setPinned] = useState(savedSession)
  const [showDetails, setShowDetails] = useState(false)
  const sessions = realQoderSessions(state.sessions || [])
  const session = useSessionDetails(selectedQoderSession(sessions, pinned))
  const calls = qoderCalls(session)
  const history = useSessionConversations(session, state.conversations)
  const info = state.qoder
  const labels = info?.model_labels
  const conversations = history.conversations.map(conversation => qoderDisplayConversation(conversation, labels))
  const recent = session?.id === pinned ? undefined : state.latest_speeds?.qoder
  const remainingCalls = ungroupedCalls(calls, history.conversations).map(call => qoderDisplayCall(call, labels))
  const version = info?.version || session?.client_version
  const choose = (value: string) => {
    setPinned(value); setShowDetails(false)
    try { if (value) localStorage.setItem('tokenspeed.qoder.session', value); else localStorage.removeItem('tokenspeed.qoder.session') } catch { /* Keep the current choice when storage is unavailable. */ }
  }
  return <>
    {header(<SessionMenu agent="qoder" value={pinned} onChoose={choose}
      sessions={sessions.map(item => ({ id: item.id, model: modelName(qoderModelName(item.model, labels)) || 'Qoder CN', hint: date(item.last_seen) }))} />)}
    {session && info?.usage_available === false && !conversations.some(turn => turn.total_tokens != null) && <p className="activity-note">已读取会话，等待可核对的 Token 用量</p>}
    <ConversationPanel older={<OlderConversations history={history} />} key={session?.id || 'qoder-empty'}
      recentSpeed={recent && qoderDisplayConversation(recent, labels)}
      conversations={conversations} model={qoderModelName(calls[0]?.model || session?.model, labels) || '本机 Qoder CN'}
      version={version ? `Qoder CN ${version}` : '本地监控'}
      empty={<div className="codex-waiting">
        <p>{session ? '等待新对话' : info?.message || '正在检查本机 Qoder CN 的调用记录。'}</p>
        {emptyAction}
      </div>} />
    <CallRecordDisclosure key={`${session?.id}-ungrouped`} title="未归组记录" calls={remainingCalls} hint="缺少可靠关联标识的单次响应。" />
    {session && <Disclosure className="codex-session-details" open={showDetails} onOpenChange={setShowDetails} lazy><summary>会话详情<ChevronDown size={16} /></summary>{details(qoderDisplaySession(session, labels))}</Disclosure>}
  </>
}

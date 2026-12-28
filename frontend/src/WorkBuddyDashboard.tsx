import { Disclosure } from './Disclosure'
import { useState } from 'react'
import type { LocalDashboardProps } from './NativeAgentDashboard'
import { ChevronDown } from 'lucide-react'
import { date } from './api'
import { modelName } from './modelName'
import { SessionMenu } from './ChoiceMenu'
import { CallRecordDisclosure, ConversationPanel } from './ConversationPanel'
import { reasoningEffortLabel, ungroupedCalls } from './conversationMetrics'
import { realWorkBuddySessions, selectedWorkBuddySession, workbuddyCalls } from './workbuddyMetrics'
import { OlderConversations, useSessionConversations, useSessionDetails } from './SessionConversationHistory'
import './codex-dashboard.css'

function savedSession() {
  try { return new URLSearchParams(window.location.search).get('follow') === 'active' ? '' : localStorage.getItem('tokenspeed.workbuddy.session') || '' } catch { return '' }
}

export function WorkBuddyDashboard({ state, header, emptyAction, details }: LocalDashboardProps) {
  const [pinned, setPinned] = useState(savedSession)
  const [showDetails, setShowDetails] = useState(false)
  const sessions = realWorkBuddySessions(state.sessions || [])
  const active = state.workbuddy?.active_sessions || []
  const activeSession = active.map(item => sessions.find(session => session.id === item.session_id)).find(Boolean)
  const session = useSessionDetails(pinned ? selectedWorkBuddySession(sessions, pinned) : activeSession || selectedWorkBuddySession(sessions))
  const currentActivity = active.find(item => item.session_id === session?.id)
  const calls = workbuddyCalls(session)
  const history = useSessionConversations(session, state.conversations)
  const conversations = history.conversations
  const waitingForCall = currentActivity?.turn_id && !conversations.some(turn => turn.root_turn_id === currentActivity.turn_id)
  const remainingCalls = ungroupedCalls(calls, conversations)
  const info = state.workbuddy
  const version = info?.version || session?.client_version
  const choose = (value: string) => {
    setPinned(value); setShowDetails(false)
    try { if (value) localStorage.setItem('tokenspeed.workbuddy.session', value); else localStorage.removeItem('tokenspeed.workbuddy.session') } catch { /* Keep the current choice when storage is unavailable. */ }
  }
  return <>
    {header(<SessionMenu agent="workbuddy" value={pinned} onChoose={choose}
      sessions={sessions.map(item => ({ id: item.id, model: modelName(item.model) || 'WorkBuddy', hint: date(item.last_seen) }))} />)}
    {currentActivity ? <p className="activity-note" role="status">{[
      currentActivity.state === 'planning' ? '正在思考' : '执行中',
      modelName(currentActivity.model),
      currentActivity.request_effort && `推理 ${reasoningEffortLabel(currentActivity)}`,
      date(currentActivity.request_effort_at || currentActivity.last_seen),
      waitingForCall && '等待本轮首次调用完成',
    ].filter(Boolean).join(' · ')}</p>
      : active.length > 0 && <button className="text-button" onClick={() => choose('')}>跟随运行中的会话</button>}
    <ConversationPanel older={<OlderConversations history={history} />} key={session?.id || 'workbuddy-empty'}
      recentSpeed={session?.id === pinned ? undefined : state.latest_speeds?.workbuddy}
      conversations={conversations} activeTurnId={currentActivity?.turn_id}
      model={calls[0]?.model || session?.model || '本机 WorkBuddy'} version={version ? `WorkBuddy ${version}` : '本地监控'}
      empty={<div className="codex-waiting">
        <p>{currentActivity ? '调用结束后会显示输出量和速度' : session ? '等待新对话' : info?.message || '正在检查本机 WorkBuddy 的可采集记录。'}</p>
        {emptyAction}
      </div>} />
    <CallRecordDisclosure key={`${session?.id}-ungrouped`} title="未归组记录" calls={remainingCalls} hint="缺少可靠关联标识的单次响应。" />
    {session && <Disclosure className="codex-session-details" open={showDetails} onOpenChange={setShowDetails} lazy><summary>会话详情<ChevronDown size={16} /></summary>{details(session)}</Disclosure>}
  </>
}

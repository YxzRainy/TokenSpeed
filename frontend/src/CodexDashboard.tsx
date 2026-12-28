import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { ChartPie, FileText, MoveUpRight, Zap } from 'lucide-react'
import { date, fmt } from './api'
import { CallRecordDisclosure, ConversationPanel } from './ConversationPanel'
import { ModalFrame, Overlay } from './ModalFrame'
import { ChoiceMenu, SessionMenu } from './ChoiceMenu'
import { modelName } from './modelName'
import { agentSource, localAgentNames } from './localAgentMetrics'
import { SpeedOverview } from './SpeedOverview'
import { cachePercent, compactCount } from './trend'
import { observedCalls, realCodexSessions, selectedCodexSession, timedObservedCalls } from './codexMetrics'
import { codexDashboardTurns, mergeConversationPages, primaryModels, serviceTier, tierLabels, ungroupedCalls, visibleLiveTurns } from './conversationMetrics'
import { tierSpeedView } from './codexSpeed'
import { useLegacyCodexModels } from './legacyCodexModels'
import type { AgentSession, AgentState, CloudEstimate, CodexTierFilter } from './types'
import { OlderConversations, useSessionConversations, useSessionDetails } from './SessionConversationHistory'
import './codex-dashboard.css'

const clientName = localAgentNames.codex
const startConversation = `在 ${clientName} 中开始一次本地编程对话`

function savedSession() {
  try { return localStorage.getItem('tokenspeed.codex.session') || '' } catch { return '' }
}

function estimatedText(row?: CloudEstimate) {
  if (!row) return '未导入'
  if (!row.messages && !row.commands) return '无可读回复'
  return `${fmt(row.assistant + row.commands, 0)} tokens${row.truncated ? ' · 部分' : ''}`
}

function ModelCoverage({ state, model, session }: { state: AgentState; model: string; session: string }) {
  const [open, setOpen] = useState(false)
  const local = state.codex_model_sessions?.filter(row => row.model === model && (!session || row.session_id === session)) ?? []
  const cloud = state.cloud_estimates
  const remote = session ? [] : cloud?.sessions.filter(row => row.model === model) ?? []
  if (!local.length && !remote.length) return null
  return <>
    <button className="coverage-action" aria-haspopup="dialog" aria-label="模型用量" title={`${modelName(model)} · 本机与云端用量`} onClick={() => setOpen(true)}>
      <ChartPie size={16} /><span>模型用量</span>
    </button>
    <Overlay>{open && <ModalFrame title={modelName(model)} className="usage-modal" onClose={() => setOpen(false)}>
    <div className="codex-today-body">
      {!!local.length && <>
        <h3>本机 · {local.length} 个会话 <span>{fmt(local.reduce((sum, row) => sum + row.total_tokens, 0), 0)} tokens</span></h3>
        <p>含进行中和混合回合的已记录用量。</p>
        <div className="codex-today-chats">{local.map(row => <div key={row.session_id}>
          <span title={row.session_id}>{date(row.last_seen)} · {state.codex_session_titles?.[row.session_id] || row.session_id.slice(0, 8)}</span>
          <span>{row.turn_count} 轮 · {row.response_count} 次响应</span>
          <span>{fmt(row.total_tokens, 0)} tokens</span>
        </div>)}</div>
      </>}
      {cloud && !!remote.length && <>
        <h3>云端 · {new Set(remote.map(row => row.session)).size} 个会话 <span>可见输出 {fmt(remote.reduce((sum, row) => sum + row.assistant + row.commands, 0), 0)} tokens</span></h3>
        <p>{date(cloud.as_of)} · {cloud.tokenizer} 仅估算回复和命令，不计入本机统计。</p>
        <div className="codex-today-chats">{remote.map(row => <div key={row.session + row.day}>
          <span>{row.day.slice(5)} · {row.label || row.session} · {row.turns} 轮{row.failed > 0 && `（${row.failed} 轮失败）`}</span>
          <span>回复 {fmt(row.assistant, 0)} · 命令 {fmt(row.commands, 0)}</span>
          <span>{estimatedText(row)}</span>
        </div>)}</div>
      </>}
    </div>
    </ModalFrame>}</Overlay>
  </>
}

function TodayUsage({ state, filtered, pinned }: { state: AgentState; filtered: boolean; pinned: boolean }) {
  const [expanded, setExpanded] = useState(false)
  const { codex_today: today, chatgpt_today: chats } = state
  if (!today) return null
  const estimates = new Map(state.cloud_estimates?.sessions.filter(row => row.day === today.date).map(row => [row.session, row]))
  const rate = cachePercent(today)
  return <>
    <button type="button" className="usage-overview" onClick={() => setExpanded(true)} aria-haspopup="dialog" aria-label={today.response_count ? '查看本机今日用量明细' : '查看今日 ChatGPT 会话更新'}>
      <span className="overview-head">
        <span className="overview-title"><strong>今日用量</strong>{(filtered || pinned) && <small>{pinned ? '全部会话' : '全部模型'}</small>}</span>
        <MoveUpRight size={17} className="usage-link" />
      </span>
      {today.response_count > 0 ? <>
        <span className="usage-value" title={fmt(today.total_tokens, 0) + ' tokens'}>{compactCount(today.total_tokens)} <small>tokens</small></span>
        <span className="usage-count">{fmt(today.turn_count, 0)} 轮 · {fmt(today.response_count, 0)} 次响应</span>
        <span className="usage-breakdown">
          <span title={fmt(today.input_tokens, 0)}>输入 <b>{compactCount(today.input_tokens)}</b></span>
          <span title={fmt(today.output_tokens, 0)}>输出 <b>{compactCount(today.output_tokens)}</b></span>
        </span>
        <span className="cache-label" title={`缓存命中 ${fmt(today.cache_read_tokens, 0)} / ${fmt(today.input_tokens, 0)} 输入 tokens`}>缓存命中率 <b>{rate == null ? '—' : fmt(rate) + '%'}</b></span>
      </> : <span className="usage-count">ChatGPT · {chats?.count} 个会话更新</span>}
    </button>
    <Overlay>{expanded && <ModalFrame title="今日用量" className="usage-modal" onClose={() => setExpanded(false)}>
    <div className="codex-today-body">
      <p>{today.date} · {today.response_count ? '本机全部模型 · 输入含缓存' : '暂无本机响应'}</p>
      {!!today.models.length && <div className="codex-today-table"><table aria-label="本机今日用量">
        <thead><tr><th>模型</th><th>响应</th><th>输入</th><th>其中缓存</th><th>输出</th><th>总 tokens</th></tr></thead>
        <tbody>{(today.models.length > 1 ? [...today.models, { ...today, model: '合计' }] : today.models).map((row, index) => <tr key={index}>
          <td>{modelName(row.model) || '未知模型'}</td><td data-label="响应">{fmt(row.response_count, 0)}</td>
          <td data-label="输入">{fmt(row.input_tokens, 0)}</td><td data-label="其中缓存">{fmt(row.cache_read_tokens, 0)}</td>
          <td data-label="输出">{fmt(row.output_tokens, 0)}</td><td data-label="总 tokens">{fmt(row.total_tokens, 0)}</td>
        </tr>)}</tbody>
      </table></div>}
      {!!today.missing_totals && <p>{today.missing_totals} 次响应缺少总用量，未计入总数。</p>}
      {chats && chats.count > 0 && <>
        <h3>ChatGPT 云端会话 <span>{chats.count} 个会话更新</span></h3>
        <p>{estimates.size ? `可见回复和命令文本估算，截至 ${date(state.cloud_estimates?.as_of)}` : '仅有会话更新记录'} · 不计入本机用量</p>
        <div className="codex-today-chats">{chats.sessions.map(chat => <div key={chat.id + chat.updated_at}>
          <span>{chat.work ? 'ChatGPT Work' : 'ChatGPT'} · {estimates.get(chat.id)?.label || chat.id}</span>
          <span>{estimatedText(estimates.get(chat.id))}</span>
          <time dateTime={chat.updated_at}>{date(chat.updated_at)}</time>
        </div>)}</div>
      </>}
    </div>
    </ModalFrame>}</Overlay>
  </>
}

export function CodexDashboard({ state, observing, header, setup, details }: { state: AgentState; observing: boolean; header: (filters: ReactNode) => ReactNode; setup: () => void; details: (session: AgentSession) => ReactNode }) {
  const [pinned, setPinned] = useState(savedSession)
  const [selectedModel, setSelectedModel] = useState(() => {
    try { return localStorage.getItem('tokenspeed.codex.model') || '' } catch { return '' }
  })
  const [tier, setTier] = useState<CodexTierFilter>(() => {
    try {
      const saved = localStorage.getItem('tokenspeed.codex.speed-tier')
      if (saved === 'all' || saved === 'fast' || saved === 'standard' || saved === 'ultrafast') return saved
      return localStorage.getItem('tokenspeed.codex.fast-only') === 'true' ? 'fast' : 'all'
    } catch { return 'all' }
  })
  const [showDetails, setShowDetails] = useState(false)
  const [now, setNow] = useState(Date.now)
  const ticking = observing && (state.codex_live === undefined || state.codex_live.length > 0)
  useEffect(() => {
    if (!ticking) return
    const timer = setInterval(() => { if (!document.hidden) setNow(Date.now()) }, 1000)
    return () => clearInterval(timer)
  }, [ticking])
  const roots = new Set((state.conversations || []).filter(item => item.agent === 'codex').map(item => item.session_id))
  const available = realCodexSessions(state.sessions || [])
  const sessions = roots.size || available.some(item => (item.turn_count || 0) > 0) ? available.filter(item => (item.turn_count || 0) > 0 || roots.has(item.id)) : available
  const legacy = useLegacyCodexModels(state)
  const models = state.codex_models ?? legacy?.models ?? []
  const modelOptions = new Map((state.codex_model_catalog ?? []).map(model => [model.id, model.label]))
  for (const { model } of state.cloud_estimates?.sessions ?? []) {
    if (model && !modelOptions.has(model)) modelOptions.set(model, model)
  }
  const observedModelIds = new Set(models.map(model => model.id))
  for (const { id } of models) {
    if (!modelOptions.has(id)) modelOptions.set(id, id)
  }
  const activeModel = models.find(model => model.id === selectedModel)
  const modelLabel = modelOptions.get(selectedModel)
  const modelId = modelLabel ? selectedModel : ''
  const pinnedSession = sessions.find(item => item.id === pinned) || null
  const historySession = modelId ? pinnedSession : selectedCodexSession(sessions, pinned)
  const legacyFilter = modelId && legacy
  const history = useSessionConversations(legacyFilter ? null : historySession, state.conversations, legacyFilter ? '' : modelId)
  const page = legacyFilter
    ? mergeConversationPages('codex', pinnedSession?.id || '', [], legacyFilter.conversations, modelId)
    : history.conversations
  const { conversations, live } = codexDashboardTurns(legacyFilter ? legacyFilter.conversations : state.conversations, page, historySession?.id || '', modelId, Math.max(now, Date.now()), state.codex_live)
  const session = useSessionDetails(modelId ? null : historySession) ?? (modelId ? sessions.find(item => item.id === conversations[0]?.session_id) ?? null : null)
  const nativeCalls = observedCalls(session)
  const traceCalls = timedObservedCalls(session)
  const remainingCalls = ungroupedCalls(nativeCalls, conversations)
  const clientVersion = session?.client_version || traceCalls[0]?.client_version
  const liveTurns = observing ? visibleLiveTurns(live, modelId) : []
  const [list, setList] = useState<'recent' | 'live' | null>(null)
  const showLive = list === null ? liveTurns.length > 1 : list === 'live'
  const filteredEmpty = !activeModel ? '等待首次调用' : history.pending ? '正在读取对话' : '暂无该模型的独立回合'
  const choose = (value: string) => {
    setPinned(value); setShowDetails(false)
    try { if (value) localStorage.setItem('tokenspeed.codex.session', value); else localStorage.removeItem('tokenspeed.codex.session') } catch { /* Selection remains usable when storage is unavailable. */ }
  }
  const chooseTier = (value: CodexTierFilter) => {
    setTier(value)
    try { localStorage.setItem('tokenspeed.codex.speed-tier', value) } catch { /* Use in-memory selection. */ }
  }
  const chooseModel = (value: string) => {
    setSelectedModel(value); setShowDetails(false)
    try { if (value) localStorage.setItem('tokenspeed.codex.model', value); else localStorage.removeItem('tokenspeed.codex.model') } catch { /* Keep the selected model for this visit. */ }
  }
  const showLiveTurn = (sessionId: string) => {
    const turn = liveTurns.find(item => item.session_id === sessionId)
    if (modelId && turn?.single_model !== modelId) chooseModel('')
    if (tier !== 'all' && turn && serviceTier(turn) !== tier) chooseTier('all')
    choose(sessionId)
    setList('recent')
  }
  const tiers: CodexTierFilter[] = ['all', 'standard', 'fast']
  if (tier === 'ultrafast' || state.codex_ultrafast?.token_window.turn_count
    || liveTurns.some(turn => serviceTier(turn) === 'ultrafast')) tiers.push('ultrafast')
  const { latest, turns } = tierSpeedView({
    tier, snapshot: tier !== 'all' ? state[`codex_${tier}`] : undefined,
    turns: legacyFilter ? legacyFilter.conversations : state.conversations ?? [],
    history: conversations, live: liveTurns, model: modelId, sessionId: pinnedSession?.id || '',
  })
  const emptySpeed = tier !== 'all'
    ? `${pinnedSession ? '此会话' : ''}暂无可测速的${tierLabels[tier]}档回合`
    : modelId ? filteredEmpty : session ? '等待新对话' : startConversation
  const modelFilter = modelOptions.size ? <ChoiceMenu
    className={`picker model-filter${modelId ? ' is-filtered' : ''}`}
    value={modelId} label="按模型筛选"
    options={[{ id: '', label: '全部模型' }, ...[...modelOptions].map(([id, label]) => ({
      id, label: modelName(label), hint: observedModelIds.has(id) ? undefined : '待实测',
    }))]} onChoose={id => { chooseModel(id); setList('recent') }} /> : null
  const sessionFilter = <SessionMenu agent="codex" value={pinnedSession?.id || ''}
    follow={modelId ? '全部会话' : '跟随最近活动'}
    sessions={sessions.map(item => ({ id: item.id, title: state.codex_session_titles?.[item.id], model: modelName(item.model) || clientName, hint: date(item.last_seen) }))}
    onChoose={id => { choose(id); setList('recent') }} />
  const showToday = state.codex_today && (state.codex_today.response_count > 0 || !!state.chatgpt_today?.count)
  const noRecords = !sessions.length && !conversations.length && !liveTurns.length && !latest
    && !state.codex_today?.response_count && !state.chatgpt_today?.count && !state.cloud_estimates?.sessions.length
  if (noRecords && !modelId) return <>
    {header(<>{modelFilter}{sessionFilter}</>)}
    <div className="overview-empty" role="status">
      <p>{!state.observing ? '已暂停观察' : agentSource(state, 'codex')?.running === false ? `启动 ${clientName} 后自动采集` : startConversation}</p>
      <button className="button" onClick={setup}>接入 {clientName}</button>
    </div>
  </>
  return <>
    {header(<>{modelFilter}{sessionFilter}</>)}
    <SpeedOverview filterKey={JSON.stringify([modelId, pinnedSession?.id])} latest={latest} turns={turns} tier={tier}
      model={modelLabel || (latest ? primaryModels(latest).join(' / ') || '主模型待确认' : nativeCalls[0]?.model || session?.model || `本机 ${clientName}`)}
      version={clientVersion ? `${clientName} ${clientVersion}` : '本机订阅'}
      side={showToday && <TodayUsage state={state} filtered={!!modelId} pinned={!!pinnedSession} />}
      tierControl={<div className="segmented-control tier-control" role="group" aria-label={`按 ${clientName} 客户端档位筛选速度`}>
        {tiers.map(value => <button key={value} type="button" aria-pressed={tier === value}
          className={tier === value ? 'selected' : ''}
          title={value === 'all' ? '全部档位，含混合和未知' : `仅统计客户端明确标记为${tierLabels[value]}档的回合`}
          onClick={() => chooseTier(value)}>
          {value === 'fast' && <Zap size={13} aria-hidden="true" fill="currentColor" />}
          {tierLabels[value]}
        </button>)}
      </div>}
      empty={<div className="codex-waiting"><p>{emptySpeed}</p>
        {tier === 'all' && !session && !modelId && <button className="text-button" onClick={setup}>接入 {clientName}</button>}</div>} />
    <ConversationPanel model={modelId} key={JSON.stringify([modelId, pinnedSession?.id])} conversations={conversations} historyEmpty={modelId ? filteredEmpty : undefined}
      sessionFilter={<div className="turn-filters">
        {modelId && <ModelCoverage state={state} model={modelId} session={pinnedSession?.id || ''} />}
        {!modelId && session && <button className="coverage-action" title="会话详情" aria-label="会话详情" aria-haspopup="dialog" onClick={() => setShowDetails(true)}>
          <FileText size={16} />
        </button>}
      </div>}
      live={{ turns: liveTurns, titles: state.codex_session_titles, pinned: !!pinnedSession, select: showLiveTurn, active: showLive, switchTo: setList }}
      older={<OlderConversations history={history} />} />
    <Overlay>{!modelId && session && showDetails && <ModalFrame title="会话详情" className="sessions-modal" onClose={() => setShowDetails(false)}>
      <div className="modal-content">
        {details(session)}
        <CallRecordDisclosure key={session.id + '-ungrouped'} title="未归组记录" calls={remainingCalls} hint="缺少可靠对话边界的单次响应。" />
        <CallRecordDisclosure key={session.id + '-timing'} title="调用计时记录" calls={traceCalls} hint="独立计时观测，未与原生响应合并。" />
      </div>
    </ModalFrame>}</Overlay>
  </>
}

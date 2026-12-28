import { useContentMotion } from './useContentMotion'
import { useEffect, useState } from 'react'
import { Disclosure } from './Disclosure'
import type { ReactNode } from 'react'
import { ChevronDown, ChevronRight, Zap } from 'lucide-react'
import { api, date, fmt, statusLabels } from './api'
import { requestDuration, requestOutputTokens, requestSpeed, timestamp } from './codexMetrics'
import { conversationDuration, conversationReference, conversationSpeed, conversationSpeedLabel, conversationTimingLabel, conversationTokenBreakdown, latestLocalReading, primaryModels, reasoningEffortLabel, serviceTierLabel, tokenCount } from './conversationMetrics'
import { modelName } from './modelName'
import { isNativeSource, localAgentNames, nativeRequestDuration, nativeRequestSpeed } from './localAgentMetrics'
import type { ConversationSummary, Measurement } from './types'
import { durationText, speedHint, SpeedOverview } from './SpeedOverview'
import { compactCount } from './trend'

function clock(value: string | undefined) {
  return timestamp(value) ? new Date(value!).toLocaleTimeString('zh-CN', { hour12: false }) : '—'
}

function seconds(value: number | null) {
  return value != null ? fmt(value / 1000, 2) : '—'
}

function conversationStatus(conversation: ConversationSummary) {
  if (conversation.agent === 'codex' && conversation.status === 'running') return '进行中'
  if (conversation.agent === 'workbuddy' && conversation.status === 'incomplete')
    return conversation.usage_complete ? '调用已记录' : '用量不完整'
  if (conversation.agent !== 'codex' && conversation.status === 'incomplete' && conversation.usage_complete)
    return '调用已记录'
  if (conversation.agent !== 'codex' && conversation.status === 'incomplete' && !conversation.usage_complete)
    return conversation.input_tokens == null && conversation.output_tokens == null ? '用量未提供' : '用量不完整'
  return statusLabels[conversation.status] || conversation.status
}

export function CallRecords({ calls }: { calls: Measurement[] }) {
  const local = (call: Measurement) => isNativeSource(call.source)
  const hasUsage = calls.some(call => call.input_tokens != null || call.output_tokens != null)
  const hasTiming = calls.some(call => local(call) ? nativeRequestDuration(call) != null : requestDuration(call) != null)
  return <div className="table-scroll conversation-call-table"><table><thead><tr><th>响应</th>{hasUsage && <><th title="输入 token，包含其中的缓存命中">输入</th><th title="缓存命中是输入的一部分，不重复计入总 token">缓存</th><th>输出</th></>}{hasTiming && hasUsage && <th>输出 tok/s</th>}{hasTiming && <th>耗时</th>}</tr></thead><tbody>{calls.map((call, index) => {
    const duration = local(call) ? nativeRequestDuration(call) : requestDuration(call)
    const speed = local(call) ? nativeRequestSpeed(call) : requestSpeed(call)
    return <tr key={call.id}>
      <td><span className="conversation-response-name">{index + 1}{call.is_subagent && <span className="conversation-agent-tag">{call.model === 'codex-auto-review' ? '自动审批' : '子 Agent'}</span>}</span>
        {call.model && <span className="conversation-response-meta">{modelName(call.model)}</span>}
        {call.match_method === 'cursor_attempt_window' && <span className="conversation-response-meta" title="用量行没有请求 ID，仅统计同一请求窗口内唯一匹配模型的用量">按时段匹配{call.turn_ttft_ms != null && ` · 整轮首响应 ${seconds(call.turn_ttft_ms)} s`}</span>}
        {local(call) && (call.request_effort || call.ttft_ms != null) &&
          <span className="conversation-response-meta">{[
            call.request_effort && `推理 ${reasoningEffortLabel(call)}`,
            call.ttft_ms != null && `首个 token ${seconds(call.ttft_ms)} s`,
          ].filter(Boolean).join(' · ')}</span>}
        <span className="conversation-response-meta">{clock(call.end_time || call.started_at)} · {statusLabels[call.status] || call.status}</span></td>
      {hasUsage && <><td data-label="输入" className="mono">{fmt(tokenCount(call.input_tokens), 0)}</td><td data-label="缓存" className="mono">{fmt(tokenCount(call.cache_read_tokens), 0)}</td>
      <td data-label="输出" className="mono" title={tokenCount(call.reasoning_tokens) != null ? `含推理 ${fmt(call.reasoning_tokens, 0)} tokens` : undefined}>{fmt(requestOutputTokens(call), 0)}</td></>}
      {hasTiming && hasUsage && <td data-label="tok/s" className="mono" title={speed == null ? call.speed_unavailable_reason || '未提供完整请求计时或输出用量。' : '该响应输出 token ÷ 完整请求耗时'}>{speed != null ? fmt(speed) : <span className="codex-missing">未提供</span>}</td>}
      {hasTiming && <td data-label="耗时" className="mono">{duration != null ? <>{seconds(duration)} <small>s</small></> : <span className="codex-missing">未提供</span>}</td>}
    </tr>
  })}</tbody></table></div>
}

function useResponseDetails(turn: ConversationSummary) {
  const [detail, setDetail] = useState<ConversationSummary | null>(null)
  const [failed, setFailed] = useState(false)
  const deferred = turn.agent === 'codex' && !turn.calls.length && turn.call_count > 0
  useEffect(() => {
    if (!deferred) return
    const controller = new AbortController()
    const query = new URLSearchParams({ agent: 'codex', session_id: turn.session_id, turn_id: turn.id, limit: '1' })
    void api<{ conversations: ConversationSummary[] }>(`/api/agents/conversations?${query}`, { signal: controller.signal })
      .then(({ conversations }) => {
        if (controller.signal.aborted) return
        const item = conversations.find(row => row.id === turn.id)
        setDetail(item ?? null)
        setFailed(!item)
      }).catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [deferred, turn.id, turn.session_id, turn.call_count, turn.last_seen])
  return {
    calls: deferred ? detail?.calls ?? [] : turn.calls,
    empty: deferred ? failed ? '读取失败，请重新展开' : '正在读取调用明细…' : '暂无调用明细',
  }
}

function effortHint(turn: ConversationSummary) {
  if (turn.request_effort) {
    const at = turn.request_effort_at ? ` · ${clock(turn.request_effort_at)}` : ''
    return `最近一次主请求记录${at}`
  }
  return turn.reasoning_effort ? '仅有本轮设置，尚无主请求记录' : '未记录推理程度'
}

function tierHint(turn: ConversationSummary) {
  if (turn.service_tier_mixed) return '同一轮记录到多个客户端档位，仅计入「全部」'
  if (!serviceTierLabel(turn)) return '未记录明确的客户端档位，仅计入「全部」'
  const source = turn.service_tier_source ? `${turn.service_tier_source}.service_tier` : 'service_tier'
  const at = turn.service_tier_at ? ` · ${clock(turn.service_tier_at)}` : ''
  return `${source} = ${turn.service_tier}${at}，服务端实际档位未知`
}

function TurnEvidence({ turn }: { turn: ConversationSummary }) {
  if (turn.agent === 'workbuddy') return <div className="turn-evidence">
    <span title="WorkBuddy 发起该请求时记录的推理程度">最近一次响应的推理程度 <b>{reasoningEffortLabel(turn)}</b>
      {turn.request_effort_at && ` · ${clock(turn.request_effort_at)} 发起`}
    </span>
  </div>
  const mode = serviceTierLabel(turn)
  return <div className="turn-evidence" aria-label="主会话档位来源">
    <span title={effortHint(turn)}>主请求推理 <b>{turn.request_effort ? reasoningEffortLabel(turn) : '未记录'}</b>
      {turn.request_effort_at && ` · ${clock(turn.request_effort_at)}`}
      {turn.reasoning_effort && turn.reasoning_effort !== turn.request_effort && `（设置 ${turn.reasoning_effort}）`}
    </span>
    <span title={tierHint(turn)}>客户端档位 <b>{mode || '未记录'}</b>
      {mode && !turn.service_tier_mixed && `（${turn.service_tier}）`}
      {turn.service_tier_mixed ? ' · 仅计入「全部」' : turn.service_tier_at && ` · ${clock(turn.service_tier_at)}`}
    </span>
    {!!turn.auto_review_call_count && <span title="对需要授权的操作进行的自动检查，计入本轮响应次数">自动审批 {turn.auto_review_call_count} 次</span>}
  </div>
}

function TokenBreakdown({ turn, calls }: { turn: ConversationSummary; calls: Measurement[] }) {
  const usage = conversationTokenBreakdown(turn, calls)
  const label = turn.duration_scope === 'observed_calls' ? '已观测 tokens' : turn.usage_complete ? '总 tokens' : '已知 tokens'
  const rate = (value: number) => fmt(value, 2) + '%'
  return <div className="conversation-token-breakdown">
    <dl>
      <div><dt>{label}</dt><dd>{fmt(tokenCount(turn.total_tokens), 0)}</dd></div>
      <div><dt>输入</dt><dd>{fmt(usage.input, 0)}</dd></div>
      <div><dt>输出</dt><dd>{fmt(usage.output, 0)}</dd></div>
    </dl>
    {usage.cached != null && <dl>
      {usage.cacheHitRate != null && <div title="缓存命中的输入 tokens ÷ 全部输入 tokens"><dt>缓存命中率</dt><dd>{rate(usage.cacheHitRate)}</dd></div>}
      <div><dt>{usage.uncached == null ? '已知缓存命中' : '缓存命中'}</dt><dd>{fmt(usage.cached, 0)}</dd></div>
      {usage.uncached != null && <div><dt>未命中输入</dt><dd>{fmt(usage.uncached, 0)}</dd></div>}
    </dl>}
    {usage.reasoning != null && <dl>
      {usage.reasoningShare != null && <div title="推理 tokens ÷ 全部输出 tokens"><dt>推理占比</dt><dd>{rate(usage.reasoningShare)}</dd></div>}
      <div><dt>{usage.reasoningShare == null ? '已知推理' : '推理 tokens'}</dt><dd>{fmt(usage.reasoning, 0)}</dd></div>
    </dl>}
  </div>
}

function ConversationDetails({ conversation }: { conversation: ConversationSummary }) {
  const duration = conversationDuration(conversation)
  const { calls, empty } = useResponseDetails(conversation)
  const hasUsage = conversation.total_tokens != null || conversation.input_tokens != null || conversation.output_tokens != null
  return <div className="conversation-details">
    <div className="turn-reference">{date(conversation.started_at || conversation.observed_at || conversation.last_seen)} · {conversationReference(conversation)} · {conversationStatus(conversation)}
      {duration != null && <span>{conversationTimingLabel(conversation)} {seconds(duration)} s</span>}
    </div>
    {(conversation.agent === 'codex' || conversation.agent === 'workbuddy') && <TurnEvidence turn={conversation} />}
    {hasUsage && <TokenBreakdown turn={conversation} calls={calls} />}
    {!!conversation.call_count && <div className="conversation-detail-caption"><span>{conversation.call_count} 次响应{conversation.subagent_count > 0 ? ` · ${conversation.subagent_count} 个子 Agent` : ''}{hasUsage && !conversation.usage_complete ? ' · 部分用量' : ''}</span>{duration != null && <span>{conversation.duration_scope === 'observed_calls' ? '仅含调用时间' : '含工具与等待时间'}</span>}</div>}
    {calls.length ? conversation.calls.length ? <CallRecords calls={calls} />
      : <div className="turn-responses"><CallRecords calls={calls} /></div>
      : !!conversation.call_count && <p className="conversation-empty-calls" role="status">{empty}</p>}
  </div>
}

type LiveList = {
  turns: ConversationSummary[]
  titles?: Record<string, string>
  pinned?: boolean
  active: boolean
  select: (sessionId: string) => void
  switchTo: (list: 'recent' | 'live') => void
}

type RowProps = { turn: ConversationSummary; singleSession?: boolean; sessionTitle?: string }

function TurnCells({ turn, live, singleSession, sessionTitle }: RowProps & { live: boolean }) {
  const tps = conversationSpeed(turn)
  const value = tokenCount(live ? turn.output_tokens : turn.total_tokens)
  const time = live ? turn.last_seen : turn.started_at || turn.observed_at || turn.last_seen
  const duration = conversationDuration(turn)
  const codex = turn.agent === 'codex'
  const timingHint = duration == null ? undefined : codex
    ? `本轮已用 ${seconds(duration)} 秒，包含工具和等待时间`
    : `${conversationTimingLabel(turn)} · ${seconds(duration)} s`
  const tokenLabel = turn.duration_scope === 'observed_calls' ? '已观测' : turn.usage_complete ? '总计' : '已知'
  const reference = live ? `会话 ${turn.session_id.slice(0, 8)}` : conversationReference(turn)
  const name = primaryModels(turn).map(modelName).join(' / ') || (codex ? '主模型待确认' : turn.agent === 'minimax' ? localAgentNames.minimax : '未知模型')
  const status = conversationStatus(turn)
  const waiting = live && !turn.call_count
  const fast = codex && serviceTierLabel(turn) === 'Fast'
  const settingOnly = !turn.request_effort && !!turn.reasoning_effort
  const effort = codex && (turn.request_effort || turn.reasoning_effort) && (
    <span title={effortHint(turn)} className={settingOnly ? 'turn-setting' : undefined}>
      {settingOnly && <span className="sr-only">仅设置 </span>}{reasoningEffortLabel(turn)}
    </span>
  )
  const subtitle = [singleSession ? date(time) : sessionTitle ? name : reference, waiting && '等待首笔用量'].filter(Boolean).join(' · ')
  const tooltip = [sessionTitle, name, !codex && status, waiting && '等待首笔用量', `会话 ${turn.session_id}`, `回合 ${conversationReference(turn)}`]
  return <>
    <span className="turn-name" title={tooltip.filter(Boolean).join(' · ')}>
      <span>
        <strong>{singleSession ? name : sessionTitle || name}</strong>
        <small className="turn-subtitle">
          <span className="turn-context">{subtitle}</span>
          {!codex && turn.status !== 'completed' && <span className="turn-inline-state"> · {status}</span>}
          {effort && <span className="turn-compact-effort"><span className="sr-only">推理程度 </span>{effort}</span>}
          {fast && <span className="turn-mode" title={tierHint(turn)}>
            <Zap size={12} fill="currentColor" aria-hidden="true" />Fast
          </span>}
        </small>
      </span>
    </span>
    {codex && <span className="turn-effort">{effort || <span title={effortHint(turn)}>—</span>}</span>}
    {codex && !live && <span className="turn-state" data-status={turn.status}>{status}</span>}
    <time className="turn-time" dateTime={time} title={date(time)}>{live ? clock(time) : date(time)}</time>
    {!codex && <span className="turn-state">{status}</span>}
    <span className="turn-count" title={turn.auto_review_call_count ? `含 ${turn.auto_review_call_count} 次自动审批响应` : undefined}>{codex ? `${turn.call_count} 次` : turn.call_count || '—'}</span>
    <span className="turn-value" title={`${live ? '已知输出' : tokenLabel} ${fmt(value, 0)} tokens`}>
      {compactCount(value)}{!live && !turn.usage_complete && value != null && <sup title="部分用量">*</sup>}
      {codex && <small className="turn-compact-meta">{turn.call_count} 次响应</small>}
    </span>
    <span className="turn-duration" title={timingHint}>{durationText(duration, codex)}</span>
    <span className="turn-speed" title={`${conversationSpeedLabel(turn)} · ${speedHint(turn)}`}>
      <span className={tps == null ? 'muted' : 'speed-comparison'}>{fmt(tps)}</span>
      {codex && !live && <small className="turn-compact-meta" data-status={turn.status}>{status}</small>}
    </span>
  </>
}

function RecentRow({ turn, sessionTitle, singleSession, activity }: RowProps & { activity: boolean }) {
  const cells = <TurnCells turn={turn} sessionTitle={sessionTitle} live={false} singleSession={singleSession} />
  // Some local sources only provide the activity already shown in the row.
  const hasEvidence = turn.agent === 'workbuddy' || turn.agent === 'codex'
  if (activity && !hasEvidence && !turn.call_count && !turn.calls.length && turn.input_tokens == null) {
    return <div className="turn-grid">{cells}</div>
  }
  return <Disclosure className="conversation-row" lazy>
    <summary className="turn-grid">{cells}<ChevronDown className="conversation-chevron" size={16} /></summary>
    <ConversationDetails conversation={turn} />
  </Disclosure>
}

type ConversationPanelProps = {
  conversations: ConversationSummary[]
  activeTurnId?: string
  recentSpeed?: ConversationSummary
  model?: string
  version?: string
  empty?: ReactNode
  historyEmpty?: string
  older?: ReactNode
  sessionFilter?: ReactNode
  live?: LiveList
}

export function ConversationPanel({ conversations, activeTurnId, recentSpeed, model, version, empty, historyEmpty, sessionFilter, live, older }: ConversationPanelProps) {
  const active = live?.active
  const listMotion = useContentMotion<HTMLElement>(
    active ?? null, active ? 'translateX(6px)' : 'translateX(-6px)',
    ':scope > :is(.conversation-list,.turn-labels,.compact-empty)', !!live,
  )
  const [count, setCount] = useState(10)
  const rows = active ? live.turns : conversations.slice(0, count)
  const latest = live ? undefined : latestLocalReading(conversations, recentSpeed, activeTurnId)
  if (!live && !rows.length && empty && !latest) return <>
    <div className="overview-empty" role="status">{empty}</div>
    {older}
  </>
  const hasReading = conversationDuration(latest) != null || tokenCount(latest?.output_tokens) != null
  const hasUsage = !!live || conversations.some(turn => turn.total_tokens != null || turn.output_tokens != null)
  const hasTiming = conversations.some(turn => conversationDuration(turn) != null)
  const mode = hasUsage ? 'metrics' : hasTiming ? 'timed' : 'activity'
  // A session title identifies the group. Keep model and time visible on each turn.
  const singleSession = !!live && !active && !!rows.length && conversations.every(row => row.session_id === rows[0].session_id)
  const title = singleSession && !live?.pinned ? live?.titles?.[rows[0].session_id] : undefined
  return <>
    {!live && latest && hasReading && <SpeedOverview latest={latest} turns={conversations}
      waitingForTurn={!!activeTurnId && activeTurnId !== latest.root_turn_id}
      model={latest.models.join(' / ') || (latest.call_count ? '模型未记录' : model || '')}
      version={version || ''} empty={empty} />}
    <section ref={listMotion} className={`conversation-history view-${mode}${live ? ' codex-turns' : ''}${singleSession ? ' one-session' : ''}`} data-live={active} aria-label="按轮次汇总的对话">
      <div className="turn-toolbar">
        {live ? <div className="turn-tabs" role="group" aria-label="对话列表">
          <button aria-pressed={!active} onClick={() => live.switchTo('recent')}>最近对话</button>
          <button aria-pressed={active} title="查看当前模型筛选下所有进行中的会话" onClick={() => live.switchTo('live')}>进行中{!!live.turns.length && <span>{live.turns.length}</span>}</button>
        </div> : <h2>最近对话</h2>}
        {title && <span className="turn-session" title={title}>{title}</span>}
        {sessionFilter}
      </div>
      {rows.length ? <>
        <div className="turn-grid turn-labels">
          <span className="turn-name">{singleSession ? '模型' : live ? '会话' : '模型 / 回合'}</span>
          {live && <span className="turn-effort" title="最近一次主请求的推理程度。虚线表示仅有本轮设置。">推理程度</span>}
          {live && !active && <span className="turn-state">状态</span>}
          <span className="turn-time">{active ? '最近更新' : '开始时间'}</span>
          {!live && <span className="turn-state">状态</span>}
          <span className="turn-count" title={live ? '本轮已记录的模型响应次数，含子 Agent' : undefined}>响应次数</span>
          <span className="turn-value">{active ? '输出' : '总计'} <span>tokens</span></span>
          <span className="turn-duration" title={live ? '从本轮开始计时，包含工具和等待时间' : undefined}>{active ? '已用时间' : '耗时'}</span>
          <span className="turn-speed"><span className="speed-caption">速度 </span>tok/s</span>
        </div>
        <div className="conversation-list" aria-label={active ? `${localAgentNames.codex} 进行中的回合` : '最近对话'}>
          {rows.map(turn => active
            ? <button type="button" className="turn-grid codex-live-turn" key={turn.id} onClick={() => live.select(turn.session_id)} title="查看该会话的最近一轮">
                <TurnCells sessionTitle={live.titles?.[turn.session_id]} turn={turn} live />
                <ChevronRight className="conversation-chevron" size={16} />
              </button>
            : <RecentRow activity={mode === 'activity'} sessionTitle={live?.titles?.[turn.session_id]} key={turn.id} turn={turn} singleSession={singleSession} />)}
        </div>
      </> : <div className="compact-empty">{active ? '暂无进行中的会话' : historyEmpty || empty || '暂无对话'}</div>}
      {!active && count < conversations.length && <button type="button" className="more-turns" onClick={() => setCount(n => n + 10)}>更多对话 <ChevronDown size={14} /></button>}
    </section>
    {!active && count >= conversations.length && older}
  </>
}

export function CallRecordDisclosure({ title, calls, hint }: { title: string; calls: Measurement[]; hint?: string }) {
  if (!calls.length) return null
  return <Disclosure className="codex-session-details conversation-fallback" lazy><summary><span>{title}<small>{calls.length}</small></span><ChevronDown size={16} /></summary>
    {hint && <p className="conversation-record-hint">{hint}</p>}
    <div className="panel"><CallRecords calls={calls} /></div>
  </Disclosure>
}

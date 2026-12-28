import { useContentMotion } from './useContentMotion'
import { Disclosure } from './Disclosure'
import { useEffect, useId, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { Activity, Check, ChevronDown, Clipboard, CircleGauge, Ellipsis, HardDrive, MessagesSquare, ChevronRight, LoaderCircle, Search, Pause, Pencil, Play, Plug, PanelLeft, Trash2 } from 'lucide-react'
import { api, date, fmt, isCliBridge, ms, pct, post, protocolLabels, statusLabels } from './api'
import { modelName } from './modelName'
import './agent-sidebar.css'
import { ModalFrame, Overlay, SubmitFooter } from './ModalFrame'
import { CodexSpeedTest } from './CodexSpeedTest'
import { CodexDashboard } from './CodexDashboard'
import { WorkBuddyDashboard } from './WorkBuddyDashboard'
import { QoderDashboard } from './QoderDashboard'
import { NativeAgentDashboard } from './NativeAgentDashboard'
import { OlderConversations, useSessionConversations, useSessionDetails } from './SessionConversationHistory'
import { localAgent, localAgentNames, nativeDescription, localAgents, agentSource, listenerStatus, sourceLabel } from './localAgentMetrics'
import type { LocalAgent } from './localAgentMetrics'
import type { AgentSession, AgentState, ConversationSummary, Connection, Measurement, Protocol, Run, Setup } from './types'

type NoticeKind = 'error' | 'success' | 'info'
type Notify = (message: string, kind?: NoticeKind) => void
const errorMessage = (error: unknown) => error instanceof Error ? error.message : '操作失败，请重试。'

function Field({ label, id, children, wide = false }: { label: string; id: string; children: ReactNode; wide?: boolean }) {
  return <div className={`form-field ${wide ? 'wide' : ''}`}><label htmlFor={id}>{label}</label>{children}</div>
}

export function ConnectionModal({ connection, onClose, onSaved }: { connection: Connection | null; onClose: () => void; onSaved: (connection: Connection) => Promise<void> }) {
  const [form, setForm] = useState({ name: connection?.name || '', base_url: connection?.base_url || '', model: connection?.model || '', protocol: connection?.protocol || 'chat_completions' as Protocol, api_key: '', api_key_env: connection?.api_key_env || '', secret_storage: connection?.secret_storage || 'session', max_tokens_parameter: connection?.max_tokens_parameter || 'max_tokens', send_temperature: connection?.send_temperature ?? true })
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState('')
  const [catalog, setCatalog] = useState<{ id: string; name?: string }[]>([])
  const [discovering, setDiscovering] = useState(false)
  const [catalogMessage, setCatalogMessage] = useState('')
  const [catalogError, setCatalogError] = useState(false)
  const discoveryRef = useRef<AbortController | null>(null)
  const discoverySequence = useRef(0)
  const catalogId = useId()
  useEffect(() => {
    discoverySequence.current += 1
    discoveryRef.current?.abort()
    setCatalog([]); setCatalogMessage(''); setCatalogError(false); setDiscovering(false)
    return () => { discoverySequence.current += 1; discoveryRef.current?.abort() }
  }, [form.base_url, form.protocol, form.api_key, form.api_key_env, connection?.id])
  const discover = async () => {
    if (!form.base_url.trim()) { setCatalogMessage('请先填写 API 地址。'); setCatalogError(true); return }
    discoveryRef.current?.abort()
    const controller = new AbortController()
    discoveryRef.current = controller
    const sequence = ++discoverySequence.current
    setDiscovering(true); setCatalogMessage(''); setCatalogError(false)
    try {
      const result = await api<{ models: { id: string; name?: string }[]; count: number; truncated?: boolean }>('/api/models/discover', { method: 'POST', signal: controller.signal, body: JSON.stringify({ base_url: form.base_url.trim(), protocol: form.protocol, ...(form.api_key ? { api_key: form.api_key } : {}), ...(form.api_key_env ? { api_key_env: form.api_key_env } : {}), ...(connection ? { connection_id: connection.id } : {}) }) })
      if (controller.signal.aborted || sequence !== discoverySequence.current) return
      setCatalog(result.models)
      setCatalogMessage(result.models.length ? `已获取 ${result.models.length} 个模型${result.truncated ? '，列表已截取' : ''}` : '未获取到模型，请手动输入模型 ID。')
    } catch (error) {
      if (controller.signal.aborted || sequence !== discoverySequence.current) return
      setCatalog([]); setCatalogMessage(errorMessage(error)); setCatalogError(true)
    } finally {
      if (!controller.signal.aborted && sequence === discoverySequence.current) setDiscovering(false)
    }
  }
  const save = async (event: FormEvent) => {
    event.preventDefault()
    setSaving(true)
    setSaveError('')
    try {
      const { api_key, ...rest } = form
      const result = await api<Connection>(connection ? `/api/connections/${connection.id}` : '/api/connections', { method: connection ? 'PUT' : 'POST', body: JSON.stringify({ ...rest, ...(api_key ? { api_key } : {}) }) })
      await onSaved(result)
    } catch (error) { setSaveError(errorMessage(error)) } finally { setSaving(false) }
  }
  return <ModalFrame title={connection ? '编辑渠道' : '添加渠道'} onClose={onClose} busy={saving}>
    <form onSubmit={event => void save(event)}>
      <div className="modal-content">
        <div className="form-grid">
          <Field label="名称" id="connection-name"><input id="connection-name" required value={form.name} maxLength={80} onChange={event => setForm({ ...form, name: event.target.value })} /></Field>
          <Field label="协议" id="connection-protocol"><select id="connection-protocol" value={form.protocol} onChange={event => setForm({ ...form, protocol: event.target.value as Protocol })}><option value="chat_completions">Chat Completions</option><option value="responses">Responses</option><option value="anthropic">Anthropic</option></select></Field>
          <Field label="API 地址" id="connection-url" wide><input id="connection-url" required type="url" placeholder="https://api.example.com/v1" value={form.base_url} onChange={event => setForm({ ...form, base_url: event.target.value })} /></Field>
          <Field label="API Key" id="connection-key" wide><input id="connection-key" type="password" autoComplete="new-password" placeholder={connection?.has_api_key ? '已保存，留空保留' : '可选'} value={form.api_key} onChange={event => setForm({ ...form, api_key: event.target.value })} /></Field>
          <Field label="模型" id="connection-model" wide>
            <div className="model-input-row"><input id="connection-model" required list={catalogId} value={form.model} autoComplete="off" placeholder="输入模型 ID" onChange={event => setForm({ ...form, model: event.target.value })} /><button type="button" className="button" aria-busy={discovering} disabled={discovering || saving || !form.base_url.trim()} onClick={() => void discover()}>{discovering && <LoaderCircle className="spin" size={15} />}<span>获取模型</span></button></div>
            <datalist id={catalogId}>{catalog.map(model => <option key={model.id} value={model.id}>{modelName(model.name || model.id)}</option>)}</datalist>
            {catalogMessage && <div className="model-feedback">
              <span className={catalogError ? 'red-text' : 'muted'} role={catalogError ? 'alert' : 'status'}>{catalogMessage}</span>
            </div>}
          </Field>
        </div>
        <Disclosure className="disclosure"><summary>更多选项 <ChevronDown size={16} /></summary><div className="form-grid"><Field label="密钥保存" id="connection-storage"><select id="connection-storage" value={form.secret_storage} onChange={event => setForm({ ...form, secret_storage: event.target.value as 'session' | 'keychain' })}><option value="session">当前会话</option><option value="keychain">系统钥匙串</option></select></Field><Field label="密钥环境变量" id="connection-env"><input id="connection-env" placeholder="OPENAI_API_KEY" value={form.api_key_env} onChange={event => setForm({ ...form, api_key_env: event.target.value })} pattern="[A-Za-z_][A-Za-z0-9_]*" /></Field>{form.protocol === 'chat_completions' && <Field label="输出上限参数" id="max-param" wide><select id="max-param" value={form.max_tokens_parameter} onChange={event => setForm({ ...form, max_tokens_parameter: event.target.value })}><option value="max_tokens">max_tokens</option><option value="max_completion_tokens">max_completion_tokens</option></select></Field>}<label className="checkbox-label wide"><input type="checkbox" checked={form.send_temperature} onChange={event => setForm({ ...form, send_temperature: event.target.checked })} />发送 temperature</label></div></Disclosure>
      </div>
      <SubmitFooter label="保存" busy={saving} error={saveError} onClose={onClose} />
    </form>
  </ModalFrame>
}

function Status({ status }: { status: string }) { return <span className={`status-tag status-${status}`}>{statusLabels[status] || status}</span> }

function ExportMenu({ run }: { run: Run }) {
  return <div className="export-links"><a href={`/api/runs/${run.id}/export?format=json`} download>JSON</a>{run.engine !== 'guidellm' && <a href={`/api/runs/${run.id}/export?format=csv`} download>CSV</a>}</div>
}

function measurementOrigin(item: Measurement) {
  return item.connection_name || item.source
}

function MeasurementTable({ measurements, sameOrigin }: { measurements: Measurement[]; sameOrigin: boolean }) {
  if (!measurements.length) return <p className="empty-state">暂无调用</p>
  const hasResponse = measurements.some(item => item.ttft_ms != null)
  const hasText = measurements.some(item => item.first_text_ms != null)
  const hasSpeed = measurements.some(item => item.avg_tps != null)
  const hasOutput = measurements.some(item => item.output_tokens != null)
  return <div className="table-scroll"><table className="detail-table">
    <thead><tr>
      <th>模型</th><th>状态</th>
      {hasSpeed && <th title="输出 token 数 ÷ 完整请求耗时，包含等待">请求平均</th>}
      {hasResponse && <th>首响应</th>}
      {hasText && <th>首正文</th>}
      <th>耗时</th>
      {hasOutput && <th>输出 tokens</th>}
    </tr></thead>
    <tbody>{measurements.map((item, index) => <tr key={item.id || index}>
      <td title={measurementOrigin(item)}>
        {modelName(item.model) || item.connection_name || '—'}
        {!sameOrigin && item.model && <span className="cell-subtext">{measurementOrigin(item)}</span>}
      </td>
      <td data-label="状态"><Status status={item.status} />{item.error && <span className="cell-error">{item.error}</span>}</td>
      {hasSpeed && <td data-label="请求平均">{item.avg_tps == null ? '—' : `${fmt(item.avg_tps)} tok/s`}</td>}
      {hasResponse && <td data-label="首响应">{ms(item.ttft_ms)}</td>}
      {hasText && <td data-label="首正文">{ms(item.first_text_ms)}</td>}
      <td data-label="耗时">{ms(item.duration_ms)}</td>
      {hasOutput && <td data-label="输出 tokens">{fmt(item.output_tokens, 0)}</td>}
    </tr>)}</tbody>
  </table></div>
}

export function AgentsPanel({ state, connected, issue, connections, onRefresh, notify }: { state: AgentState; connected: boolean | null; issue: string; connections: Connection[]; onRefresh: () => Promise<void>; notify: Notify }) {
  const [agent, setAgent] = useState<LocalAgent>(() => { try { return localAgent(new URLSearchParams(window.location.search).get('agent') || localStorage.getItem('tokenspeed.agent')) } catch { return 'codex' } })
  const detailMotion = useContentMotion(agent)
  const [drawer, setDrawer] = useState(false)
  useEffect(() => {
    if (!drawer) return
    const desktop = window.matchMedia('(min-width: 981px)')
    const dismiss = () => { if (desktop.matches) setDrawer(false) }
    desktop.addEventListener('change', dismiss)
    return () => desktop.removeEventListener('change', dismiss)
  }, [drawer])
  const [showSetup, setShowSetup] = useState(false)
  const [showDiagnostics, setShowDiagnostics] = useState(false)
  const [diagnostics, setDiagnostics] = useState<Record<string, unknown> | null>(null)
  const [busy, setBusy] = useState(false)
  const [expanded, setExpanded] = useState<string | null>(null)
  const [showTest, setShowTest] = useState(false)
  const [showOtherSessions, setShowOtherSessions] = useState(false)
  const tools = useRef<HTMLDetailsElement>(null)
  const openTool = (open: (value: boolean) => void) => {
    if (tools.current) {
      tools.current.open = false
      tools.current.querySelector('summary')?.focus({ preventScroll: true })
    }
    open(true)
  }
  const [checkingLocal, setCheckingLocal] = useState(false)
  const chooseAgent = (value: LocalAgent) => {
    setDrawer(false)
    if (agent === value) return
    window.scrollTo(0, 0)
    setAgent(value); setShowSetup(false); setShowTest(false)
    try { localStorage.setItem('tokenspeed.agent', value) } catch { /* The selection works without persistent storage. */ }
  }
  const retry = async () => {
    setBusy(true)
    try { await onRefresh() } finally { setBusy(false) }
  }
  const toggle = async () => { setBusy(true); try { await post('/api/agents/observation', { enabled: !state.observing }); await onRefresh() } catch (error) { notify(errorMessage(error)) } finally { setBusy(false) } }
  const diagnose = async () => {
    setShowDiagnostics(true)
    setDiagnostics(null)
    try { setDiagnostics(await api<Record<string, unknown>>('/api/agents/diagnostics')) }
    catch (error) { notify(errorMessage(error)) }
  }
  const localInfo = agent === 'codex' ? undefined : state[agent]
  const agentName = localAgentNames[agent]
  const canImport = connected && state.observing && !state.loading_history && agent !== 'codex' && localInfo?.running !== true
  const checkLocal = async () => {
    setCheckingLocal(true)
    try {
      if (canImport) {
        const result = await post<{ status: string; message: string; records: number }>(`/api/agents/${agent}/history`)
        if (result.status === 'unavailable') notify(result.message)
        else if (result.status === 'waiting' || result.status === 'not_installed') notify(result.message, 'info')
        else if (result.records) notify(`${agentName} 本机记录已更新`, 'success')
        else notify(`${agentName} 未发现新的本机记录`, 'info')
      }
      await onRefresh()
    } catch (error) { notify(errorMessage(error)) } finally { setCheckingLocal(false) }
  }
  const sessions = state.sessions || []
  const current = agentSource(state, agent)
  const statusOf = (id: LocalAgent) => {
    if (connected && issue) return '更新中'
    if (connected && state.loading_history && state.observing) return '载入中'
    return listenerStatus(agentSource(state, id), state.observing, connected)
  }
  const status = statusOf(agent)
  const watching = status === '监听中'
  const choices = localAgents.map(id => {
    const info = agentSource(state, id)
    const status = statusOf(id)
    return { id, label: localAgentNames[id], status, listening: status === '监听中',
      detail: info?.last_record_at ? `最新记录 ${date(info.last_record_at)}` : info?.message }
  }).sort((a, b) => Number(b.listening) - Number(a.listening))
  const count = choices.filter(item => item.listening).length
  const overview = !connected || !state.observing || state.loading_history || issue ? status : `${count} / ${choices.length} 监听中`
  const navigation = <>
    <nav className="client-list" aria-label="切换本机 Agent" onKeyDown={event => {
      const buttons = [...event.currentTarget.querySelectorAll('button')]
      const index = buttons.indexOf(event.target as HTMLButtonElement)
      const next = event.key === 'ArrowDown' ? index + 1 : event.key === 'ArrowUp' ? index - 1
        : event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : null
      if (next === null) return
      event.preventDefault()
      buttons[(next + buttons.length) % buttons.length].focus()
    }}>
      {choices.map(item => <button type="button" key={item.id} onClick={() => chooseAgent(item.id)}
        aria-current={agent === item.id ? 'page' : undefined} aria-label={`${item.label}，${item.status}`}
        title={[`${item.label} · ${item.status}`, item.detail].filter(Boolean).join(' · ')}>
        {item.label}
        {item.listening && <i className="status-dot on" aria-hidden="true" />}
      </button>)}
    </nav>
    {connected && <button type="button" className="observe-action" disabled={busy} onClick={() => void toggle()}>
      {busy ? <LoaderCircle className="spin" size={15} /> : state.observing ? <Pause size={14} fill="currentColor" /> : <Play size={14} fill="currentColor" />}
      {state.observing ? '暂停全部监听' : '恢复自动监听'}
    </button>}
  </>
  const hasLocalData = sessions.some(item => item.agent === agent && item.source === agent + '_local')
  const importHistory = canImport && <button type="button" className="text-button local-import" disabled={checkingLocal} aria-busy={checkingLocal} onClick={() => void checkLocal()}>
    {checkingLocal ? '读取中…' : '读取本机历史'}
  </button>
  const header = (filters?: ReactNode) => <>
    <div className="page-heading agent-heading">
      <div className="agent-ident">
        <button type="button" className="icon-button client-toggle" aria-label="显示本机 Agent" aria-haspopup="dialog" aria-expanded={drawer} onClick={() => setDrawer(true)}><PanelLeft size={20} /></button>
        <h1>{agentName}</h1>
        <button type="button" className="agent-status" aria-label={`${status}，连接诊断`} onClick={() => void diagnose()}
          title={current?.last_record_at ? `最新记录 ${date(current.last_record_at)} · 连接诊断` : '连接诊断'}>
          <span className={`status-dot ${watching ? 'on' : ''}`} /><span role="status">{status}</span>
        </button>
      </div>
      <div className="heading-actions">
        {hasLocalData && importHistory}
        {filters}
      </div>
      <details data-popover ref={tools} className="agent-tools">
        <summary aria-label="更多操作" title="更多操作"><Ellipsis size={19} /></summary>
        <div className="agent-choices">
          <button onClick={() => openTool(setShowSetup)}><Plug size={16} />接入 {agentName}</button>
          {agent === 'codex' && <button onClick={() => openTool(setShowTest)}><CircleGauge size={16} />单次订阅测速</button>}
          {!!sessions.length && <button onClick={() => openTool(setShowOtherSessions)}><MessagesSquare size={16} />全部 Agent 会话</button>}
        </div>
      </details>
    </div>
    {sessions.length > 0 && (state.loading_history || issue) && <p role="status" className="activity-note" aria-busy={!issue && state.loading_history}>
      {issue || (state.history_error ? '本机历史暂不可读，正在重试。' : '正在加载本机历史，暂时显示上次结果。')}
    </p>}
    {agent !== 'workbuddy' && connected && state.workbuddy?.listening && !!state.workbuddy.active_sessions?.length && <button className="text-button other-activity" onClick={() => chooseAgent('workbuddy')}><Activity size={16} />WorkBuddy · {state.workbuddy.active_sessions.length} 个会话运行中</button>}
  </>
  const dashboard = () => {
    if (!sessions.length && !issue && (connected === null || state.loading_history)) return <>
      {header()}
      <p className="activity-note" role="status" aria-busy={!state.history_error}>{state.history_error ? '本机历史暂不可读，正在重试。' : state.loading_history ? '正在加载会话历史…' : '连接本机服务…'}</p>
    </>
    if (issue && !sessions.length) return <>
      {header()}
      <div className="overview-empty" role="status">
        {issue}
        {connected === false && <span>在项目目录运行 <code>./start.sh --port {window.location.port || '8765'}</code></span>}
        <button className="button" disabled={busy} onClick={() => void retry()}>{busy ? '连接中…' : '重试'}</button>
      </div>
    </>
    const setup = () => setShowSetup(true)
    const details = (session: AgentSession) => <SessionDetail session={session} conversations={state.conversations} />
    if (agent === 'codex') return <CodexDashboard state={state} header={header} details={details} setup={setup} observing={watching} />
    const emptyAction = canImport && !hasLocalData ? importHistory : <button className="text-button" onClick={setup}>接入说明</button>
    const props = { state, header, details, emptyAction }
    if (agent === 'qoder') return <QoderDashboard {...props} />
    if (agent === 'workbuddy') return <WorkBuddyDashboard {...props} />
    return <NativeAgentDashboard {...props} key={agent} agent={agent} />
  }
  return <div className="agent-workspace">
    <aside className="client-sidebar">
      <div className="client-rail">
        <div className="client-caption"><strong>本机 Agent</strong><span>{overview}</span></div>
        {navigation}
      </div>
    </aside>
    <Overlay>{drawer && <ModalFrame title="本机 Agent" className="client-drawer" onClose={() => setDrawer(false)}>{navigation}</ModalFrame>}</Overlay>
    <div className="client-detail" ref={detailMotion}>
      {dashboard()}
    </div>
    <Overlay>{showOtherSessions && <ModalFrame title="全部 Agent 会话" className="sessions-modal" onClose={() => { setShowOtherSessions(false); setExpanded(null) }}>
      <div className="session-list">{sessions.map(session => <Disclosure className="session-item" key={session.id} lazy
        open={expanded === session.id} onOpenChange={open => setExpanded(open ? session.id : null)}>
        <summary className="session-summary">
          <span className="session-name">
            <strong>{localAgentNames[session.agent as LocalAgent] || (session.agent && session.agent !== 'unknown' ? session.agent : 'Agent')}</strong>
            <span className="cell-subtext">{session.id.startsWith('subscription-test:') ? '订阅测速' : session.id.startsWith('proxy-unattributed') ? '未关联会话' : session.id.slice(0, 18)}</span>
          </span>
          <span className="session-count">{session.source === session.agent + '_local' && !['codex', 'workbuddy', 'qoder'].includes(session.agent)
            ? `${session.turn_count ?? state.conversations?.filter(item => item.agent === session.agent && item.session_id === session.id).length ?? 0} 轮对话`
            : `${session.request_count || session.calls?.length || 0} 次调用`}</span>
          <span className="session-time">{date(session.last_seen)}</span><ChevronDown size={16} />
        </summary>
        <SessionDetail session={session} conversations={state.conversations} />
      </Disclosure>)}</div>
    </ModalFrame>}</Overlay>
    <Overlay>{showTest && <ModalFrame title={`${localAgentNames.codex} 订阅测速`} onClose={() => setShowTest(false)}>
      <CodexSpeedTest onRefresh={onRefresh} />
    </ModalFrame>}</Overlay>
    <Overlay>{showSetup && (agent === 'codex' ? <AgentSetup connections={connections} notify={notify} onClose={() => setShowSetup(false)} /> : <ModalFrame title={`${agentName} 本地监控`} onClose={() => setShowSetup(false)}><div className="modal-content workbuddy-setup"><p>{localInfo?.message || `自动检查本机 ${agentName} 的调用记录。`}</p><Disclosure className="disclosure"><summary>采集范围<ChevronDown size={16} /></summary>
      <p>{nativeDescription(agent, localInfo)}</p>
      <p>仅保存指标，不保存正文、工具输出或凭据。</p>{localInfo?.capabilities?.length ? <p>{localInfo.capabilities.join('、')}</p> : null}</Disclosure></div><div className="modal-footer"><button className="button" disabled={checkingLocal} aria-busy={checkingLocal} onClick={() => void checkLocal()}>{checkingLocal && <LoaderCircle className="spin" size={15} />}<span>检查本机</span></button><button className="button primary" onClick={() => setShowSetup(false)}>完成</button></div></ModalFrame>)}</Overlay>
    <Overlay>{showDiagnostics && <ModalFrame title={`${agentName} · 连接诊断`} onClose={() => setShowDiagnostics(false)}>
      <div className="modal-content">
        <ListenerDetails agent={agent} state={state} connected={connected} />
        {diagnostics && <Disclosure className="disclosure"><summary>技术详情<ChevronDown size={16} /></summary><Diagnostic value={diagnostics} /></Disclosure>}
      </div>
    </ModalFrame>}</Overlay>
  </div>
}

function ListenerDetails({ agent, state, connected }: { agent: LocalAgent; state: AgentState; connected: boolean | null }) {
  const info = agentSource(state, agent)
  const status = listenerStatus(info, state.observing, connected)
  const records = state.sessions.filter(item => item.agent === agent && item.source === agent + '_local')
  const turns = records.reduce((sum, item) => sum + (item.turn_count ?? 0), 0)
  const reason = !connected ? '本机服务未连接' : !state.observing ? '已暂停全部客户端'
    : info?.running === false ? '客户端已退出，可查看已保存的记录。'
    : info?.running !== true ? '无法确认客户端进程，请检查本机服务版本及进程访问权限。'
    : info?.status === 'not_installed' ? '尚未发现可读取的本机记录'
    : info?.status === 'unavailable' ? '记录不可读或格式不支持'
    : status === '监听中' ? '' : turns ? '只显示已保存的历史，尚未核实当前数据源' : '尚未读到有效记录'
  const description = agent === 'codex' ? '统计 ChatGPT 本地编程会话的用量和速度。普通云端聊天不计入本机用量。'
    : nativeDescription(agent, info)
  return <section className="listener-info">
    <div className="listener-summary">
      <HardDrive size={17} /><strong>{sourceLabel(agent, info)}</strong>
      <span className={`choice-status${status === '监听中' ? ' active' : ''}`}><i className={`status-dot${status === '监听中' ? ' on' : ''}`} />{status}</span>
    </div>
    {reason && <p className="listener-reason">{reason}</p>}
    <dl className="listener-data">
      <div><dt>上次检查</dt><dd>{info?.last_scan_at ? new Date(info.last_scan_at).toLocaleTimeString('zh-CN', { hour12: false }) : '—'}</dd></div>
      <div><dt>最新记录</dt><dd>{date(info?.last_record_at ?? undefined)}</dd></div>
      <div><dt>已存回合</dt><dd>{fmt(turns, 0)}</dd></div>
    </dl>
    {info?.read_mode === 'log' && <p>只能补读未清理的日志。</p>}
    <p>{description}</p>
  </section>
}

function AgentSetup({ connections, notify, onClose }: { connections: Connection[]; notify: Notify; onClose: () => void }) {
  const [agent, setAgent] = useState('codex')
  const [surface, setSurface] = useState('desktop')
  const [authMode, setAuthMode] = useState('subscription')
  const [connectionId, setConnectionId] = useState('')
  const [setup, setSetup] = useState<Setup | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [copied, setCopied] = useState(false)
  const fields = useContentMotion(authMode, 'translateY(-3px)', '.form-field.wide', true)
  const result = useContentMotion(loading, 'translateY(4px)', ':scope > .setup-result:not([inert])', true)
  useEffect(() => {
    const protocol = agent === 'codex' ? 'responses' : 'anthropic'
    setConnectionId(current => connections.some(connection => connection.id === current && connection.protocol === protocol) ? current : connections.find(connection => connection.protocol === protocol)?.id || connections[0]?.id || '')
  }, [connections, agent])
  useEffect(() => {
    let active = true
    if (authMode === 'api' && !connectionId) { setSetup(null); setLoading(false); setError(''); return }
    setLoading(true); setError('')
    const query = new URLSearchParams({ agent, surface, auth_mode: authMode, ...(connectionId ? { connection_id: connectionId } : {}) })
    void api<Setup>(`/api/agents/setup?${query}`).then(result => { if (active) setSetup(result) }).catch(cause => { if (active) { setSetup(null); setError(errorMessage(cause)) } }).finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [agent, surface, authMode, connectionId])
  const copy = async () => { if (!setup) return; try { await navigator.clipboard.writeText(setup.snippet); setCopied(true) } catch { notify('请选择配置文本手动复制。', 'info') } }
  useEffect(() => { setCopied(false) }, [setup?.snippet])
  useEffect(() => { if (!copied) return; const timer = setTimeout(() => setCopied(false), 2000); return () => clearTimeout(timer) }, [copied])
  return <ModalFrame title="接入 Agent" onClose={onClose} className="setup-panel">
    <div className="modal-content">
      <div className="segmented-control" role="group" aria-label="选择 Agent">
        <button aria-pressed={agent === 'codex'} className={agent === 'codex' ? 'selected' : ''} onClick={() => setAgent('codex')}>{localAgentNames.codex}</button>
        <button aria-pressed={agent === 'claude'} className={agent === 'claude' ? 'selected' : ''} onClick={() => setAgent('claude')}>{localAgentNames.claude}</button>
      </div>
      <div className="form-grid" ref={fields}>
        <Field label="使用入口" id="agent-surface">
          <select id="agent-surface" value={surface} onChange={event => setSurface(event.target.value)}>
            <option value="cli">终端 / 编辑器</option><option value="desktop">桌面应用</option>
          </select>
        </Field>
        <Field label="登录方式" id="agent-auth">
          <select id="agent-auth" value={authMode} onChange={event => setAuthMode(event.target.value)}>
            <option value="api">API Key</option><option value="subscription">官方订阅</option>
          </select>
        </Field>
        {authMode === 'api' && <Field label="渠道" id="agent-connection" wide>
          <select id="agent-connection" value={connectionId} onChange={event => setConnectionId(event.target.value)}>
            {!connections.length && <option value="">请先添加渠道</option>}
            {connections.map(connection => <option key={connection.id} value={connection.id}>{connection.name}</option>)}
          </select>
        </Field>}
      </div>
      {/* Retain the previous height while fetching, but prevent copying an outdated configuration. */}
      <div className="setup-content" aria-busy={loading} ref={result}>
        {loading && <p className="setup-loading" role="status"><LoaderCircle className="spin" size={16} />生成中</p>}
        {setup ? <div className="setup-result" inert={loading}>
          {setup.supported === false
            ? <p className="inline-error">{setup.instructions.join(' ')}</p>
            : <ol className="setup-instructions">{setup.instructions.map((instruction, index) => <li key={index}>{instruction}</li>)}</ol>}
          {setup.snippet && <div className="snippet-block">
            <div className="code-toolbar">
              <span>配置</span>
              <button className="text-button" onClick={() => void copy()}>
                {copied ? <Check size={16} /> : <Clipboard size={16} />}{copied ? '已复制' : '复制'}
              </button>
            </div>
            <pre tabIndex={0}>{setup.snippet}</pre>
          </div>}
          <Disclosure className="disclosure">
            <summary>采集范围 <ChevronDown size={16} /></summary>
            {setup.notes.map((note, index) => <p key={index}>{note}</p>)}
            {setup.capabilities.length > 0 && <p>{setup.capabilities.join('、')}</p>}
            <a href={setup.docs_url} target="_blank" rel="noreferrer">官方文档</a>
          </Disclosure>
        </div> : !loading && <p className={error ? 'inline-error' : 'muted'}>{error || '添加渠道或选择官方订阅。'}</p>}
      </div>
    </div>
  </ModalFrame>
}

function SessionDetail({ session: header, conversations }: { session: AgentSession; conversations?: ConversationSummary[] }) {
  const session = useSessionDetails(header) ?? header
  const nativeTurnOnly = session.source === session.agent + '_local' && session.agent !== 'codex' && !session.calls.length
  const history = useSessionConversations(nativeTurnOnly ? session : null, conversations)
  const turns = history.conversations
  if (session.details_pending) return <p role="status">正在读取会话详情…</p>
  const calls = session.calls || []
  const sharedOrigin = calls.length ? measurementOrigin(calls[0]) : undefined
  const sameOrigin = !!sharedOrigin && calls.every(item => measurementOrigin(item) === sharedOrigin)
  const name = localAgentNames[session.agent as LocalAgent] || session.agent
  const origin = sharedOrigin === session.agent + '_local' ? `本机 ${name}` : sharedOrigin
  return <div className="session-detail">
    <div className="session-meta">
      {sameOrigin && <span title={sharedOrigin}>{origin}</span>}
      {session.model && (!calls.length || calls.some(item => item.model !== session.model)) && <span>{modelName(session.model)}</span>}
      {session.client_version && <span>{session.client_version}</span>}
      {session.started_at && <time dateTime={session.started_at}>{date(session.started_at)}</time>}
    </div>
    {nativeTurnOnly ? <div className="turn-list"><p className="muted">当前会话暂未取得可核对的模型调用和 Token 用量。</p>{turns.map(turn => <div key={turn.id}><span title={turn.root_turn_id || turn.id}>{(turn.root_turn_id || turn.id).slice(-8)} · {date(turn.started_at || turn.observed_at || turn.last_seen)}</span><Status status={turn.status} /><strong className="mono">{ms(turn.duration_ms)}</strong></div>)}<OlderConversations history={history} /></div> : <MeasurementTable measurements={calls} sameOrigin={sameOrigin} />}
    {session.tools?.length > 0 && <Disclosure className="disclosure"><summary>工具时间线 <ChevronDown size={16} /></summary><ToolTimeline tools={session.tools} /></Disclosure>}
    {!nativeTurnOnly && !!session.turns?.length && <Disclosure className="disclosure"><summary>任务回合 <ChevronDown size={16} /></summary><div className="turn-list">{session.turns.map(turn => <div key={turn.id}><span>{turn.id.slice(0, 16)}</span><Status status={turn.status} /><strong className="mono">{ms(turn.duration_ms)}</strong></div>)}</div></Disclosure>}
  </div>
}

function toTimestamp(value: string | number | undefined): number | null {
  if (value === undefined) return null
  if (typeof value === 'number') return value > 1e15 ? value / 1e6 : value > 1e12 ? value : value * 1000
  const number = Number(value)
  if (Number.isFinite(number)) return toTimestamp(number)
  const time = new Date(value).getTime()
  return Number.isFinite(time) ? time : null
}

function ToolTimeline({ tools }: { tools: AgentSession['tools'] }) {
  const mapped = tools.map(tool => ({ ...tool, start: toTimestamp(tool.start_time), end: toTimestamp(tool.end_time) }))
  const starts = mapped.map(tool => tool.start).filter((start): start is number => start !== null)
  const origin = starts.length ? Math.min(...starts) : 0
  const finish = Math.max(origin + 1, ...mapped.map(tool => tool.end || (tool.start ?? origin) + (tool.duration_ms || 0)))
  return <div className="tool-timeline">{mapped.map(tool => <div className="timeline-entry" key={tool.id}><div className="timeline-row"><span title={tool.name}>{tool.name}</span><div className="timeline-track">{tool.start !== null && tool.duration_ms != null && <span style={{ left: `${(tool.start - origin) / (finish - origin) * 100}%`, width: `${Math.max(0.7, Math.min(100, tool.duration_ms / (finish - origin) * 100))}%` }} title={`${tool.name} · ${ms(tool.duration_ms)}`} />}</div><strong>{ms(tool.duration_ms)}</strong></div>{tool.phases && tool.phases.length > 0 && <div className="tool-phases">{tool.phases.map(phase => <span key={phase.id}>{phase.phase === 'tool.blocked_on_user' ? '等待确认' : '执行'} {ms(phase.duration_ms)}</span>)}</div>}</div>)}</div>
}

const diagnosticLabels: Record<string, string> = { observing: '观察', received_events: '事件', last_received: '上次接收', otlp_signals: '信号', otlp_formats: '格式', proxy_transport: '传输', message: '状态', limitations: '限制', clients: '客户端', sessions: '会话', supported: '支持', version: '版本', client_version: '版本', agent: 'Agent', capabilities: '能力' }
function Diagnostic({ value }: { value: Record<string, unknown> }) {
  return <dl className="diagnostic-list">{Object.entries(value).map(([key, item]) => <div key={key}><dt>{diagnosticLabels[key] || key}</dt><dd>{typeof item === 'boolean' ? item ? '是' : '否' : item && typeof item === 'object' ? <pre>{JSON.stringify(item, null, 2)}</pre> : String(item ?? '—')}</dd></div>)}</dl>
}

function runNames(run: Run) {
  const channels = [...new Set(run.connection_snapshots.map(item => item.name))]
  const models = [...new Set(run.connection_snapshots.map(item => modelName(item.model)))]
  const short = (names: string[]) => names.length > 1 ? `${names[0]} +${names.length - 1}` : names[0]
  return { channels: channels.join('、'), models: models.join(' / '), channelLabel: short(channels), modelLabel: short(models) }
}

export function HistoryPanel({ runs, onOpen }: { runs: Run[]; onOpen: (run: Run, row: HTMLButtonElement) => void }) {
  const [selected, setSelected] = useState<string[]>([])
  const [comparing, setComparing] = useState(false)
  const [comparisonOpen, setComparisonOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [limit, setLimit] = useState(10)
  const filtered = runs.filter(run => {
    const { channels, models } = runNames(run)
    return [channels, models, date(run.created_at), run.engine, statusLabels[run.status]]
      .some(text => text?.toLowerCase().includes(query.trim().toLowerCase()))
  })
  const selectedRuns = runs.filter(run => selected.includes(run.id))
  return <section className="run-history" aria-label="测速历史">
    <div className="list-toolbar">
      <h2>测速历史</h2>
      {runs.length > 5 && <label className="history-search">
        <Search size={15} />
        <input type="search" value={query} placeholder="搜索模型或渠道" aria-label="搜索测速历史"
          onChange={event => { setQuery(event.target.value); setLimit(10) }} />
      </label>}
      {runs.length > 1 && (comparing ? <>
        <button className="text-button" onClick={() => { setComparing(false); setSelected([]) }}>取消</button>
        <button className="button primary" disabled={selectedRuns.length < 2} onClick={() => setComparisonOpen(true)}>对比 ({selectedRuns.length})</button>
      </> : <button className="text-button" onClick={() => setComparing(true)}>对比</button>)}
    </div>
    {!filtered.length ? <div className="compact-empty">无匹配记录</div> : <>
      <div className="run-grid list-labels" aria-hidden="true">
        <span>模型 / 渠道</span><span>时间</span><span className="run-requests">成功 / 请求</span><span className="run-latency">首响应</span><span className="run-speed">速度 tok/s</span>
      </div>
      {filtered.slice(0, limit).map(run => {
        const { channels, models, channelLabel, modelLabel } = runNames(run)
        const { avg_tps, success, total, ttft_ms } = run.summary
        const checked = selected.includes(run.id)
        const standard = run.engine === 'native'
        return <button key={run.id} className="run-grid list-row" aria-pressed={comparing ? checked : undefined}
          onClick={event => comparing ? setSelected(current => checked ? current.filter(id => id !== run.id) : [...current, run.id]) : onOpen(run, event.currentTarget)}>
          <span className="run-name">
            {comparing && <span className="compare-check">{checked && <Check size={13} />}</span>}
            <span className="list-name"><strong title={models}>{modelLabel || channelLabel}</strong>
              <small title={channels}><span>{models && channelLabel}</span><time dateTime={run.created_at}>{date(run.created_at)}</time></small>
            </span>
          </span>
          <time dateTime={run.created_at}>{date(run.created_at)}</time>
          <span className="run-requests">{run.status === 'completed' && standard ? `${success} / ${total}` : <Status status={run.status} />}</span>
          <span className="run-latency">{standard ? ms(ttft_ms) : '—'}</span>
          <span className="run-speed">{!standard ? 'GuideLLM' : avg_tps == null ? <><span className="missing-speed">—</span><span className="mobile-status"><Status status={run.status} /></span></> :
            <span className="speed-comparison">{fmt(avg_tps)}</span>}</span>
          {!comparing && <ChevronRight className="conversation-chevron" size={16} />}
        </button>
      })}
      {filtered.length > limit && <button className="more-turns" onClick={() => setLimit(n => n + 10)}>更多记录<ChevronDown size={14} /></button>}
    </>}
    <Overlay>{comparisonOpen && <ModalFrame title="测速对比" className="sessions-modal" onClose={() => setComparisonOpen(false)}>
      <div className="modal-content">{['native', 'guidellm'].map(engine => <HistoryComparison key={engine} runs={selectedRuns.filter(run => run.engine === engine)} engine={engine} />)}</div>
    </ModalFrame>}</Overlay>
  </section>
}

function HistoryComparison({ runs, engine }: { runs: Run[]; engine: string }) {
  if (!runs.length) return null
  const advanced = engine === 'guidellm'
  return <div className="comparison-group">
    <h3>{advanced ? 'GuideLLM' : '标准测速'}</h3>
    <div className="table-scroll"><table className="detail-table">
      <thead><tr><th>模型 / 渠道</th><th>时间</th>
        {advanced ? <><th>成功渠道</th><th>状态</th><th>报告</th></>
          : <><th>速度 tok/s</th><th>首响应 P50</th><th>首响应 P95</th><th>成功率</th></>}
      </tr></thead>
      <tbody>{runs.map(run => {
        const { models, channels } = runNames(run)
        return <tr key={run.id}>
          <td>{models}<small className="cell-subtext">{channels}</small></td>
          <td data-label="时间">{date(run.created_at)}</td>
          {advanced ? <>
            <td data-label="成功渠道">{run.guidellm_reports?.filter(report => report.status === 'success').length || 0} / {run.connection_snapshots.length}</td>
            <td data-label="状态"><Status status={run.status} /></td>
            <td data-label="报告"><ExportMenu run={run} /></td>
          </> : <>
            <td data-label="速度 tok/s">{fmt(run.summary.avg_tps)}</td>
            <td data-label="首响应 P50">{ms(run.summary.p50_ttft_ms)}</td>
            <td data-label="首响应 P95">{ms(run.summary.p95_ttft_ms)}</td>
            <td data-label="成功率">{pct(run.summary.success_rate)}</td>
          </>}
        </tr>
      })}</tbody>
    </table></div>
  </div>
}

function closeRowMenu(button: HTMLButtonElement) {
  const menu = button.closest('details')
  if (menu) { menu.open = false; menu.querySelector('summary')?.focus({ preventScroll: true }) }
}

export function SettingsPanel({ connections, onEdit, onRefresh, onBenchmark, locked, notify }: {
  connections: Connection[]; onEdit: (connection: Connection) => void; onRefresh: () => Promise<void>
  onBenchmark: (connection: Connection) => void; locked: boolean; notify: Notify
}) {
  const [checking, setChecking] = useState<string | null>(null)
  type CheckResult = { ok: boolean; message: string; latency_ms?: number; capabilities?: { login_verified?: boolean } }
  const [checked, setChecked] = useState<Record<string, CheckResult>>({})
  useEffect(() => setChecked({}), [connections])
  const check = async (connection: Connection) => {
    const { id } = connection
    setChecking(id)
    try {
      const result = await post<CheckResult>(`/api/connections/${id}/check`)
      setChecked(current => ({ ...current, [id]: result }))
      if (!result.ok) notify(result.message)
      else if (isCliBridge(connection)) notify(result.message, 'success')
    } catch (error) {
      const message = errorMessage(error)
      setChecked(current => ({ ...current, [id]: { ok: false, message } }))
      notify(message)
    }
    finally { setChecking(null) }
  }
  const [deleting, setDeleting] = useState<Connection | null>(null)
  const [removing, setRemoving] = useState(false)
  const remove = async (id: string) => {
    setRemoving(true)
    try {
      await api(`/api/connections/${id}`, { method: 'DELETE' })
      await onRefresh()
      setDeleting(null)
      notify('渠道已删除', 'success')
    } catch (error) { notify(errorMessage(error)) } finally { setRemoving(false) }
  }
  const rows = (items: Connection[]) => items.map(connection => {
    const bridge = isCliBridge(connection)
    const name = <span className="list-name"><strong>{connection.name}</strong><small>{modelName(connection.model)}</small></span>
    const result = checked[connection.id]
    const checkLabel = bridge ? (result?.capabilities?.login_verified ? '已登录' : '客户端可用') : ms(result?.latency_ms)
    return <div className="connection-row list-row" key={connection.id}>
      {bridge ? name : <button className="edit-connection" aria-label={`编辑渠道 ${connection.name}`} onClick={() => onEdit(connection)}>
        {name}<Pencil size={14} />
      </button>}
      <span className="connection-endpoint" title={connection.base_url}>{connection.base_url}</span>
      <span className="connection-protocol">{protocolLabels[connection.protocol]}</span>
      <div className="connection-actions">
        <button className="text-button connection-check" title={result?.message || (bridge ? '检查本机客户端，不生成内容' : '检查模型列表')} aria-label={`检查连接 ${connection.name}`}
          disabled={checking !== null} aria-busy={checking === connection.id} onClick={() => void check(connection)}>
          {checking === connection.id ? <LoaderCircle className="spin" size={16} />
            : result ? <span className={result.ok ? 'check-ok' : 'red-text'}>{result.ok ? checkLabel : '重试'}</span> : '检查'}
        </button>
        <button className="text-button connection-benchmark" aria-label={`测速 ${connection.name}`}
          disabled={locked} title={locked ? '已有测速正在进行' : '在 API 测速中打开此渠道'}
          onClick={() => onBenchmark(connection)}>测速</button>
        <details data-popover className="row-menu">
          <summary className="icon-button" aria-label={`${connection.name} 更多操作`}><Ellipsis size={18} /></summary>
          <div className="agent-choices">
            {!bridge && <button onClick={event => { closeRowMenu(event.currentTarget); onEdit(connection) }}><Pencil size={15} />编辑渠道</button>}
            <button className="red-text" onClick={event => { closeRowMenu(event.currentTarget); setDeleting(connection) }}><Trash2 size={15} />删除渠道</button>
          </div>
        </details>
      </div>
    </div>
  })
  const actual = connections.filter(c => !c.is_demo)
  const demos = connections.filter(c => c.is_demo)
  return <>
    <section aria-label="模型渠道">
      {!!actual.length && <div className="connection-row list-labels"><span>名称 / 模型</span><span>地址</span><span>协议</span></div>}
      {rows(actual)}
      {!connections.length && <div className="compact-empty">暂无渠道</div>}
      {!!demos.length && <Disclosure className="demo-list">
        <summary>本地模拟 · {demos.length}<ChevronDown size={15} /></summary>
        {rows(demos)}
      </Disclosure>}
    </section>
    <Overlay>{deleting && <ModalFrame title="删除渠道？" className="delete-modal" onClose={() => setDeleting(null)} busy={removing}>
      <div className="modal-content"><p>{deleting.name}</p></div>
      <div className="modal-footer">
        <button className="button" disabled={removing} onClick={() => setDeleting(null)}>取消</button>
        <button className="button delete-button" disabled={removing} onClick={() => void remove(deleting.id)}>删除</button>
      </div>
    </ModalFrame>}</Overlay>
  </>
}

export function GuidellmReports({ run }: { run: Run }) {
  const reports = run.guidellm_reports || []
  if (!reports.length) return <div className="empty-state">{run.status === 'running' ? '正在压测…' : '暂无报告'}</div>
  return <div className="guidellm-reports">{reports.map((report, index) => <Disclosure className="disclosure guide-report" key={`${report.connection_id}-${index}`}><summary><strong>{modelName(report.model || run.connection_snapshots[index]?.model) || report.connection_name}<span className="cell-subtext">{report.connection_name}</span></strong>{(reports.length > 1 || report.status !== run.status) && <Status status={report.status} />}<ChevronDown size={16} /></summary>{report.error ? <p className="inline-error">{report.error}</p> : <pre tabIndex={0}>{JSON.stringify(report.report, null, 2)}</pre>}</Disclosure>)}</div>
}

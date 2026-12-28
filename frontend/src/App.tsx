import { afterMotion, reducedMotion, useContentMotion } from './useContentMotion'
import { Disclosure } from './Disclosure'
import { modelName } from './modelName'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ModalFrame, Overlay } from './ModalFrame'
import { usePageTransition } from './usePageTransition'
import { ArrowDownToLine, ArrowLeft, ChevronDown, LoaderCircle, Play, Plus, RefreshCw, Settings, SlidersHorizontal, Square, X } from 'lucide-react'
import { api, date, fmt, isCliBridge, LocalServiceUnavailable, ms, post, statusLabels } from './api'
import type { AgentState, Connection, Health, LivePoint, LiveRequest, Measurement, Preset, Run, TestTarget } from './types'
import { AgentsPanel, ConnectionModal, GuidellmReports, HistoryPanel, SettingsPanel } from './panels'
import { ModelPicker } from './ModelPicker'
import type { ModelSelection } from './ModelPicker'
import { MetricChart } from './MetricChart'
import { GatewayPanel } from './GatewayPanel'
import './gateway.css'

type Tab = 'benchmark' | 'agents' | 'gateway' | 'settings'
type Event = { type: string; run_id?: string; request_id?: string; connection_name?: string; transport?: string; model?: string; run?: Run; measurement?: Measurement; elapsed_ms?: number; text_chars?: number; reasoning_chars?: number; tool_chars?: number; char_rate?: number; text_delta?: string; message?: string }
type Notice = { message: string; kind: 'error' | 'success' | 'info' }
const nav: { id: Tab; label: string }[] = [
  { id: 'agents', label: 'Agent' },
  { id: 'benchmark', label: 'API 测速' },
]
const fallbackPresets: Preset[] = [{ id: 'chinese', name: '中文长文本', description: '', prompt: '' }, { id: 'code', name: '代码生成', description: '', prompt: '' }, { id: 'custom', name: '自定义', description: '', prompt: '' }]

const defaults = {
  preset: 'chinese', prompt: '', repetitions: 5, concurrency: 1, maxTokens: 1024,
  temperature: 0.2, timeout: 120, engine: 'native', duration: 30,
}
type TestOptions = typeof defaults
type OptionsDraft = TestOptions & { restored?: ModelSelection }

// Reconnecting the event stream only refreshes data. An already open tab
// can still be running a bundle that cannot render newly added fields.
async function hasPageUpdate() {
  const selector = 'script[type="module"][src^="/assets/"]'
  const current = document.querySelector(selector)?.getAttribute('src')
  if (!current) return false
  try {
    const response = await fetch('/index.html', { cache: 'no-store', signal: AbortSignal.timeout(3000) })
    if (!response.ok) return false
    const latest = new DOMParser().parseFromString(await response.text(), 'text/html')
    const source = latest.querySelector(selector)?.getAttribute('src')
    return !!source && source !== current
  } catch {
    return false
  }
}

const section = (tab: Tab) => tab === 'gateway' ? 'settings' : tab

export default function App() {
  const { page: tab, target, navigate: setTab, contentRef } = usePageTransition<Tab>('agents', section)
  const [health, setHealth] = useState<Health | null>(null)
  const [connections, setConnections] = useState<Connection[]>([])
  const [presets, setPresets] = useState<Preset[]>(fallbackPresets)
  const [runs, setRuns] = useState<Run[]>([])
  const [agents, setAgents] = useState<AgentState>({ observing: true, sessions: [] })
  const [agentsConnected, setAgentsConnected] = useState<boolean | null>(null)
  const [agentIssue, setAgentIssue] = useState('')
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [modelSelections, setModelSelections] = useState<ModelSelection>({})
  const [modelPickerOpen, setModelPickerOpen] = useState(false)
  const [activeRunId, setActiveRunId] = useState<string | null>(null)
  const [options, setOptions] = useState(defaults)
  const [draft, setDraft] = useState<OptionsDraft | null>(null)
  const { preset, prompt, repetitions, concurrency, maxTokens, temperature, timeout, engine, duration } = options
  const [showHistory, setShowHistory] = useState(true)
  const [starting, setStarting] = useState(false)
  const [loading, setLoading] = useState(true)
  const [notice, setNotice] = useState<Notice | null>(null)
  const [connectionModal, setConnectionModal] = useState<Connection | 'new' | null>(null)
  const [live, setLive] = useState<Record<string, LiveRequest>>({})
  const [latestRequest, setLatestRequest] = useState<string | null>(null)
  const [pinnedRequest, setPinnedRequest] = useState('')
  const [eventConnected, setEventConnected] = useState(false)
  const [visible, setVisible] = useState(() => typeof document === 'undefined' || !document.hidden)
  const [pageUpdate, setPageUpdate] = useState(false)
  const [engineProgress, setEngineProgress] = useState('')
  const previousTab = useRef<Tab>('agents')
  const historyRow = useRef<HTMLButtonElement | null>(null)
  const backToHistory = useRef<HTMLButtonElement>(null)
  const channelMenuRef = useRef<HTMLDetailsElement>(null)
  const initialSelection = useRef(false)
  const agentRequest = useRef<Promise<void> | null>(null)
  const agentRefreshQueued = useRef(false)
  const activeIdRef = useRef(activeRunId)
  activeIdRef.current = activeRunId

  const notify = useCallback((message: string, kind: Notice['kind'] = 'error') => setNotice({ message, kind }), [])
  const updateRun = useCallback((run: Run) => setRuns(current => [run, ...current.filter(r => r.id !== run.id)].sort((a, b) => b.created_at.localeCompare(a.created_at))), [])
  const loadAgents = useCallback(() => {
    agentRefreshQueued.current = true
    if (!agentRequest.current) {
      agentRequest.current = (async () => {
        while (agentRefreshQueued.current) {
          agentRefreshQueued.current = false
          try {
            const snapshot = await api<AgentState>('/api/agents?compact=true&progress=true', { signal: AbortSignal.timeout(30000) })
            setAgents(previous => snapshot.loading_history
              ? { ...previous, ...snapshot, sessions: previous.sessions } : snapshot)
            setAgentsConnected(true)
            setAgentIssue('')
          } catch (error) {
            const offline = error instanceof LocalServiceUnavailable
            if (offline) setAgentsConnected(false)
            setAgentIssue(offline ? error.message : error instanceof DOMException && error.name === 'TimeoutError'
              ? '读取本机记录耗时较长，正在自动重试。' : '本机记录暂时无法更新，正在自动重试。')
          }
        }
      })().finally(() => { agentRequest.current = null })
    }
    return agentRequest.current
  }, [])
  const refresh = useCallback(async () => {
    setLoading(true)
    void loadAgents()
    const results = await Promise.allSettled([api<Health>('/api/health'), api<Connection[]>('/api/connections'), api<Preset[]>('/api/presets'), api<Run[]>('/api/runs')])
    if (results[0].status === 'fulfilled') setHealth(results[0].value as Health)
    if (results[1].status === 'fulfilled') {
      const list = results[1].value as Connection[]
      setConnections(list)
      const chooseInitial = !initialSelection.current
      initialSelection.current = true
      const preferred = list.find(c => !isCliBridge(c) && !c.is_demo && !c.model.startsWith('tokenspeed-demo')) ?? list.find(isCliBridge)
      if (chooseInitial && preferred && isCliBridge(preferred)) setOptions({ ...defaults, repetitions: 1 })
      setSelectedIds(current => {
        const retained = current.filter(id => list.some(c => c.id === id))
        if (!chooseInitial || retained.length) return retained
        return preferred ? [preferred.id] : []
      })
    }
    if (results[2].status === 'fulfilled') setPresets(results[2].value as Preset[])
    if (results[3].status === 'fulfilled') {
      const list = results[3].value as Run[]
      setRuns(list)
      const inProgress = list.find(r => r.status === 'running')
      if (inProgress) { setActiveRunId(inProgress.id); setShowHistory(false) }
    }
    if (results[0].status === 'rejected') setHealth(null)
    setLoading(false)
  }, [loadAgents])

  useEffect(() => { void refresh() }, [refresh])
  useEffect(() => {
    const sync = () => setVisible(!document.hidden)
    const hide = () => setVisible(false)
    document.addEventListener('visibilitychange', sync)
    window.addEventListener('pagehide', hide)
    window.addEventListener('pageshow', sync)
    sync()
    return () => {
      document.removeEventListener('visibilitychange', sync)
      window.removeEventListener('pagehide', hide)
      window.removeEventListener('pageshow', sync)
    }
  }, [])
  const online = !!health && (eventConnected || (tab === 'agents' && agentsConnected === true))
  useEffect(() => {
    if (tab === 'agents' && visible && online) void hasPageUpdate().then(setPageUpdate)
  }, [tab, visible, online])

  const showUpdate = pageUpdate && tab === 'agents'
  async function refreshPage() {
    if (tab === 'agents' && (pageUpdate || await hasPageUpdate())) {
      window.location.reload()
      return
    }
    void refresh()
  }

  useEffect(() => {
    if (tab !== 'agents' || !visible) return
    const refreshVisible = () => {
      if (!document.hidden && !agentRequest.current) void loadAgents()
    }
    refreshVisible()
    const timer = window.setInterval(refreshVisible, agents.loading_history ? 1500 : 5000)
    return () => window.clearInterval(timer)
  }, [tab, visible, loadAgents, agents.loading_history])
  useEffect(() => { if (!notice) return; const timer = window.setTimeout(() => setNotice(null), 6500); return () => window.clearTimeout(timer) }, [notice])
  const hasRunningRun = runs.some(r => r.status === 'running')
  // Only a live benchmark needs its per-token events while the page is hidden.
  const needsEvents = visible || (tab === 'benchmark' && hasRunningRun)
  useEffect(() => {
    if (!needsEvents) {
      setEventConnected(false)
      return
    }
    let stream: EventSource
    let retryTimer: ReturnType<typeof setTimeout> | undefined
    let runRefreshTimer: ReturnType<typeof setTimeout> | null = null
    let agentRefreshTimer: ReturnType<typeof setTimeout> | null = null
    const onMessage = (message: MessageEvent<string>) => {
      let event: Event
      try { event = JSON.parse(message.data) as Event } catch { return }
      if (event.type === 'events.resync') { notify('已重新同步，曲线可能有缺口。', 'info'); void refresh(); return }
      if (event.type === 'engine.progress' && event.run_id === activeIdRef.current && event.message) setEngineProgress(event.message.slice(0, 200))
      if (event.type === 'run.updated' && event.run) updateRun(event.run)
      if (event.type.startsWith('request.') && event.run_id && event.run_id === activeIdRef.current) {
        const id = event.request_id || event.measurement?.id
        if (id && event.type === 'request.started' && event.transport !== 'cli_buffered') setLive(current => ({ ...current, [id]: { id, model: event.model, connection_name: event.connection_name, elapsed_ms: 0, text_chars: 0, reasoning_chars: 0, tool_chars: 0, char_rate: 0, preview: '', points: [] } }))
        if (id && event.type === 'request.progress') {
          setLatestRequest(id)
          setLive(current => {
            const previous = current[id] || { id, elapsed_ms: 0, text_chars: 0, reasoning_chars: 0, tool_chars: 0, char_rate: 0, preview: '', points: [] }
            const elapsed = event.elapsed_ms ?? previous.elapsed_ms
            const rate = event.char_rate ?? (elapsed > 0 ? (event.text_chars ?? previous.text_chars) / (elapsed / 1000) : 0)
            const point = { time: elapsed / 1000, rate }
            const points = [...previous.points, point].slice(-240)
            return { ...current, [id]: { ...previous, model: event.model || previous.model, connection_name: event.connection_name || previous.connection_name, elapsed_ms: elapsed, text_chars: event.text_chars ?? previous.text_chars, reasoning_chars: event.reasoning_chars ?? previous.reasoning_chars, tool_chars: event.tool_chars ?? previous.tool_chars, char_rate: rate, preview: (previous.preview + (event.text_delta || '')).slice(-12000), points } }
          })
        }
        if (event.type === 'request.completed' && event.run_id && !runRefreshTimer) {
          runRefreshTimer = setTimeout(() => { void api<Run>(`/api/runs/${event.run_id}`).then(updateRun).catch(() => {}); runRefreshTimer = null }, 200)
        }
      }
      if (event.type === 'agent.updated' && !document.hidden && !agentRefreshTimer) agentRefreshTimer = setTimeout(() => { void loadAgents(); agentRefreshTimer = null }, 80)
    }
    let reconnecting = false
    const subscribe = () => {
      stream = new EventSource('/api/events?foreground=true')
      stream.onmessage = onMessage
      stream.onopen = () => {
        setEventConnected(true)
        if (reconnecting) void refresh()
      }
      stream.onerror = () => {
        setEventConnected(false)
        reconnecting = true
        // A 204 leaves the page on normal polling. Only retry manually when
        // EventSource has stopped its own reconnection attempts.
        if (stream.readyState === EventSource.CLOSED) retryTimer = setTimeout(subscribe, 15000)
      }
    }
    subscribe()
    return () => {
      stream.close()
      clearTimeout(retryTimer)
      if (runRefreshTimer) clearTimeout(runRefreshTimer)
      if (agentRefreshTimer) clearTimeout(agentRefreshTimer)
    }
  }, [needsEvents, loadAgents, notify, refresh, updateRun])
  useEffect(() => {
    if (!hasRunningRun) return
    const interval = setInterval(() => { void api<Run[]>('/api/runs').then(setRuns).catch(() => {}) }, 2500)
    return () => clearInterval(interval)
  }, [hasRunningRun])

  const activeRun = runs.find(r => r.id === activeRunId) || null
  const running = activeRun?.status === 'running'
  const nativeRun = activeRun?.engine !== 'guidellm'
  const currentLive = live[pinnedRequest || latestRequest || ''] || null
  const selectedConnections = connections.filter(c => selectedIds.includes(c.id))
  const subscriptionCount = selectedConnections.filter(isCliBridge).length
  const draftConnections = draft?.restored ? connections.filter(c => draft.restored?.[c.id]) : selectedConnections
  const selectedTargets: TestTarget[] = selectedConnections.flatMap(c => (modelSelections[c.id] ?? [c.model]).map(model => ({ connection_id: c.id, model })))
  const configValid = Number.isInteger(repetitions) && repetitions >= 1 && repetitions <= 50 && Number.isInteger(concurrency) && concurrency >= 1 && concurrency <= 32 && Number.isInteger(maxTokens) && maxTokens >= 1 && maxTokens <= 32768 && Number.isFinite(temperature) && temperature >= 0 && temperature <= 2 && timeout >= 1 && timeout <= 1800 && (engine !== 'guidellm' || duration >= 10 && duration <= 600) && (preset !== 'custom' || prompt.trim().length > 0)
  useEffect(() => {
    // Keep only the closing menu in layout. Permanently visible absolute
    // panels would widen the viewport even with visibility: hidden.
    const keepMenuForExit = ({ target }: globalThis.Event) => {
      if (!(target instanceof HTMLDetailsElement) || !target.hasAttribute('data-popover')) return
      const panel = target.querySelector<HTMLElement>(':scope > div')
      if (!panel) return
      panel.inert = !target.open
      if (target.open) {
        target.dataset.present = ''
        return
      }
      afterMotion(panel, () => {
        if (!target.open) delete target.dataset.present
      })
    }
    const closeMenus = (event: EventTarget | null, restoreFocus = false) => {
      for (const menu of document.querySelectorAll<HTMLDetailsElement>('details[data-popover][open]')) {
        if (event instanceof Node && menu.contains(event)) continue
        menu.open = false
        if (restoreFocus) menu.querySelector('summary')?.focus()
      }
    }
    const dismiss = (event: PointerEvent | FocusEvent) => {
      // WebKit can focus the surrounding main on mousedown, before a menu
      // button receives its click. Outside pointer presses still dismiss it.
      if (event.type === 'focusin' && event.target === document.getElementById('main-content')) return
      closeMenus(event.target)
    }
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape' && !event.isComposing) closeMenus(null, true) }
    document.addEventListener('toggle', keepMenuForExit, true)
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('focusin', dismiss)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('toggle', keepMenuForExit, true)
      document.removeEventListener('pointerdown', dismiss)
      document.removeEventListener('focusin', dismiss)
      document.removeEventListener('keydown', escape)
    }
  }, [])
  const openBenchmark = (connection: Connection) => {
    setNotice(null)
    setSelectedIds([connection.id])
    setModelSelections(current => ({ ...current, [connection.id]: [connection.model] }))
    setOptions({ ...defaults, repetitions: 1 })
    setShowHistory(true)
    setTab('benchmark')
  }
  const toggleChannel = (connection: Connection) => {
    if (isCliBridge(connection) && !subscriptionCount) {
      setOptions(current => ({ ...current, engine: 'native', repetitions: 1, concurrency: 1 }))
    }
    setSelectedIds(current => current.includes(connection.id)
      ? current.filter(id => id !== connection.id) : [...current, connection.id])
  }
  const handleStart = async (overrides?: { ids: string[]; repetitions: number }) => {
    const ids = overrides?.ids ?? selectedIds
    if (!ids.length) return notify('请先选择至少一个测试渠道。', 'info')
    if (!overrides && (!selectedTargets.length || selectedTargets.length > 20)) return notify('请选择 1–20 个模型。', 'info')
    if (preset === 'custom' && !prompt.trim() && !overrides) return notify('请填写自定义提示词。', 'info')
    setStarting(true)
    try {
      const run = await post<Run>('/api/runs', { ...(overrides ? { connection_ids: ids } : { targets: selectedTargets }), preset: overrides ? 'chinese' : preset, ...(preset === 'custom' && !overrides ? { prompt } : {}), repetitions: overrides?.repetitions ?? repetitions, concurrency: overrides ? 1 : concurrency, max_tokens: overrides ? 256 : maxTokens, temperature: overrides ? 0.2 : temperature, timeout_seconds: overrides ? 120 : timeout, engine: overrides ? 'native' : engine, duration_seconds: duration })
      historyRow.current = null; updateRun(run); setShowHistory(false); setActiveRunId(run.id); setLive({}); setLatestRequest(null); setPinnedRequest(''); setEngineProgress(''); setTab('benchmark')
    } catch (error) { notify(errorMessage(error)) } finally { setStarting(false) }
  }
  const handleDemo = async () => {
    setStarting(true)
    try {
      const result = await post<{ connections: Connection[]; message: string }>('/api/demo')
      await refresh()
      const ids = result.connections.map(c => c.id)
      setSelectedIds(ids)
      setModelSelections({})
      setOptions({ ...defaults, repetitions: 1, maxTokens: 256 })
      initialSelection.current = true
      await handleStart({ ids, repetitions: 1 })
    } catch (error) { notify(errorMessage(error)) } finally { setStarting(false) }
  }
  const handleCancel = async () => {
    if (!activeRun) return
    try { updateRun(await post<Run>(`/api/runs/${activeRun.id}/cancel`)) } catch (error) { notify(errorMessage(error)) }
  }

  const selectedLabel = selectedConnections.length === 1 ? selectedConnections[0].name : selectedConnections.length ? `${selectedConnections.length} 个渠道` : '选择渠道'
  const restoreParameters = () => {
    if (!activeRun) return
    const snapshots = activeRun.connection_snapshots
    if (snapshots.some(c => !connections.some(saved => saved.id === c.id))) return notify('部分渠道已删除，请重新选择。', 'info')
    const models: ModelSelection = {}
    for (const c of snapshots) models[c.id] = [...new Set([...(models[c.id] || []), c.model])]
    const config = activeRun.config
    setDraft({
      restored: models, preset: String(config.preset), prompt: '', engine: activeRun.engine,
      repetitions: Number(config.repetitions), concurrency: Number(config.concurrency),
      maxTokens: Number(config.max_tokens), temperature: Number(config.temperature),
      timeout: Number(config.timeout_seconds), duration: Number(config.duration_seconds) || 30,
    })
  }

  const applyOptions = ({ restored, ...next }: OptionsDraft) => {
    if (restored) {
      setSelectedIds(Object.keys(restored))
      setModelSelections(restored)
    }
    setOptions(next)
    setDraft(null)
  }

  const openResult = (run: Run, row: HTMLButtonElement) => {
    historyRow.current = row
    requestAnimationFrame(() => backToHistory.current?.focus())
    if (run.id !== activeRunId) {
      setActiveRunId(run.id)
      setLive({}); setLatestRequest(null); setPinnedRequest(''); setEngineProgress('')
    }
    setShowHistory(false)
  }
  const configuring = section(tab) === 'settings'
  const openingSettings = section(target) === 'settings'
  const settingsBody = useContentMotion(configuring ? tab : null, tab === 'gateway' ? 'translateX(7px)' : 'translateX(-7px)')
  const benchmarkBody = useContentMotion(tab === 'benchmark' ? showHistory : null, showHistory ? 'translateX(-7px)' : 'translateX(7px)')
  const locked = starting || !!running
  const canStart = selectedTargets.length > 0 && selectedTargets.length <= 20 && configValid
    && (engine !== 'guidellm' || health?.guidellm.installed)
  return <div className="app-shell">
    <a className="skip-link" href="#main-content">跳到内容</a>
    <header className="app-header">
      <div className="header-content">
        <button className="brand" onClick={() => setTab('agents')} aria-label="TokenSpeed 首页"><svg viewBox="0 0 36 32" width="27" height="24" fill="currentColor" aria-hidden="true">
          <g transform="skewX(-18)">
            <rect x="9" y="17" width="7" height="13" rx="1.7" />
            <rect x="19" y="10" width="7" height="20" rx="1.7" />
            <rect x="29" y="2" width="7" height="28" rx="1.7" />
          </g>
        </svg>TokenSpeed</button>
        <nav className="primary-nav" aria-label="主导航">{nav.map(item => <button key={item.id} className={`nav-item ${target === item.id ? 'active' : ''}`} onClick={() => setTab(item.id)} aria-current={target === item.id ? 'page' : undefined}>{item.label}</button>)}</nav>
        <div className="header-actions">
          {(tab !== 'gateway' || !online) && <button className="icon-button header-status" disabled={loading} onClick={() => void refreshPage()}
            aria-label={showUpdate ? '加载新版页面' : '刷新连接状态'} title={showUpdate ? '加载新版页面' : online ? '本机在线 · 刷新' : '重新连接'}>
            {showUpdate ? <span className="header-update">加载新版</span> : !loading && !online && <span>重新连接</span>}
            <RefreshCw size={16} className={loading ? 'spin' : ''} />
          </button>}
          <button className="icon-button" aria-label="设置" title="设置" aria-current={openingSettings ? 'page' : undefined}
            onClick={() => {
              if (!openingSettings) previousTab.current = target
              setTab(openingSettings ? previousTab.current : 'settings')
            }}><Settings size={18} /></button>
        </div>
      </div>
    </header>
    <main className="page-main" id="main-content" tabIndex={-1} ref={contentRef} inert={tab !== target}>
      {tab === 'benchmark' && <div className="benchmark-page">
        <div className="page-heading">
          <h1>API 测速</h1>
          <div className="benchmark-actions">
            {!connections.length && (showHistory || !activeRun) && !running &&
              <button className="text-button" title="仅使用本地模拟渠道" disabled={locked} onClick={() => void handleDemo()}>本地演示</button>}
            {running ? <button className="primary-button stop-button" onClick={() => void handleCancel()}><Square size={13} fill="currentColor" />停止</button>
              : <button className="primary-button" disabled={starting || (selectedConnections.length > 0 && !canStart)}
                onClick={() => selectedConnections.length ? void handleStart() : setConnectionModal('new')}>
                {starting ? <LoaderCircle className="spin" size={16} /> : !selectedConnections.length ? <Plus size={15} /> : <Play size={13} fill="currentColor" />}
                {starting ? '启动中' : !selectedConnections.length ? '添加渠道' : '开始测速'}
              </button>}
          </div>
        </div>
        {!!connections.length && <div className="control-bar">
          <div className="test-field">
            <span>渠道</span>
            <details data-popover className="channel-menu" ref={channelMenuRef}>
              <summary className="channel-trigger" aria-label="选择测试渠道"><span>{selectedLabel}</span><ChevronDown size={15} /></summary>
              <div className="channel-popover">
                {connections.map(c => <label key={c.id} className={`channel-option ${selectedIds.includes(c.id) ? 'selected' : ''}`}>
                  <input type="checkbox" checked={selectedIds.includes(c.id)} disabled={locked} aria-label={`选择渠道 ${c.name}`}
                    onChange={() => toggleChannel(c)} />
                  <span><strong>{c.name}</strong><span className="channel-meta">{modelName(c.model)}</span></span>
                </label>)}
                {!locked && selectedConnections.length > 0 && <button className="text-button" onClick={() => {
                  if (channelMenuRef.current) { channelMenuRef.current.open = false; channelMenuRef.current.querySelector('summary')?.focus() }
                  setConnectionModal('new')
                }}><Plus size={16} />添加渠道</button>}
                {!locked && <button className="text-button" title="仅使用本地模拟渠道" onClick={() => {
                  if (channelMenuRef.current) channelMenuRef.current.open = false
                  void handleDemo()
                }}><Play size={14} />本地演示</button>}
              </div>
            </details>
          </div>
          <div className="test-field">
            <span>模型</span>
            <button className="model-picker-trigger" aria-label="选择模型" title={selectedTargets.map(target => modelName(target.model)).join('、')}
              disabled={locked || !selectedConnections.length} onClick={() => setModelPickerOpen(true)}>
              <span>{selectedTargets.length > 1 ? `${selectedTargets.length} 个模型` : modelName(selectedTargets[0]?.model) || '默认模型'}</span><ChevronDown size={15} />
            </button>
          </div>
          <label className="test-field">
            <span>测试内容</span>
            <span className="preset-wrapper"><select className="preset-control" aria-label="测试内容" value={preset} disabled={locked}
              onChange={e => { const next = { ...options, preset: e.target.value }; if (next.preset === 'custom') setDraft(next); else setOptions(next) }}>
              {presets.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select><ChevronDown size={15} /></span>
          </label>
          <div className="test-field">
            <span>测试选项</span>
            <button className="settings-button" title="测试选项" aria-label="测试选项" disabled={locked} onClick={() => setDraft(options)}>
              <span>{engine === 'native' ? `${repetitions} 次` : `${duration} 秒`} · 并发 {concurrency}</span><SlidersHorizontal size={15} />
            </button>
          </div>
        </div>}
        {subscriptionCount > 0 && !running && <p className="subscription-hint">
          开始测速将发送 {subscriptionCount * repetitions} 次订阅请求，消耗订阅额度。速度按输出 token 数和完整耗时计算。
        </p>}
        {selectedTargets.length > 20 && <p role="alert" className="inline-error">最多选择 20 个模型</p>}
        <div ref={benchmarkBody}>
          <div hidden={!showHistory && !!activeRun}>
            {!!runs.length && <HistoryPanel runs={runs} onOpen={openResult} />}
          </div>
          {!showHistory && activeRun && <>
            <div className="result-heading run-toolbar">
              <button className="text-button" ref={backToHistory} disabled={locked} onClick={() => {
                setShowHistory(true)
                requestAnimationFrame(() => historyRow.current?.focus())
              }}><ArrowLeft size={15} />测速历史</button>
              <span className="run-date">{date(activeRun.created_at)}</span>
              <div className="inline-actions">
                {!locked && <button className="text-button" onClick={restoreParameters}>载入参数</button>}
                <ExportMenu run={activeRun} />
              </div>
            </div>
            {nativeRun ? <RunOverview run={activeRun} live={live} current={currentLive}
              pinned={pinnedRequest} onSelect={setPinnedRequest} /> :
              <section className="benchmark-surface advanced-surface">
                <div className="result-heading">
                  <h2>GuideLLM</h2><span className="run-state">{statusLabels[activeRun.status]}</span>
                </div>
                {running && engineProgress && <p>{engineProgress}</p>}
                <GuidellmReports run={activeRun} />
              </section>}
            <section className="result-section benchmark-results" aria-label="测试明细">
              {nativeRun && !!activeRun.summary.completed && !!activeRun.summary.by_connection?.length && <ComparisonTable run={activeRun} />}
              {nativeRun && activeRun.summary.by_connection?.some(row => (row.known_speed_samples ?? row.success) > 1) && <Disclosure className="output-disclosure"><summary>稳定性<ChevronDown size={15} /></summary><StabilityTable run={activeRun} /></Disclosure>}
              {activeRun.error && <p className="inline-error" role="alert">{activeRun.error}</p>}
              {nativeRun && activeRun.results?.length > 0 && <Disclosure className="output-disclosure"><summary>请求明细<ChevronDown size={15} /></summary><RequestTable results={activeRun.results} /></Disclosure>}
              {nativeRun && !!currentLive?.preview && <Disclosure className="output-disclosure"><summary>输出<ChevronDown size={15} /></summary><pre className="output-preview">{currentLive.preview}</pre></Disclosure>}
            </section>
          </>}
        </div>
      </div>}
      {tab === 'agents' && <AgentsPanel state={agents} connected={agentsConnected} issue={agentIssue} connections={connections} onRefresh={loadAgents} notify={notify} />}
      {configuring && <>
        <div className="page-heading preferences-heading">
          <h1>设置</h1>
          <div className="segmented-control" role="group" aria-label="设置分类">
            {(['settings', 'gateway'] as const).map(id => <button key={id} className={tab === id ? 'selected' : ''}
              aria-pressed={tab === id} onClick={() => setTab(id)}>{id === 'settings' ? '渠道' : '网关'}</button>)}
          </div>
          {tab === 'settings' && <button className="button primary" onClick={() => setConnectionModal('new')}><Plus size={16} />添加渠道</button>}
        </div>
        <div ref={settingsBody}>
          {tab === 'gateway'
            ? <GatewayPanel connections={connections} notify={notify} onConnectionsChanged={refresh} onAdd={() => setConnectionModal('new')} />
            : <SettingsPanel connections={connections} onEdit={setConnectionModal} onRefresh={refresh} notify={notify}
              onBenchmark={openBenchmark} locked={locked} />}
        </div>
      </>}
    </main>
    <Overlay>{draft && <OptionsSheet value={draft} guideInstalled={!!health?.guidellm.installed}
      connections={draftConnections}
      count={draft.restored ? Object.values(draft.restored).flat().length : selectedTargets.length}
      onClose={() => setDraft(null)} onApply={applyOptions} />}</Overlay>
    <Overlay>{connectionModal && <ConnectionModal connection={connectionModal === 'new' ? null : connectionModal} onClose={() => setConnectionModal(null)} onSaved={async c => { await refresh()
      if (tab === 'benchmark' && connectionModal === 'new') setSelectedIds(current => [...new Set([...current, c.id])])
      initialSelection.current = true; setConnectionModal(null); notify('已保存', 'success') }} />}</Overlay>
    <Overlay>{modelPickerOpen && <ModelPicker connections={selectedConnections} selections={modelSelections} onSave={value => {
      const chosen = Object.entries(value).filter(([, models]) => models.length)
      setSelectedIds(chosen.map(([id]) => id))
      setModelSelections(current => ({ ...current, ...Object.fromEntries(chosen) }))
      setModelPickerOpen(false)
    }} onClose={() => setModelPickerOpen(false)} />}</Overlay>
    <Overlay>{notice && <div className={`notice notice-${notice.kind}`} role={notice.kind === 'error' ? 'alert' : 'status'}><span>{notice.message}</span><button className="icon-button notice-close" aria-label="关闭消息" onClick={() => setNotice(null)}><X size={17} /></button></div>}</Overlay>
  </div>
}

function errorMessage(error: unknown) { return error instanceof Error ? error.message : '操作失败，请重试。' }

function NumberField({ label, id, value, onChange, min, max, step = 1, disabled }: { label: string; id: string; value: number; onChange: (n: number) => void; min: number; max: number; step?: number; disabled?: boolean }) {
  return <label className="option-field" htmlFor={id}><span>{label}</span><input id={id} type="number" value={value} min={min} max={max} step={step} required disabled={disabled} onChange={e => onChange(Number(e.target.value))} /></label>
}

function ElapsedTime({ since }: { since: string }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])
  return <span>已用 {Math.max(0, Math.floor((now - Date.parse(since)) / 1000))} 秒</span>
}

function RunOverview({ run, live, current, pinned, onSelect }: {
  run: Run
  live: Record<string, LiveRequest>
  current: LiveRequest | null
  pinned: string
  onSelect: (id: string) => void
}) {
  const { summary, status, connection_snapshots: channels } = run
  const running = status === 'running'
  const hasSubscription = channels.some(isCliBridge)
  const onlySubscriptions = hasSubscription && channels.every(isCliBridge)
  const demo = channels.length > 0 && channels.every(c => c.is_demo || c.model.startsWith('tokenspeed-demo'))
  const requests = Object.values(live)
  const hasResults = summary.avg_tps != null || summary.output_tokens != null || summary.ttft_ms != null || summary.duration_ms != null
  const missingUsage = run.results.some(r => r.transport === 'cli_buffered' && r.status === 'success' && r.output_tokens == null)
  const failure = run.results.find(r => r.transport === 'cli_buffered' && r.status === 'error')
  const progressMotion = useContentMotion(status, 'translateY(3px)')
  const requestMotion = useContentMotion(pinned, 'translateY(-3px)', ':scope > .metric-plot')
  const progress = <div className="run-state" role="status" ref={progressMotion}>
    {demo && '本地演示 · '}
    {running && summary.total > 0 && <progress value={summary.completed} max={summary.total} aria-label="测速进度" />}
    {running ? `${summary.completed} / ${summary.total} 次请求` : `${statusLabels[status] || status} · ${summary.completed} 次请求`}
    {running && hasSubscription && <ElapsedTime since={run.created_at} />}
  </div>
  const problem = failure && <p className="inline-error" role="alert">{failure.connection_name} · {failure.error}</p>
  if (!running && !current && !hasResults) return <div className="benchmark-state">{progress}{problem}</div>
  return <section className="benchmark-surface" aria-label="测速结果">
    <div className="hero-metrics">
      <div className="speed-reading">
        <span className="speed-label" title="服务端输出 token ÷ 完整请求耗时">输出均速</span>
        <div><span className="speed-number">{fmt(summary.avg_tps)}</span><span className="speed-unit">tok/s</span></div>
      </div>
      <div className="metric-pair">
        <div className="compact-metric"><span className="metric-label">{hasSubscription ? '平均耗时' : '首响应'}</span>
          <span className="metric-number">{ms(hasSubscription ? summary.duration_ms : summary.ttft_ms)}</span></div>
        <div className="compact-metric"><span className="metric-label">输出</span>
          <span className="metric-number">{fmt(summary.output_tokens, 0)}<span className="metric-unit"> tokens</span></span>
        </div>
      </div>
    </div>
    {progress}
    {problem}
    {missingUsage && <p className="field-hint">客户端未报告输出 token 数的请求只计耗时，不计速度。</p>}
    {hasSubscription && <p className="field-hint">{running && onlySubscriptions ? '正在等待完整回答。' : ''}本机订阅的耗时包含客户端启动和等待时间，无法测量首响应与实时速率。</p>}
    {!onlySubscriptions && (current || running) && <div className="plot-section" ref={requestMotion}>
      <div className="plot-head">
        <h2>输出速率 <span className="chart-caption">字符/s</span></h2>
        {requests.length > 1 && <select className="request-picker" aria-label="查看请求曲线"
          value={pinned} onChange={event => onSelect(event.target.value)}>
          <option value="">跟随最新请求</option>
          {requests.map((request, index) => <option key={request.id} value={request.id}>
            {index + 1}. {modelName(request.model) || request.id.slice(0, 8)} · {request.connection_name}
          </option>)}
        </select>}
      </div>
      <SpeedChart points={current?.points || []} running={running} />
    </div>}
  </section>
}

function SpeedChart({ points, running }: { points: LivePoint[]; running: boolean }) {
  const data = points.filter(p => Number.isFinite(p.rate) && Number.isFinite(p.time))
    .map(p => ({ value: p.rate, time: p.time, label: fmt(p.time) + 's', detail: fmt(p.time, 2) + ' s' }))
  return <MetricChart data={data} label="实时输出速率" unit="字符/s" continuous empty={running ? '等待首个响应' : '等待新测试'} />
}

function ComparisonTable({ run }: { run: Run }) {
  const [sort, setSort] = useState<'speed' | 'latency'>('speed')
  const body = useRef<HTMLTableSectionElement>(null)
  const positions = useRef(new Map<HTMLTableRowElement, number>())
  const sortBy = (next: typeof sort) => {
    if (next === sort) return
    // Snapshot only user-initiated reorders. Live measurements continue to
    // update without repeatedly animating the table under the pointer.
    if (body.current?.animate && !reducedMotion()) {
      for (const row of body.current.rows) positions.current.set(row, row.getBoundingClientRect().top)
    }
    setSort(next)
  }
  useLayoutEffect(() => {
    const motions: Animation[] = []
    for (const [row, previousTop] of positions.current) {
      if (!row.isConnected) continue
      const distance = previousTop - row.getBoundingClientRect().top
      if (Math.abs(distance) < 1) continue
      const offset = Math.sign(distance) * Math.min(Math.abs(distance), 160)
      motions.push(row.animate([
        { transform: `translateY(${offset}px)`, opacity: .48 },
        { transform: 'none', opacity: 1 },
      ], { duration: 215, easing: 'cubic-bezier(.22,1,.36,1)' }))
    }
    positions.current.clear()
    return () => motions.forEach(motion => motion.cancel())
  }, [sort])
  const latency = run.connection_snapshots.some(isCliBridge) ? 'duration_ms' : 'ttft_ms'
  const rows = [...(run.summary.by_connection || [])].sort((a, b) => sort === 'speed' ? (b.avg_tps ?? -Infinity) - (a.avg_tps ?? -Infinity) : (a[latency] ?? Infinity) - (b[latency] ?? Infinity))
  const maxSpeed = Math.max(1, ...rows.map(row => row.avg_tps ?? 0))
  return <div className="table-scroll"><table className="comparison-table">
    <thead><tr>
      <th>模型 / 渠道</th>
      <th aria-sort={sort === 'speed' ? 'descending' : undefined}>
        <button className={`sort-heading ${sort === 'speed' ? 'sorted' : ''}`} onClick={() => sortBy('speed')}>
          速度 <span>tok/s</span>{sort === 'speed' && <ChevronDown size={13} />}
        </button>
      </th>
      <th aria-sort={sort === 'latency' ? 'ascending' : undefined}>
        <button className={`sort-heading ${sort === 'latency' ? 'sorted' : ''}`} onClick={() => sortBy('latency')}>
          {latency === 'duration_ms' ? '平均耗时' : '首响应'}{sort === 'latency' && <ChevronDown size={13} className="rotate" />}
        </button>
      </th>
      <th>成功</th>
    </tr></thead>
    <tbody ref={body}>{rows.map(row => {
      const model = modelName(row.model)
      return <tr key={row.target_id || JSON.stringify([row.connection_id, row.model])}>
        <td>
          <span className="result-model">{model || row.connection_name}</span>
          {model && model !== row.connection_name && <span className="cell-subtext">{row.connection_name}</span>}
        </td>
        <td className="mono"><span className="speed-comparison">
          {fmt(row.avg_tps)}
          {rows.length > 1 && row.avg_tps != null && <meter min="0" max={maxSpeed} value={row.avg_tps} aria-hidden="true" />}
        </span></td>
        <td className="mono">{ms(row[latency])}</td>
        <td className="mono">{row.completed ? `${row.success}/${row.completed}` : '—'}</td>
      </tr>
    })}</tbody>
  </table></div>
}

function StabilityTable({ run }: { run: Run }) {
  return <>
    <p className="field-hint stability-note">仅统计有数据的成功请求。</p>
    <div className="table-scroll"><table className="detail-table">
      <thead><tr><th>模型</th><th>速度 P50</th><th title="有效样本速度的总体标准差，单位 tok/s">速度波动</th><th>首响应 P95</th><th>耗时 P95</th><th>有效速度样本</th></tr></thead>
      <tbody>{run.summary.by_connection.map(row => <tr key={row.target_id || JSON.stringify([row.connection_id, row.model])}>
        <td>{modelName(row.model)}<span className="cell-subtext">{row.connection_name}</span></td>
        <td data-label="速度 P50">{fmt(row.p50_tps)}</td>
        <td data-label="速度波动">{fmt(row.tps_stddev)}</td>
        <td data-label="首响应 P95">{ms(row.p95_ttft_ms)}</td>
        <td data-label="耗时 P95">{ms(row.p95_duration_ms)}</td>
        <td data-label="有效速度样本">{row.known_speed_samples ?? '—'}</td>
      </tr>)}</tbody>
    </table></div>
  </>
}

function RequestTable({ results }: { results: Measurement[] }) {
  return <div className="table-scroll"><table className="detail-table">
    <thead><tr><th>模型</th><th>速度 tok/s</th><th>首正文</th><th>总耗时</th><th>输出</th><th>状态</th></tr></thead>
    <tbody>{results.map(r => <tr key={r.id}>
      <td>{modelName(r.model)}</td>
      <td data-label="速度 tok/s">{fmt(r.avg_tps)}</td>
      <td data-label="首正文">{ms(r.first_text_ms)}</td>
      <td data-label="总耗时">{ms(r.duration_ms)}</td>
      <td data-label="输出">{fmt(r.output_tokens, 0)}</td>
      <td data-label="状态" title={r.error || undefined}>{r.error || statusLabels[r.status] || r.status}</td>
    </tr>)}</tbody>
  </table></div>
}

function ExportMenu({ run }: { run: Run }) {
  return <details data-popover className="export-menu"><summary className="icon-button" aria-label="导出报告" title="导出"><ArrowDownToLine size={18} /></summary><div className="export-popover"><a href={`/api/runs/${run.id}/export?format=json`} download>JSON</a>{run.engine === 'native' && <a href={`/api/runs/${run.id}/export?format=csv`} download>CSV</a>}</div></details>
}

function OptionsSheet({ value, guideInstalled, count, connections, onApply, onClose }: {
  connections: Connection[]
  value: OptionsDraft; guideInstalled: boolean; count: number; onApply: (options: OptionsDraft) => void; onClose: () => void
}) {
  const [draft, setDraft] = useState(value)
  const change = (fields: Partial<TestOptions>) => setDraft(current => ({ ...current, ...fields }))
  const native = draft.engine === 'native'
  const hasSubscription = connections.some(isCliBridge)
  const hasApi = connections.some(c => !isCliBridge(c))
  return <ModalFrame title={value.restored ? '载入参数' : '测试选项'} onClose={onClose} className="options-modal">
    <form onSubmit={event => { event.preventDefault(); onApply(draft) }}>
      {draft.preset === 'custom' && <label className="option-field prompt-field"><span>提示词</span>
        <textarea value={draft.prompt} onChange={event => change({ prompt: event.target.value })} placeholder="输入自定义提示词" required rows={4} maxLength={100000} />
      </label>}
      <div className="options-grid">
        {native ? <NumberField label="重复次数" id="repeat" value={draft.repetitions} onChange={repetitions => change({ repetitions })} min={1} max={50} />
          : <NumberField label="压测时限（秒）" id="duration" value={draft.duration} onChange={duration => change({ duration })} min={10} max={600} />}
        <NumberField label="并发" id="concurrency" value={draft.concurrency} onChange={concurrency => change({ concurrency })} min={1} max={32} />
        {hasApi && <NumberField label="输出上限" id="max-tokens" value={draft.maxTokens} onChange={maxTokens => change({ maxTokens })} min={1} max={32768} />}
        {!hasSubscription && (guideInstalled || !native) && <label className="option-field"><span>测试引擎</span>
          <select value={draft.engine} onChange={event => change({ engine: event.target.value })}>
            <option value="native">标准测速</option><option value="guidellm" disabled={!guideInstalled}>GuideLLM{!guideInstalled && '（未安装）'}</option>
          </select>
        </label>}
        {hasSubscription && <p className="field-hint">本机订阅使用标准测速，同时最多处理 2 个请求。{hasApi && '输出上限和 Temperature 仅用于 API 渠道。'}</p>}
      </div>
      <Disclosure className="option-disclosure"><summary>高级<ChevronDown size={15} /></summary>
        <div className="options-grid">
          {hasApi && <NumberField label="Temperature" id="temperature" value={draft.temperature} onChange={temperature => change({ temperature })} min={0} max={2} step={0.1} />}
          <NumberField label="超时（秒）" id="timeout" value={draft.timeout} onChange={timeout => change({ timeout })} min={1} max={1800} />
        </div>
      </Disclosure>
      <div className="modal-footer">
        {count > 0 && <span>{count} 个模型 · {native ? `${count * draft.repetitions} 次请求` : `每个 ${draft.duration} 秒`}</span>}
        <button className="button" type="button" onClick={onClose}>取消</button>
        <button className="primary-button" type="submit" disabled={(!native && !guideInstalled) || (draft.preset === 'custom' && !draft.prompt.trim())}>应用</button>
      </div>
    </form>
  </ModalFrame>
}

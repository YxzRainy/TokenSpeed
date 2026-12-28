import { useEffect, useRef, useState } from 'react'
import { LoaderCircle, Play, Square } from 'lucide-react'
import { api, fmt, ms, post } from './api'
import { localAgentNames } from './localAgentMetrics'

interface SubscriptionTest {
  id: string; source: string; status: 'running' | 'success' | 'error' | 'cancelled';
  model: string; started_at: string; duration_ms?: number | null;
  output_tokens?: number | null; input_tokens?: number | null; avg_tps?: number | null;
  client_version?: string; error?: string | null;
}
type TestResponse = { test: SubscriptionTest | null }
const endpoint = '/api/agents/subscription-test'

export function CodexSpeedTest({ onRefresh }: { onRefresh: () => Promise<void> }) {
  const [test, setTest] = useState<SubscriptionTest | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const active = useRef(true)
  const mutating = useRef(false)
  const version = useRef(0)
  const previous = useRef('')
  useEffect(() => {
    active.current = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const controller = new AbortController()
    const refresh = async () => {
      const current = version.current
      if (!mutating.current) {
        try {
          const result = await api<TestResponse>(endpoint, { signal: controller.signal })
          if (active.current && !mutating.current && current === version.current) {
            setTest(result.test)
            const identity = result.test ? `${result.test.id}:${result.test.status}` : ''
            if (identity !== previous.current && result.test?.status !== 'running') void onRefresh()
            previous.current = identity
          }
        } catch { /* Preserve the last result while the local service reconnects. */ }
      }
      if (active.current) timer = setTimeout(() => void refresh(), 2000)
    }
    void refresh()
    return () => { active.current = false; version.current += 1; controller.abort(); if (timer) clearTimeout(timer) }
  }, [onRefresh])
  const run = async (cancel = false) => {
    mutating.current = true; version.current += 1
    setBusy(true); setError('')
    try {
      const result = await post<TestResponse>(cancel ? `${endpoint}/cancel` : endpoint)
      if (active.current) { setTest(result.test); if (result.test?.status !== 'running') void onRefresh() }
    } catch (cause) {
      if (active.current) setError(cause instanceof Error ? cause.message : '测速失败，请重试。')
    } finally { mutating.current = false; if (active.current) setBusy(false) }
  }
  const running = test?.status === 'running'
  const status = running ? '正在生成长文本…'
    : test?.status === 'success' ? test.avg_tps == null ? '客户端未返回完整用量' : '已完成'
    : test?.status === 'cancelled' ? '已停止' : '本机订阅 · 一次长文本请求'
  const hasResult = test && (test.duration_ms != null || test.output_tokens != null || test.avg_tps != null)
  return <section className="agent-speed-panel" aria-label={`本机 ${localAgentNames.codex} 测速`}>
    {hasResult && <div className="agent-speed-metrics">
      <div className="speed-reading">
        <span className="speed-label" title="服务端输出 token 数 ÷ 完整请求耗时，包含 CLI 启动、等待与网络时间。">请求平均 · 含启动与等待</span>
        <div><span className="speed-number">{fmt(test.status === 'success' ? test.avg_tps : null)}</span><span className="speed-unit">tok/s</span></div>
      </div>
      <div className="metric-pair">
        <div className="compact-metric"><span className="metric-label">耗时</span><span className="metric-number">{ms(test.duration_ms)}</span></div>
        <div className="compact-metric"><span className="metric-label">输出</span>
          <span className="metric-number">{fmt(test.output_tokens, 0)}<span className="metric-unit"> tokens</span></span>
        </div>
      </div>
    </div>}
    {(error || test?.error) && <p className="inline-error" role="alert">{error || test?.error}</p>}
    <div className="agent-speed-heading">
      <div className="agent-speed-status" role="status">
        <span>{status}</span>{test?.client_version && <span>{test.client_version}</span>}
      </div>
      <button className={`button ${running ? '' : 'primary'}`} disabled={busy} onClick={() => void run(running)}>
        {busy ? <LoaderCircle size={16} className="spin" /> : running ? <Square size={14} /> : <Play size={15} fill="currentColor" />}
        {busy ? running ? '停止中' : '连接中' : running ? '停止测速' : test ? '再测一次' : '开始测速'}
      </button>
    </div>
  </section>
}

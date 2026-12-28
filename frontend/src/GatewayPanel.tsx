import { Disclosure } from './Disclosure'
import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Check, ChevronDown, Clipboard, LoaderCircle, Plus } from 'lucide-react'
import { api, date, fmt, isCliBridge, protocolLabels } from './api'
import { ModalFrame, Overlay, SubmitFooter } from './ModalFrame'
import type { Connection, Protocol } from './types'

type Notify = (message: string, kind?: 'error' | 'success' | 'info') => void
interface GatewayToken {
  id: string; name: string; connection_id: string; connection_name: string; protocol: Protocol;
  allowed_models: string[]; requests_per_minute: number; max_concurrency: number;
  expires_at: string | null; enabled: boolean; created_at: string; last_used_at: string | null;
  source_kind?: 'codex_cli' | 'qoder_cli';
  active_requests?: number;
  stats: { request_count: number; success_count: number; error_count: number; input_tokens: number | null; output_tokens: number | null; known_usage_samples: number; unknown_usage_samples?: number };
}
interface GatewaySource {
  id: string; name: string; status: 'available' | 'requires_login' | 'not_installed' | 'unverified';
  message: string; version?: string; connection_id?: string; docs_url?: string;
}
type CreatedToken = GatewayToken & { token: string }
const errorMessage = (cause: unknown) => cause instanceof Error ? cause.message : '操作失败，请重试。'
const baseUrl = () => `${window.location.origin}/gateway/v1`
const shellQuote = (value: string) => `'${value.replace(/'/g, `'"'"'`)}'`
const sourceLabels: Record<string, string> = { available: '可接入', requires_login: '待登录', not_installed: '未安装', unverified: '待核验' }

function curlExample(item: GatewayToken, token = 'YOUR_TOKEN') {
  const model = item.allowed_models[0] || ''
  const endpoint = item.protocol === 'responses' ? 'responses' : item.protocol === 'anthropic' ? 'messages' : 'chat/completions'
  const body = isCliBridge(item)
    ? { model, messages: [{ role: 'user', content: '你好' }], stream: true }
    : item.protocol === 'responses'
    ? { model, input: '你好', stream: true, max_output_tokens: 256, store: false }
    : { model, messages: [{ role: 'user', content: '你好' }], stream: true, max_tokens: 256 }
  const auth = item.protocol === 'anthropic'
    ? `  -H ${shellQuote(`x-api-key: ${token}`)} \\\n  -H 'anthropic-version: 2023-06-01'`
    : `  -H ${shellQuote(`Authorization: Bearer ${token}`)}`
  return `curl ${shellQuote(`${baseUrl()}/${endpoint}`)} \\\n${auth} \\\n  -H 'Content-Type: application/json' \\\n  -d ${shellQuote(JSON.stringify(body))}`
}

function CopyButton({ value, label = '复制', notify }: { value: string; label?: string; notify: Notify }) {
  const [copied, setCopied] = useState(false)
  useEffect(() => { if (!copied) return; const timer = window.setTimeout(() => setCopied(false), 1800); return () => clearTimeout(timer) }, [copied])
  return <button type="button" title={copied ? '已复制' : label} className="text-button gateway-copy" aria-label={copied ? '已复制' : label} onClick={() => { void navigator.clipboard.writeText(value).then(() => setCopied(true)).catch(() => notify('复制失败，请手动选择文本。', 'info')) }}>{copied ? <Check size={16} /> : <Clipboard size={16} />}<span data-label={label}>{copied ? '已复制' : label}</span></button>
}

export function GatewayPanel({ connections, notify, onConnectionsChanged, onAdd }: { onAdd: () => void; connections: Connection[]; notify: Notify; onConnectionsChanged?: () => Promise<void> }) {
  const [tokens, setTokens] = useState<GatewayToken[]>([])
  const [sources, setSources] = useState<GatewaySource[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [actionId, setActionId] = useState('')
  const [creating, setCreating] = useState(false)
  const [created, setCreated] = useState<CreatedToken | null>(null)
  const controller = useRef<AbortController | null>(null)
  const sequence = useRef(0)
  const alive = useRef(true)
  const refresh = useCallback(async () => {
    controller.current?.abort()
    const current = new AbortController()
    controller.current = current
    const id = ++sequence.current
    const result = await Promise.allSettled([
      api<GatewayToken[]>('/api/gateway/tokens', { signal: current.signal }),
      api<{ sources: GatewaySource[] }>('/api/gateway/sources', { signal: current.signal }),
    ])
    if (!alive.current || current.signal.aborted || sequence.current !== id) return
    if (result[0].status === 'fulfilled') { setTokens(result[0].value); setError('') }
    else setError(errorMessage(result[0].reason))
    if (result[1].status === 'fulfilled') setSources(result[1].value.sources)
    setLoading(false)
  }, [])
  useEffect(() => {
    alive.current = true
    void refresh()
    const timer = window.setInterval(() => { void refresh() }, 5000)
    return () => { alive.current = false; sequence.current += 1; clearInterval(timer); controller.current?.abort() }
  }, [refresh])

  const toggle = async (item: GatewayToken) => {
    setActionId(item.id)
    try { await api(`/api/gateway/tokens/${encodeURIComponent(item.id)}`, { method: 'PATCH', body: JSON.stringify({ enabled: !item.enabled }) }); await refresh() }
    catch (cause) { notify(errorMessage(cause)) }
    finally { if (alive.current) setActionId('') }
  }
  const connectSubscription = async (source: GatewaySource) => {
    setActionId(source.id)
    try {
      await api<Connection>(`/api/gateway/subscriptions/${encodeURIComponent(source.id)}/connect`, { method: 'POST' })
      await onConnectionsChanged?.()
      await refresh()
      notify(`${source.name} 已连接，可为它创建 Token。`, 'success')
    } catch (cause) { notify(errorMessage(cause)) }
    finally { if (alive.current) setActionId('') }
  }

  const subscriptions = sources.filter(source => ['codex', 'qoder'].includes(source.id))
  return <>
    <section className="gateway-address" aria-label="网关地址">
      <div><span>API 地址</span><code>{baseUrl()}</code></div>
      <CopyButton value={baseUrl()} label="复制地址" notify={notify} />
    </section>
    <div className="list-toolbar"><h2>访问 Token</h2>
      <button className="button primary" onClick={connections.length ? () => setCreating(true) : onAdd}><Plus size={16} />{connections.length ? '创建 Token' : '添加渠道'}</button>
    </div>
    {error && <p className="inline-error" role="alert">{error} <button className="text-button" onClick={() => void refresh()}>重试</button></p>}
    <section className="gateway-token-list">
      {!!tokens.length && <div className="gateway-token list-labels" aria-hidden="true">
        <span>名称 / 渠道</span>
        <div className="gateway-token-stats"><span>请求</span><span>成功</span><span>输入 tokens</span><span>输出 tokens</span></div>
        <span>启用</span>
      </div>}
      {loading ? <div className="compact-empty" role="status">载入中…</div> : tokens.length ? tokens.map(item => {
        const expired = Boolean(item.expires_at && Date.parse(item.expires_at) <= Date.now())
        const status = expired ? '已过期' : item.enabled ? '已启用' : '已停用'
        return <article className="gateway-token list-row" key={item.id}>
          <div className="gateway-token-name list-name">
            <strong>{item.name}</strong>
            <small>{item.connection_name} · {protocolLabels[item.protocol]}</small>
          </div>
          <div className="gateway-token-stats" title="仅统计已知用量"><div><span>请求</span><strong>{fmt(item.stats.request_count, 0)}</strong></div><div><span>成功</span><strong>{fmt(item.stats.success_count, 0)}</strong></div><div><span>输入 tokens</span><strong>{fmt(item.stats.input_tokens, 0)}</strong></div><div><span>输出 tokens</span><strong>{fmt(item.stats.output_tokens, 0)}</strong></div></div>
          <div className="gateway-token-actions">
            {actionId === item.id ? <LoaderCircle size={15} className="spin" /> : expired && <span className="gateway-status">{status}</span>}
            <button className="switch" role="switch" title={status} aria-checked={item.enabled && !expired} disabled={Boolean(actionId) || expired}
              onClick={() => void toggle(item)} aria-label={`${item.enabled ? '停用' : '启用'} ${item.name}`} />
          </div>
          <Disclosure className="gateway-token-details"><summary title="接入配置" aria-label={`${item.name} 接入配置`}><ChevronDown size={16} /></summary><dl className="gateway-config"><div><dt>模型</dt><dd>{item.allowed_models.join('、')}</dd></div>{isCliBridge(item) && <div><dt>返回方式</dt><dd>本机 CLI · 完整返回纯文本</dd></div>}<div><dt>限制</dt><dd>每分钟 {item.requests_per_minute} 次 · 并发 {item.max_concurrency}</dd></div><div><dt>已知用量</dt><dd>{item.stats.known_usage_samples} / {item.stats.request_count} 次请求</dd></div><div><dt>有效期</dt><dd>{item.expires_at ? date(item.expires_at) : '长期有效'}</dd></div><div><dt>最近调用</dt><dd>{item.last_used_at ? date(item.last_used_at) : '尚未调用'}</dd></div></dl>
            <Disclosure className="gateway-example" action={<CopyButton value={curlExample(item)} notify={notify} />}>
              <summary>调用示例<ChevronDown size={14} /></summary>
              <pre className="gateway-code" tabIndex={0}>{curlExample(item)}</pre>
            </Disclosure>
          </Disclosure>
        </article>
      }) : !error && <div className="compact-empty">{connections.length ? '暂无访问 Token' : '添加渠道后即可创建 Token'}</div>}
    </section>
    {!!subscriptions.length && <Disclosure className="gateway-sources"><summary>订阅接入<ChevronDown size={16} /></summary><div className="panel">{subscriptions.map(source => <div className="gateway-source" key={source.id}><div><strong>{source.name}<span className="gateway-source-status">{source.connection_id && source.status === 'available' ? '已接入' : sourceLabels[source.status]}</span></strong>{source.version && <span className="gateway-source-version">{source.version}</span>}
        {source.status !== 'available' && <p>{source.message}</p>}</div><div className="gateway-source-actions">{!source.connection_id && source.status === 'available' && <button className="button" disabled={Boolean(actionId)} aria-busy={actionId === source.id} onClick={() => void connectSubscription(source)}>{actionId === source.id && <LoaderCircle size={15} className="spin" />}<span>连接</span></button>}{source.id === 'codex' && source.status === 'requires_login' && <CopyButton value="codex login" label="复制登录命令" notify={notify} />}{source.docs_url && !source.connection_id && <a href={source.docs_url} target="_blank" rel="noreferrer">官方说明</a>}</div></div>)}</div></Disclosure>}
    <Overlay>{creating && <CreateToken connections={connections} onClose={() => setCreating(false)} onCreated={value => { setCreating(false); setCreated(value); void refresh() }} />}</Overlay>
    <Overlay>{created && <ModalFrame title="Token 已创建" className="gateway-secret-modal" onClose={() => setCreated(null)}><div className="modal-content"><p className="gateway-reveal-note">Token 只显示一次，请复制保存。</p><div className="gateway-secret"><code>{created.token}</code><CopyButton value={created.token} label="复制 Token" notify={notify} /></div><dl className="gateway-config"><div><dt>API 地址</dt><dd>{baseUrl()}</dd></div><div><dt>协议</dt><dd>{protocolLabels[created.protocol]}</dd></div><div><dt>模型</dt><dd>{created.allowed_models.join('、')}</dd></div>{isCliBridge(created) && <div><dt>返回方式</dt><dd>本机 CLI · 完整返回纯文本</dd></div>}</dl><div className="gateway-example-heading"><span>调用示例</span><CopyButton value={curlExample(created, created.token)} label="复制完整示例" notify={notify} /></div><pre className="gateway-code" tabIndex={0}>{curlExample(created, created.token)}</pre></div><div className="modal-footer"><button className="button primary" onClick={() => setCreated(null)}>完成</button></div></ModalFrame>}</Overlay>
  </>
}

function CreateToken({ connections, onClose, onCreated }: { connections: Connection[]; onClose: () => void; onCreated: (value: CreatedToken) => void }) {
  const [name, setName] = useState('')
  const [connectionId, setConnectionId] = useState(connections[0]?.id || '')
  const [models, setModels] = useState(connections[0]?.model || '')
  const [rpm, setRpm] = useState(60)
  const [concurrency, setConcurrency] = useState(4)
  const [expiry, setExpiry] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const chooseConnection = (id: string) => { setConnectionId(id); setModels(connections.find(c => c.id === id)?.model || '') }
  const save = async (event: FormEvent) => {
    event.preventDefault()
    if (!name.trim()) { setError('请输入名称'); return }
    setSaving(true); setError('')
    try {
      const allowed = [...new Set(models.split(/[,，\n]/).map(value => value.trim()).filter(Boolean))]
      if (allowed.length > 100 || allowed.some(model => model.length > 200)) throw new Error('模型列表过长，请减少模型数量。')
      const expiresAt = expiry ? new Date(expiry) : null
      if (expiresAt && (!Number.isFinite(expiresAt.getTime()) || expiresAt.getTime() <= Date.now())) throw new Error('请选择未来的到期时间。')
      const value = await api<CreatedToken>('/api/gateway/tokens', { method: 'POST', body: JSON.stringify({ name: name.trim(), connection_id: connectionId, allowed_models: allowed, requests_per_minute: rpm, max_concurrency: concurrency, ...(expiresAt ? { expires_at: expiresAt.toISOString() } : {}) }) })
      if (!value.token) throw new Error('未取得新 Token，请刷新列表后重试。')
      onCreated(value)
    } catch (cause) { setError(errorMessage(cause)) }
    finally { setSaving(false) }
  }
  return <ModalFrame title="创建 Token" onClose={onClose} busy={saving}><form onSubmit={event => void save(event)}><div className="modal-content"><div className="form-grid"><div className="form-field wide"><label htmlFor="gateway-token-name">名称</label><input id="gateway-token-name" required maxLength={100} placeholder="我的编辑器" value={name} onChange={event => setName(event.target.value)} /></div><div className="form-field wide"><label htmlFor="gateway-token-channel">渠道</label><select id="gateway-token-channel" value={connectionId} onChange={event => chooseConnection(event.target.value)}>{connections.map(connection => <option key={connection.id} value={connection.id}>{connection.name} · {protocolLabels[connection.protocol]}</option>)}</select></div><div className="form-field wide"><label htmlFor="gateway-token-models">可用模型</label><textarea id="gateway-token-models" rows={2} placeholder="每行一个模型 ID，留空使用渠道默认模型" value={models} maxLength={22000} onChange={event => setModels(event.target.value)} /></div></div><Disclosure className="disclosure gateway-limits"><summary>调用限制<ChevronDown size={16} /></summary><div className="form-grid"><div className="form-field"><label htmlFor="gateway-token-rpm">每分钟请求数</label><input id="gateway-token-rpm" type="number" required min={1} max={600} value={rpm} onChange={event => setRpm(Number(event.target.value))} /></div><div className="form-field"><label htmlFor="gateway-token-concurrency">最大并发</label><input id="gateway-token-concurrency" type="number" required min={1} max={32} value={concurrency} onChange={event => setConcurrency(Number(event.target.value))} /></div><div className="form-field wide"><label htmlFor="gateway-token-expiry">到期时间</label><input id="gateway-token-expiry" type="datetime-local" value={expiry} onChange={event => setExpiry(event.target.value)} /></div></div></Disclosure></div>
    <SubmitFooter label="创建" busy={saving} disabled={!connectionId} error={error} onClose={onClose} />
  </form></ModalFrame>
}

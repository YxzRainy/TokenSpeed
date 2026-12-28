import { useEffect, useRef, useState } from 'react'
import { api } from './api'
import { mergeConversationPages } from './conversationMetrics'
import type { AgentSession, ConversationSummary } from './types'

interface Page { conversations: ConversationSummary[]; next_cursor: string | null }
interface History { key: string; items: ConversationSummary[]; cursor: string | null; older: boolean }

function conversationQuery(agent: string, sessionId: string, model: string) {
  const query = new URLSearchParams({ agent, limit: '50' })
  if (agent === 'codex') query.set('compact', 'true')
  if (sessionId) query.set('session_id', sessionId)
  if (model) query.set('model', model)
  return query
}

// Only the selected session needs its telemetry, tools and trace records.
export function useSessionDetails(header: AgentSession | null) {
  const id = header?.details_pending ? header.id : ''
  const [detail, setDetail] = useState<AgentSession | null>(null)
  useEffect(() => {
    if (!id) return
    const controller = new AbortController()
    let retry: ReturnType<typeof setTimeout> | undefined
    const load = () => void api<AgentSession>(`/api/agents/session?${new URLSearchParams({ session_id: id })}`, { signal: controller.signal })
      .then(item => { if (!controller.signal.aborted) setDetail(item) })
      .catch(() => { if (!controller.signal.aborted) retry = setTimeout(load, 5000) })
    load()
    return () => { controller.abort(); clearTimeout(retry) }
  }, [id, header?.details_version])
  return header && detail?.id === id ? { ...header, calls: detail.calls, tools: detail.tools,
    turns: detail.turns, trace_calls: detail.trace_calls, details_pending: false } : header
}

export function useSessionConversations(session: AgentSession | null, snapshot: ConversationSummary[] | undefined, model = '', allSessions?: 'minimax') {
  const agent = session?.agent || allSessions || (model ? 'codex' : '')
  const sessionId = session?.id || ''
  const key = agent ? JSON.stringify([agent, sessionId, model]) : ''
  const current = useRef(key)
  current.current = key
  const [history, setHistory] = useState<History>({ key: '', items: [], cursor: null, older: false })
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const moreRequest = useRef<AbortController | null>(null)

  useEffect(() => {
    moreRequest.current?.abort()
    moreRequest.current = null
    setLoading(false)
    setError('')
  }, [key])

  useEffect(() => {
    if (!key) return
    const controller = new AbortController()
    let active = true
    const query = conversationQuery(agent, sessionId, model)
    void api<Page>(`/api/agents/conversations?${query}`, { signal: controller.signal }).then(page => {
      if (!active || current.current !== key) return
      setHistory(previous => {
        const retained = previous.key === key
        const older = retained && previous.older
        const items = retained && (!model || older) ? previous.items : []
        const updates = model && older ? [...(snapshot || []), ...page.conversations] : page.conversations
        return { key, items: mergeConversationPages(agent, sessionId, items, updates, model), cursor: older ? previous.cursor : page.next_cursor, older }
      })
      setError('')
    }).catch(() => { if (active && current.current === key) setError('暂时无法读取完整回合记录，正在等待重试。') })
    return () => { active = false; controller.abort() }
  }, [agent, sessionId, key, snapshot, model])

  useEffect(() => () => moreRequest.current?.abort(), [])
  const loadMore = async () => {
    if (!key || history.key !== key || !history.cursor || moreRequest.current) return
    const controller = new AbortController()
    moreRequest.current = controller
    setLoading(true); setError('')
    const query = conversationQuery(agent, sessionId, model)
    query.set('before', history.cursor)
    try {
      const page = await api<Page>(`/api/agents/conversations?${query}`, { signal: controller.signal })
      if (!controller.signal.aborted && current.current === key) setHistory(previous => previous.key !== key ? previous : {
        key, items: mergeConversationPages(agent, sessionId, previous.items, page.conversations, model), cursor: page.next_cursor, older: true,
      })
    } catch { if (!controller.signal.aborted && current.current === key) setError('较早对话读取失败，请重试。') }
    finally { if (moreRequest.current === controller) { moreRequest.current = null; setLoading(false) } }
  }
  return { conversations: history.key === key ? history.items : mergeConversationPages(agent, sessionId, [], snapshot || [], model),
    pending: !!key && history.key !== key && !error,
    hasMore: history.key === key && !!history.cursor, loading, error, loadMore }
}

export function OlderConversations({ history }: { history: ReturnType<typeof useSessionConversations> }) {
  return <>{history.error && <p className="muted" role="status">{history.error}</p>}{history.hasMore && <button className="quiet-button" disabled={history.loading} onClick={() => void history.loadMore()}>{history.loading ? '读取中' : '加载较早对话'}</button>}</>
}

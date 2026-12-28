import { useEffect, useMemo, useState } from 'react'
import { api } from './api'
import { mergeConversationPages } from './conversationMetrics'
import type { AgentState, ConversationSummary } from './types'

function legacyModelData(conversations: ConversationSummary[]) {
  const activity = new Map<string, string>()
  const attributed = conversations.map(turn => {
    for (const model of turn.models) {
      if (turn.last_seen > (activity.get(model) ?? '')) activity.set(model, turn.last_seen)
    }
    const [model] = turn.models
    const single_model = turn.models.length === 1 && turn.calls.length === turn.call_count
      && turn.calls.every(call => call.model === model) ? model : null
    return { ...turn, single_model }
  })
  const models = [...activity].sort(([, a], [, b]) => b.localeCompare(a))
    .map(([id]) => ({ id }))
  return { conversations: attributed, models }
}

export function useLegacyCodexModels(state: AgentState) {
  const snapshot = state.codex_models === undefined ? state.conversations : undefined
  const [older, setOlder] = useState<ConversationSummary[]>([])
  useEffect(() => {
    if (!snapshot) return
    const counts = new Map<string, number>()
    for (const turn of snapshot) {
      if (turn.agent === 'codex') counts.set(turn.session_id, (counts.get(turn.session_id) ?? 0) + 1)
    }
    const missing = state.sessions.filter(session => session.agent === 'codex'
      && (session.turn_count ?? 0) > (counts.get(session.id) ?? 0))
    if (!missing.length) return

    const controller = new AbortController()
    const read = async () => {
      const records: ConversationSummary[] = []
      for (const session of missing) {
        const query = new URLSearchParams({ agent: 'codex', session_id: session.id, limit: '200' })
        do {
          const page = await api<{ conversations: ConversationSummary[]; next_cursor: string | null }>(`/api/agents/conversations?${query}`, { signal: controller.signal })
          records.push(...page.conversations)
          if (!page.next_cursor) break
          query.set('before', page.next_cursor)
        } while (!controller.signal.aborted)
      }
      if (!controller.signal.aborted) setOlder(records)
    }
    void read().catch(() => { /* Keep the recent snapshot available until the next refresh. */ })
    return () => controller.abort()
  }, [snapshot, state.sessions])

  // A running preview can still use the earlier API until its process restarts.
  return useMemo(() => snapshot && legacyModelData(mergeConversationPages('codex', '', older, snapshot)), [snapshot, older])
}

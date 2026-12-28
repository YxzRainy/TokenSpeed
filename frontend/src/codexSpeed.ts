import { conversationSpeed, mergeConversationPages, serviceTier } from './conversationMetrics.ts'
import type { CodexTierFilter, CodexTierSnapshot, ConversationSummary } from './types.ts'

type TierView = {
  tier: CodexTierFilter
  snapshot?: Pick<CodexTierSnapshot, 'older'>
  turns: ConversationSummary[]
  history?: ConversationSummary[]
  live: ConversationSummary[]
  model: string
  sessionId: string
}

export function tierSpeedView({ tier, snapshot, turns, history = [], live, model, sessionId }: TierView) {
  // Only a current reading may keep a running turn ticking.
  const current = new Set(live.map(turn => turn.id))
  const samples = mergeConversationPages('codex', sessionId, snapshot?.older ?? [], [...turns, ...history, ...live], model)
    .filter(turn => (tier === 'all' || serviceTier(turn) === tier) && turn.duration_scope === 'conversation'
      && (turn.status === 'running' ? current.has(turn.id)
        : turn.status === 'completed' && turn.usage_complete && conversationSpeed(turn) != null))
  // Keep the latest valid reading while a new turn waits for its first token count.
  const latest = samples.find(turn => conversationSpeed(turn) != null) ?? samples[0]
  return { latest, turns: samples }
}

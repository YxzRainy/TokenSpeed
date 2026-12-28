import { modelName } from './modelName.ts'
import { localAgentNames } from './localAgentMetrics.ts'
import { timestamp } from './codexMetrics.ts'
import { conversationDuration, conversationSpeed, primaryModels, tokenCount } from './conversationMetrics.ts'
import type { CodexTokenWindow, ConversationSummary, DailyUsage } from './types.ts'

export type ChartPoint = { value: number; label: string; detail: string; time?: number }

// A turn is one sample, regardless of how many model calls it contains.
// Sequence is by completion, so overlapping sessions can be compared.
export function turnTrend(turns: ConversationSummary[], mode: 'speed' | 'duration', usage?: CodexTokenWindow): ChartPoint[] {
  if (usage && !usage.turn_count) return []
  const limit = Math.min(32, usage?.turn_count ?? 32)
  // Older tier-specific samples need not appear on the loaded conversation page.
  if (mode === 'speed' && usage?.chart) {
    return formatTrend(usage.chart.slice(-limit).flatMap(row => {
      const time = timestamp(row.end_time)
      return time && Number.isFinite(row.avg_tps) && row.avg_tps >= 0
        ? [{ time, value: row.avg_tps, model: row.models.map(modelName).join(' / ') || localAgentNames.codex }] : []
    }))
  }
  const end = timestamp(usage?.end_time ?? undefined)
  const start = timestamp(usage?.start_time ?? undefined)
  const samples = turns.flatMap(turn => {
    if (turn.status !== 'completed' && !(turn.status === 'incomplete' && turn.duration_scope === 'observed_calls')) return []
    const time = timestamp(turn.end_time || turn.last_seen)
    // The server window may be older than the separately fetched session page.
    if (usage && (!turn.total_tokens || !turn.end_time || time > end || time < start)) return []
    const duration = conversationDuration(turn)
    const value = mode === 'speed' ? conversationSpeed(turn) : duration == null ? null : duration / 1000
    return time && value != null ? [{ time, value, turn }] : []
  }).sort((a, b) => a.time - b.time || a.turn.id.localeCompare(b.turn.id))
  return formatTrend(samples.slice(-limit).map(({ time, value, turn }) => ({
    time, value, model: primaryModels(turn).map(modelName).join(' / ') || turn.session_id.slice(-8),
  })))
}

function formatTrend(recent: { time: number; value: number; model: string }[]): ChartPoint[] {
  const days = new Set(recent.map(({ time }) => new Date(time).toDateString()))
  return recent.map(({ time, value, model }) => {
    const date = new Date(time)
    const clock = date.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' })
    const day = date.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })
    return { value, label: days.size > 1 ? day + ' ' + clock : clock,
      detail: model + ' · ' + day + ' ' + clock }
  })
}

export function cachePercent(usage: DailyUsage) {
  const input = tokenCount(usage.input_tokens)
  const cached = tokenCount(usage.cache_read_tokens)
  if (!input || cached == null || cached > input || usage.missing_totals) return null
  return cached / input * 100
}

export function compactCount(value: number | null | undefined, digits = 2) {
  if (value == null || !Number.isFinite(value)) return '—'
  if (value < 10_000) return value.toLocaleString('en-US')
  const [scale, suffix] = value >= 1e6 ? [1e6, 'M'] as const : [1e3, 'K'] as const
  return (value / scale).toLocaleString('en-US', { maximumFractionDigits: digits }) + suffix
}

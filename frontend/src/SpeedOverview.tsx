import { useContentMotion } from './useContentMotion'
import type { ReactNode } from 'react'
import { ArrowDown, ArrowUp, Info } from 'lucide-react'
import { date, fmt } from './api'
import { conversationDuration, conversationReference, conversationSpeed, conversationTimingLabel, reasoningEffortLabel, serviceTierLabel, speedComparison, tierLabels, tokenCount } from './conversationMetrics'
import { workbuddyCallTrend } from './workbuddyMetrics'
import { compactCount, turnTrend } from './trend'
import type { CodexTierFilter, ConversationSummary } from './types'
import { modelName } from './modelName'
import { MetricChart } from './MetricChart'

export function speedHint(turn?: ConversationSummary) {
  if (conversationSpeed(turn) == null) return turn?.speed_unavailable_reason || '缺少计时或输出用量。'
  if (turn?.agent === 'lmstudio') return '预测输出 tokens ÷ LM Studio 报告的总生成耗时。'
  if (turn?.duration_scope === 'observed_calls') return '本轮输出 tokens ÷ 已观测调用的合计耗时，重叠时间只计一次。'
  if (turn?.agent === 'codex') return '本轮输出 tokens ÷ 总耗时，含子 Agent、工具和等待时间。'
  return '本轮输出 tokens ÷ 总耗时，包含工具和等待时间。'
}

export function durationText(ms: number | null | undefined, chinese = false) {
  if (ms == null || !Number.isFinite(ms)) return '—'
  const sec = ms / 1000
  if (sec < 60) return fmt(sec, 2) + (chinese ? ' 秒' : ' s')
  const whole = Math.floor(sec)
  const minutes = Math.floor(whole / 60)
  if (chinese) return minutes < 60 ? `${minutes} 分 ${whole % 60} 秒` : `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`
  return minutes < 60 ? `${minutes}m ${whole % 60}s` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`
}

function comparisonScope(turn: ConversationSummary) {
  if (turn.agent === 'codex') return '同模型、同档位'
  if (turn.agent === 'workbuddy') return turn.request_effort ? '同模型、同推理档位' : '同模型、未记录推理档位'
  return '同模型、同计时方式'
}

function SpeedBaseline({ turn, speed }: { turn: ConversationSummary; speed: number }) {
  const comparison = speedComparison(turn, speed)
  if (!comparison) {
    const message = turn.agent === 'codex' && (!serviceTierLabel(turn) || turn.service_tier_mixed)
      ? '档位不确定，暂不对比'
      : turn.models.length !== 1 && (turn.agent !== 'codex' || turn.primary_models?.length !== 1)
        ? '模型不唯一，暂不对比' : `暂无${comparisonScope(turn)}的历史速度`
    return <span className="speed-baseline">{message}</span>
  }
  const { count, average, percent } = comparison
  const Direction = percent != null && percent < 0 ? ArrowDown : ArrowUp
  return <div className="speed-baseline" title={`同一软件内${comparisonScope(turn)}的历史速度，不含本轮`}>
    <span>近 {count} 轮平均</span>
    <span><strong>{fmt(average)}</strong> tok/s</span>
    {percent === 0 ? <span>持平</span> : percent != null &&
      <span className={`speed-change ${percent > 0 ? 'faster' : 'slower'}`}>
        <Direction size={15} aria-hidden="true" />
        <span className="sr-only">{percent > 0 ? '比均速快' : '比均速慢'}</span>{fmt(Math.abs(percent))}%
      </span>}
  </div>
}

type OverviewProps = {
  latest?: ConversationSummary
  turns: ConversationSummary[]
  model: string
  version: string
  empty: ReactNode
  tierControl?: ReactNode
  filterKey?: string
  tier?: CodexTierFilter
  side?: ReactNode
  waitingForTurn?: boolean
}

export function SpeedOverview({ latest, turns, model, version, empty, tierControl, tier, side, filterKey, waitingForTurn }: OverviewProps) {
  const reading = useContentMotion<HTMLElement>(
    tier ? JSON.stringify([tier, filterKey]) : null, 'translateY(-4px)',
    ':scope > :is(.speed-summary,.speed-sample,.metric-plot,.overview-empty)', !!tier,
  )
  const speed = conversationSpeed(latest)
  const duration = conversationDuration(latest)
  const total = tokenCount(latest?.total_tokens)
  const output = tokenCount(latest?.output_tokens)
  const durationOnly = !tier && speed == null && duration != null
  const outputOnly = !tier && speed == null && duration == null && output != null
  const outsideHistory = !tier && latest && !turns.some(turn => turn.id === latest.id)
  const trend = outputOnly || outsideHistory ? [] : turnTrend(turns, durationOnly ? 'duration' : 'speed')
  const byCall = latest?.agent === 'workbuddy' && speed != null && trend.length < 2
  const points = byCall ? workbuddyCallTrend(latest.calls) : trend
  const effort = latest?.agent === 'workbuddy' && latest.request_effort ? reasoningEffortLabel(latest) : null
  const previousSample = latest && (waitingForTurn || latest.id !== turns[0]?.id)
  const speedLabel = previousSample ? '最近有效速度' : '输出速度'
  const selected = tier && tier !== 'all' ? tierLabels[tier] : ''
  const metric = durationOnly ? conversationTimingLabel(latest) : outputOnly ? '已知输出' : null
  const label = metric ? (previousSample ? '最近' : '') + metric : speedLabel
  const scope = previousSample ? label : '最近一轮对话'
  const hint = durationOnly
    ? latest?.duration_scope === 'observed_calls' ? '仅统计已观测的调用，重叠时间只计一次。' : '本轮耗时包含工具和等待时间。'
    : latest?.agent === 'minimax' ? '主对话输出 ÷ 整轮耗时，包含工具和等待时间。' : speedHint(latest)
  return <div className={`overview-grid${side ? ' with-usage' : ''}`}>
    <section ref={reading} className="speed-overview" aria-label={selected ? `${selected} · ${scope}` : scope}>
      <div className="overview-head">
        <div className="overview-title">
          <h2>{label}</h2>
          <details data-popover className="metric-info">
            <summary aria-label="查看统计说明" title="统计说明"><Info size={15} /></summary>
            <div className="metric-note">
              <strong>{modelName(model)} · {version}</strong>
              {tier && <p>{selected ? `只看客户端明确标为 ${selected} 的回合。` : '全部档位包含混合和未知的回合。'}
                {tier === 'fast' && 'Fast 对应 priority 或 fast。'}筛选仅影响速度统计，服务端实际档位未知。</p>}
              <p>{hint}</p>
              {latest && speed != null && <p>对比同一软件内{comparisonScope(latest)}的最近 10 轮有效速度。跨会话统计，限本轮开始前的记录，每轮等权。少于 10 轮时按实际轮数计算。</p>}
              {latest && <>
                <p>{conversationReference(latest)} · {date(latest.started_at || latest.observed_at || latest.last_seen)}</p>
                {latest.call_count > 0 && <p>{latest.call_count} 次响应{total != null && <> · {fmt(total, 0)} {latest.usage_complete ? 'tokens' : '已知 tokens'}</>}</p>}
              </>}
              {points.length > 1 && <p>折线按完成顺序显示{byCall ? `本轮最近 ${points.length} 次调用的速度` : `最近 ${points.length} 轮有效数据`}。</p>}
            </div>
          </details>
        </div>
        {tierControl ?? (speed == null && <span className="overview-model" title={modelName(model)}>{modelName(model)}</span>)}
      </div>
      {latest ?
        <div className="speed-summary">
          <div className="big-reading" title={hint}>
            <strong>{durationOnly ? fmt(duration / 1000, 2) : outputOnly ? compactCount(output) : fmt(speed)}</strong>
            <span>{durationOnly ? 's' : outputOnly ? 'tokens' : 'tok/s'}</span>
          </div>
          <dl className={durationOnly || outputOnly ? 'summary-stats' : 'summary-stats with-output'}>
            {durationOnly || outputOnly ? <>
              {!!latest?.call_count && <div><dt>响应次数</dt><dd>{latest.call_count}</dd></div>}
              <div><dt>最近更新</dt><dd>{date(latest?.last_seen)}</dd></div>
            </> : <>
              <div><dt>{latest?.usage_complete ? '输出' : '已知输出'}</dt>
                <dd title={fmt(output, 0) + ' tokens'}>{compactCount(output)} <small>tokens</small></dd>
              </div>
              <div><dt>{conversationTimingLabel(latest)}</dt>
                <dd title={duration == null ? undefined : fmt(duration / 1000, 2) + ' s'}>{durationText(duration, true)}</dd>
              </div>
            </>}
          </dl>
        </div>
       : <div className="overview-empty">{empty}</div>}
      {latest && speed != null && <div className="speed-sample">
        <SpeedBaseline turn={latest} speed={speed} />
        <div className="speed-context">
          <span>{modelName(model)}</span>
          {tier && !selected && <span>{serviceTierLabel(latest) || '档位未知'}</span>}
          {effort && <span title="最近一次已记录响应的请求档位">推理 {effort}</span>}
          {latest.duration_scope === 'observed_calls' && latest.agent !== 'lmstudio' && <span>按调用计时</span>}
          {latest.status === 'running' && <span>进行中</span>}
          <span>{date(latest.started_at || latest.observed_at || latest.last_seen)}</span>
        </div>
      </div>}
      {latest && !!side && points.length < 2 && <dl className="single-stats">
        <div><dt>已知用量</dt><dd>{compactCount(total)} tokens</dd></div>
        <div><dt>响应</dt><dd>{latest.call_count}</dd></div>
        <div><dt>最近更新</dt><dd>{date(latest.last_seen)}</dd></div>
      </dl>}
      {points.length > 1 && <MetricChart key={`chart-${byCall ? latest.id : tier}`}
        label={byCall ? '本轮各次调用速度' : selected ? `${selected} 各轮输出速度` : durationOnly ? '各轮耗时' : '各轮输出速度'}
        unit={durationOnly ? 's' : 'tok/s'} data={points} empty="等待回合完成" />}
    </section>
    {side}
  </div>
}

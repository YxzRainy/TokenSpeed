import './metric-chart.css'
import { useState } from 'react'
import type { KeyboardEvent, PointerEvent } from 'react'
import { fmt } from './api'
import type { ChartPoint } from './trend'

type Vertex = { x: number; y: number }

// Horizontal control points keep the interpolated curve within its two samples.
function pathFor(points: Vertex[]) {
  return points.map(({ x, y }, i) => {
    if (!i) return `M ${x} ${y}`
    const prev = points[i - 1]
    const dx = (x - prev.x) * .37
    return `C ${prev.x + dx} ${prev.y} ${x - dx} ${y} ${x} ${y}`
  }).join(' ')
}

function ceiling(values: number[]) {
  const peak = Math.max(1, ...values)
  const step = 10 ** Math.floor(Math.log10(peak))
  return Math.ceil(peak * 1.06 / step) * step
}

export function MetricChart({ data, label, unit, empty, continuous = false }: {
  data: ChartPoint[]; label: string; unit: string; empty: string; continuous?: boolean
}) {
  const [cursor, setCursor] = useState<number | null>(null)
  if (!data.length) return <div className="plot-placeholder" role="status">{empty}</div>

  const max = ceiling(data.map(point => point.value))
  const last = data.length - 1
  const duration = data[last].time || 0
  const vertices = data.map((point, i) => ({
    x: !last ? 50 : continuous && duration ? (point.time || 0) / duration * 100 : i * 100 / last,
    y: 100 - point.value * 100 / max,
  }))
  const line = pathFor(vertices)
  const index = Math.min(cursor ?? last, last)
  const dot = vertices[index]
  const selected = data[index]
  const ticks = Math.min(5, data.length)
  const move = (e: PointerEvent<HTMLDivElement>) => {
    const rect = e.currentTarget.getBoundingClientRect()
    const x = (e.clientX - rect.left) * 100 / rect.width
    setCursor(vertices.reduce((nearest, v, i) =>
      Math.abs(v.x - x) < Math.abs(vertices[nearest].x - x) ? i : nearest, 0))
  }
  const keydown = (e: KeyboardEvent<HTMLDivElement>) => {
    switch (e.key) {
      case 'ArrowRight': case 'ArrowUp': setCursor(Math.min(index + 1, last)); break
      case 'ArrowLeft': case 'ArrowDown': setCursor(Math.max(0, index - 1)); break
      case 'Home': setCursor(0); break
      case 'End': setCursor(last); break
      case 'Escape': setCursor(null); break
      default: return
    }
    e.preventDefault()
  }
  return <div className="metric-plot">
    <div className="scale-y" aria-hidden="true">{[max, max / 2, 0].map(n => <span key={n}>{fmt(n, n % 1 ? 1 : 0)}</span>)}</div>
    <div className="plot-area" role="slider" aria-readonly="true" aria-label={label} aria-valuemin={1} aria-valuemax={last + 1}
      aria-valuenow={index + 1} aria-valuetext={`${selected.detail}，${fmt(selected.value)} ${unit}`} tabIndex={0}
      onPointerDown={move} onPointerMove={move} onPointerCancel={() => setCursor(null)}
      onPointerLeave={e => { if (e.pointerType === 'mouse') setCursor(null) }}
      onFocus={() => setCursor(value => value ?? last)} onBlur={() => setCursor(null)} onKeyDown={keydown}>
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        {[0, 50, 100].map(y => <line key={y} x1="0" y1={y} x2="100" y2={y} className="plot-grid" vectorEffect="non-scaling-stroke" />)}
        {last > 0 && <path d={line} className="curve-path" vectorEffect="non-scaling-stroke" />}
      </svg>
      {cursor != null && <span className="plot-guide" style={{ left: dot.x + '%' }} />}
      <span className="plot-marker" style={{ left: dot.x + '%', top: dot.y + '%' }}>
        {cursor != null && <span role="tooltip" className={`plot-tip ${dot.x < 45 ? 'align-start' : dot.x > 55 ? 'align-end' : ''}`}>
          {selected.detail}<strong>{fmt(selected.value)} {unit}</strong>
        </span>}
      </span>
    </div>
    <div className="scale-x" aria-hidden="true">{Array.from({ length: ticks }, (_, i) => {
      const n = ticks > 1 ? i / (ticks - 1) : .5
      const sample = data[Math.round(n * last)]
      return <span key={i} style={{ left: (continuous ? n * 100 : vertices[Math.round(n * last)].x) + '%' }}>
        {continuous && last > 0 ? fmt(n * duration, 1) + 's' : sample.label}
      </span>
    })}</div>
  </div>
}

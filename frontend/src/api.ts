import type { Connection } from './types'

export const isCliBridge = (item: Pick<Connection, 'source_kind'>) => item.source_kind === 'codex_cli' || item.source_kind === 'qoder_cli'

export class LocalServiceUnavailable extends Error {}

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  let response: Response
  try {
    response = await fetch(path, { ...options, headers: { 'Content-Type': 'application/json', ...options.headers } })
  } catch {
    if (options.signal?.aborted) throw options.signal.reason
    throw new LocalServiceUnavailable('无法连接本地服务，请确认 TokenSpeed 已启动。')
  }
  if (!response.ok) {
    let message = `请求失败（${response.status}）`
    try {
      const body = await response.json()
      message = typeof body.detail === 'string' ? body.detail : Array.isArray(body.detail) && typeof body.detail[0]?.msg === 'string' ? body.detail[0].msg.replace(/^Value error, /, '') : typeof body.message === 'string' ? body.message : message
    } catch { /* Preserve the HTTP error when the response is not JSON. */ }
    throw new Error(message)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}
export const post = <T,>(path: string, body?: unknown) => api<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) })
export function fmt(value: number | null | undefined, digits = 1) {
  return typeof value === 'number' && Number.isFinite(value) ? value.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits }) : '—'
}
export function ms(value: number | null | undefined) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  return value >= 1000 ? `${fmt(value / 1000, 2)} s` : `${fmt(value, 0)} ms`
}
export function pct(value: number | null | undefined) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  return `${fmt(value, 0)}%`
}
export function date(value: string | undefined) {
  if (!value) return '—'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}
export const statusLabels: Record<string, string> = { running: '运行中', completed: '已完成', success: '成功', failed: '失败', error: '失败', cancelled: '已停止', interrupted: '已中断', incomplete: '未完整返回', active: '进行中', unavailable: '不可用', unknown: '未知', pending: '待处理', blocked: '等待确认' }
export const protocolLabels: Record<string, string> = { chat_completions: 'Chat Completions', responses: 'Responses', anthropic: 'Anthropic' }

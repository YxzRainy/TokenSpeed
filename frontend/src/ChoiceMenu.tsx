import { useEffect, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { flushSync } from 'react-dom'
import { Check, ChevronDown, Search } from 'lucide-react'
import { afterMotion } from './useContentMotion'
import { localAgentNames, type LocalAgent } from './localAgentMetrics'

type Choice<T extends string> = {
  id: T
  label: string
  hint?: string
  caption?: string
  detail?: string
}

type MenuProps<T extends string> = {
  className: string
  label: string
  value: T
  options: Choice<T>[]
  onChoose: (id: T) => void
  searchable?: boolean
}

export function ChoiceMenu<T extends string>({ className, label, value, options, onChoose, searchable }: MenuProps<T>) {
  const menu = useRef<HTMLDetailsElement>(null)
  const [query, setQuery] = useState('')
  const term = query.trim().toLowerCase()
  const filtered = term ? options.filter(item =>
    [item.id, item.caption, item.label, item.hint].some(text => text?.toLowerCase().includes(term))) : options
  const selected = options.find(option => option.id === value) ?? options[0]
  const position = () => {
    const root = menu.current
    if (!root?.open) return
    const panel = root.querySelector<HTMLElement>('.agent-choices')!
    // Arrow keys can reopen and focus a choice before the native toggle event.
    panel.inert = false
    const rect = root.getBoundingClientRect()
    const below = window.innerHeight - rect.bottom - 22
    const above = rect.top - 22
    const flip = below < Math.min(320, panel.scrollHeight) && above > below
    panel.classList.toggle('opens-up', flip)
    panel.style.maxHeight = Math.max(100, Math.min(490, flip ? above : below)) + 'px'
    const left = rect.right - panel.offsetWidth
    panel.style.left = Math.min(window.innerWidth - panel.offsetWidth - 12, Math.max(12, left)) - rect.left + 'px'
  }
  useEffect(() => {
    window.addEventListener('resize', position)
    return () => window.removeEventListener('resize', position)
  }, [])
  const keydown = (event: KeyboardEvent<HTMLDetailsElement>) => {
    const root = event.currentTarget
    if (event.target instanceof HTMLInputElement) {
      if (event.nativeEvent.isComposing || event.key === 'Home' || event.key === 'End') return
      // The browser would clear a search input before the menu's exit starts.
      if (event.key === 'Escape') {
        event.preventDefault()
        return
      }
      if (event.key === 'Enter') {
        event.preventDefault()
        root.querySelector('button')?.click()
        return
      }
    }
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
    event.preventDefault()
    // Reopening with an arrow can beat the previous exit. Focus must be
    // calculated against the new, unfiltered DOM, even in the same event.
    const choices = root.open ? filtered : options
    if (!root.open && query) flushSync(() => setQuery(''))
    const buttons = [...root.querySelectorAll<HTMLButtonElement>('button')]
    if (!buttons.length) return
    const active = buttons.indexOf(document.activeElement as HTMLButtonElement)
    if (active === 0 && event.key === 'ArrowUp' && searchable) {
      root.querySelector('input')?.focus()
      return
    }
    const index = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1
      : active === -1 ? Math.max(0, choices.findIndex(option => option.id === value))
      : (active + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length
    root.open = true
    position()
    buttons[index].focus()
  }
  if (!selected) return null
  return <details ref={menu} data-popover className={className} onKeyDown={keydown} onToggle={event => {
    const root = event.currentTarget
    const panel = root.querySelector<HTMLElement>('.agent-choices')!
    if (!root.open) {
      // Keep the filtered height until the menu has left the screen.
      if (query) afterMotion(panel, () => { if (!root.open) setQuery('') })
      return
    }
    if (query) flushSync(() => setQuery(''))
    position()
    const current = panel.querySelector<HTMLElement>('button:focus, button[aria-pressed=true]')
    panel.scrollTop = current ? Math.max(0, current.offsetTop - panel.clientHeight / 2) : 0
    if (searchable && !window.matchMedia('(pointer: coarse)').matches && !panel.querySelector('button:focus'))
      panel.querySelector('input')?.focus({ preventScroll: true })
  }}>
    <summary aria-label={label} title={selected.detail || selected.label}><span className="choice-value">{selected.caption || selected.label}</span><ChevronDown size={16} /></summary>
    <div className="agent-choices" role="group" aria-label={label}>
      {searchable && <label className="choice-search">
        <Search size={15} />
        <input type="search" aria-label="搜索会话" placeholder="会话名称、ID 或模型" value={query}
          onChange={event => {
            setQuery(event.target.value)
            event.target.closest('.agent-choices')?.scrollTo(0, 0)
          }} />
      </label>}
      {!filtered.length && <p className="choice-empty">没有匹配的会话</p>}
      {filtered.map(option => <button type="button" key={option.id} aria-pressed={option.id === value}
        title={option.detail} onClick={() => {
          const root = menu.current!
          root.open = false
          root.querySelector('summary')?.focus({ preventScroll: true })
          onChoose(option.id)
        }}>
        <span className="choice-label">{option.caption && <b>{option.caption}</b>}{option.label}</span>
        {option.hint && <small>{option.hint}</small>}
        <span className="choice-tick">{option.id === value && <Check size={16} />}</span>
      </button>)}
    </div>
  </details>
}

export function SessionMenu({ agent, sessions, value, onChoose, follow = '跟随最近活动' }: {
  agent: LocalAgent; sessions: { id: string; title?: string; model: string; hint: string }[]; value: string; onChoose: (id: string) => void; follow?: string
}) {
  if (!sessions.length) return null
  const active = sessions.some(session => session.id === value) ? value : ''
  const options = sessions.map(({ id, title, model, hint }) => {
    const shortId = agent === 'codex' ? id.slice(0, 8) : id.slice(-8)
    if (title) return { id, caption: title, label: model, hint, detail: `${title} · ${id}` }
    return { id, caption: `ID · ${shortId}`, label: model, hint, detail: id }
  })
  return <ChoiceMenu searchable={sessions.length > 1} label={`选择 ${localAgentNames[agent]} 会话`} value={active} onChoose={onChoose}
    className={`picker session-filter${active ? ' is-filtered' : ''}`}
    options={[{ id: '', label: follow }, ...options]} />
}

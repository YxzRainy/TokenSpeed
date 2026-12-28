import { createContext, useContext, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import type { ReactElement, ReactNode } from 'react'
import { LoaderCircle, X } from 'lucide-react'
import { afterMotion, reducedMotion } from './useContentMotion'

const Exiting = createContext(false)

// Keep the actual panel until its exit finishes, including when a save or a
// selection closes it. The outgoing panel releases focus and input immediately.
export function Overlay({ children }: { children: ReactElement | false | null | undefined }) {
  const host = useRef<HTMLDivElement>(null)
  const [last, setLast] = useState<{ content: ReactElement; key: number } | null>(null)
  const [session, setSession] = useState(0)
  const open = !!children

  useLayoutEffect(() => {
    if (children) setLast({ content: children, key: session })
  }, [children, session])

  useLayoutEffect(() => {
    if (open) return
    const layer = host.current?.firstElementChild
    if (!layer) return
    const surface = layer.querySelector(':scope > .modal') ?? layer
    // A quick reopen may reverse a drawer, but a cancelled draft must never
    // become the initial value of the next editor.
    if (surface.querySelector('form, input, select, textarea')) setSession(key => key + 1)
    return afterMotion(surface, () => setLast(null))
  }, [open])

  if (!children && !last) return null
  // A page in transition establishes a containing block for fixed descendants.
  return createPortal(<div className="overlay-host" ref={host} inert={!children}>
    <Exiting.Provider key={open ? session : last?.key} value={!open}>{children || last?.content}</Exiting.Provider>
  </div>, document.body)
}

export function ModalFrame({ title, onClose, children, busy = false, className = '' }: { title: string; onClose: () => void; children: ReactNode; busy?: boolean; className?: string }) {
  const titleId = useId()
  const exiting = useContext(Exiting)
  const ref = useRef<HTMLDivElement>(null)
  const closeRef = useRef(onClose)
  const busyRef = useRef(busy)
  closeRef.current = onClose
  busyRef.current = busy
  useLayoutEffect(() => {
    if (exiting) return
    const previous = document.activeElement as HTMLElement | null
    const visibleControls = () => [...(ref.current?.querySelectorAll<HTMLElement>(
      'button, input, select, textarea, a[href], summary, [tabindex="0"]'
    ) || [])].filter(el => !el.matches(':disabled, [tabindex="-1"]')
      && !el.closest('[inert], details:not([open]) > :not(summary)') && el.getClientRects().length > 0)
    visibleControls()[0]?.focus()
    const keydown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !busyRef.current) closeRef.current()
      if (event.key !== 'Tab') return
      const controls = visibleControls(), first = controls[0], last = controls.at(-1)
      // WebKit can skip implicit button stops. Keep native Tab handling inside date/time fields.
      for (const el of controls) {
        if (el.matches('button:not([tabindex]), a:not([tabindex])')) el.tabIndex = 0
      }
      const current = document.activeElement
      if (!controls.includes(current as HTMLElement) || current === (event.shiftKey ? first : last)) {
        event.preventDefault()
        const target = event.shiftKey ? last : first
        target?.focus()
      }
    }
    const overflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    document.addEventListener('keydown', keydown)
    return () => { document.body.style.overflow = overflow; document.removeEventListener('keydown', keydown); previous?.focus({ preventScroll: true }) }
  }, [exiting])
  return <div className="modal-backdrop" onMouseDown={event => {
    if (event.target === event.currentTarget && !busy) onClose()
  }}>
    <div className={`modal ${className}`} ref={ref} role="dialog" aria-modal="true" aria-labelledby={titleId}
      onFocus={event => {
        const target = event.target
        if (target.matches(':focus-visible') && !target.closest('.modal-header')) {
          target.scrollIntoView({ block: 'nearest' })
        }
      }}>
      <div className="modal-header">
        <h2 id={titleId}>{title}</h2>
        <button type="button" className="icon-button" aria-label="关闭窗口" disabled={busy} onClick={onClose}><X size={20} /></button>
      </div>
      {children}
    </div>
  </div>
}

export function SubmitFooter({ label, busy, disabled, error, onClose }: {
  label: string; busy: boolean; disabled?: boolean; error: string; onClose: () => void
}) {
  const footer = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (error) footer.current?.scrollIntoView({ block: 'nearest', behavior: reducedMotion() ? 'instant' : 'smooth' })
  }, [error])
  return <div className="modal-footer" ref={footer}>
    {error && <p className="inline-error form-error" role="alert">{error}</p>}
    <div className="inline-actions">
      <button type="button" className="button" disabled={busy} onClick={onClose}>取消</button>
      <button type="submit" className="button primary" disabled={busy || disabled} aria-busy={busy}>
        {busy && <LoaderCircle className="spin" size={16} />}<span>{label}</span>
      </button>
    </div>
  </div>
}

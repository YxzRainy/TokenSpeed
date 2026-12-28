import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { reducedMotion } from './useContentMotion'

const easing = 'cubic-bezier(0.22, 1, 0.36, 1)'
const exitDuration = 92
const enterDuration = 205

export function usePageTransition<Page extends string>(initialPage: Page, section: (page: Page) => string) {
  // Keep the entrance with its destination. Even a batched A → B → A must
  // release the exit effect when React commits the last requested page.
  const [view, setView] = useState<{ page: Page; enter?: { id: number; started: number } }>({ page: initialPage })
  const { page } = view
  const [target, setTarget] = useState(initialPage)
  const contentRef = useRef<HTMLElement>(null)
  const displayed = useRef(initialPage)
  const requested = useRef(initialPage)
  const sequence = useRef(0)
  const leaving = useRef(false)
  const animation = useRef<Animation | null>(null)

  const finish = useCallback((motion: Animation, id: number) => {
    if (sequence.current !== id || animation.current !== motion) return
    motion.cancel()
    animation.current = null
  }, [])

  const navigate = useCallback((next: Page) => {
    if (requested.current === next) return
    requested.current = next
    setTarget(next)
    const node = contentRef.current
    const local = section(next) === section(displayed.current)
    // Another destination during exit only changes the pending target. Restarting
    // the exit at low opacity would leave an empty page on a burst of clicks.
    if (leaving.current && !local && !reducedMotion()) return
    leaving.current = false
    const id = ++sequence.current
    const started = performance.now()
    if ((local && next !== displayed.current) || !node || reducedMotion() || typeof node.animate !== 'function') {
      animation.current?.cancel()
      animation.current = null
      displayed.current = next
      setView({ page: next })
      return
    }

    // Continue from the visible frame when navigation interrupts an animation.
    const style = getComputedStyle(node)
    const from = { opacity: style.opacity, transform: style.transform }

    if (next === displayed.current) {
      animation.current?.cancel()
      const motion = node.animate([from, { opacity: 1, transform: 'translateY(0)' }], { duration: 145, easing, fill: 'both' })
      animation.current = motion
      void motion.finished.then(() => finish(motion, id)).catch(() => {})
      return
    }

    const swap = () => {
      if (sequence.current !== id) return
      leaving.current = false
      displayed.current = requested.current
      setView({ page: requested.current, enter: { id, started } })
    }
    const duration = Math.round(exitDuration * Number(from.opacity))
    if (duration < 16) return swap()
    leaving.current = true
    animation.current?.cancel()
    const exit = node.animate([from, { opacity: 0, transform: 'translateY(-3px)' }],
      { duration, easing: 'ease-in', fill: 'both' })
    animation.current = exit
    void exit.finished.then(swap).catch(() => {})
  }, [finish, section])

  const previousPage = useRef(page)
  useLayoutEffect(() => {
    if (section(previousPage.current) !== section(page)) window.scrollTo(0, 0)
    previousPage.current = page
    const { enter } = view
    const node = contentRef.current
    if (!enter || enter.id !== sequence.current || !node) return
    animation.current?.cancel()
    animation.current = null
    // A long render or a suspended tab can consume the entire transition.
    // Never start a second wait on an already late page.
    const elapsed = performance.now() - enter.started
    const duration = Math.min(enterDuration, exitDuration + enterDuration - elapsed)
    if (duration < 50 || reducedMotion()) return
    const motion = node.animate([{ opacity: 0, transform: 'translateY(5px)' }, { opacity: 1, transform: 'none' }],
      { duration, easing, fill: 'both' })
    animation.current = motion
    void motion.finished.then(() => finish(motion, enter.id)).catch(() => {})
  }, [view, page, finish, section])

  useEffect(() => () => {
    sequence.current += 1
    animation.current?.cancel()
  }, [])

  return { page, target, navigate, contentRef }
}

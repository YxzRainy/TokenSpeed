import { useLayoutEffect, useRef } from 'react'

export const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches

// A parent's exit must not wait for a spinner inside it. A quick reversal or
// a change to reduced motion can cancel the transition instead of finishing it.
export function afterMotion(node: Element, callback: () => void) {
  const motions = node.getAnimations?.() ?? []
  if (!motions.length) {
    callback()
    return
  }
  let cancelled = false
  void Promise.allSettled(motions.map(motion => motion.finished)).then(() => {
    if (!cancelled) callback()
  })
  return () => { cancelled = true }
}

// The key represents a choice, never a reading or a polling timestamp.
export function useContentMotion<T extends HTMLElement = HTMLDivElement>(
  choice: string | boolean | null,
  from = 'translateY(4px)',
  selector?: string,
  resize = false,
) {
  const ref = useRef<T>(null)
  const previous = useRef(choice)
  const lastHeight = useRef(0)

  // Remember the actual on-screen height, even during an interrupted transition.
  // A data refresh updates the measurement but never starts a transition.
  useLayoutEffect(() => {
    if (!resize || !ref.current || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(([entry]) => {
      lastHeight.current = entry.borderBoxSize[0]?.blockSize ?? entry.target.getBoundingClientRect().height
    })
    observer.observe(ref.current)
    return () => observer.disconnect()
  }, [resize])

  useLayoutEffect(() => {
    const old = previous.current
    previous.current = choice
    const root = ref.current
    if (old === choice || old === null || choice === null || !root?.animate
      || reducedMotion()) return
    const items = selector ? [...root.querySelectorAll(selector)] : [root]
    const motions = items.map(item => item.animate([
      { transform: from, opacity: .42 },
      { transform: 'none', opacity: 1 },
    ], { duration: 200, easing: 'cubic-bezier(.22,1,.36,1)' }))
    if (resize && lastHeight.current) {
      // A modal can still be scaling in. Measure its layout, not that transform.
      const height = root.offsetHeight
      if (Math.abs(height - lastHeight.current) > 2) {
        motions.push(root.animate([
          { height: `${lastHeight.current}px`, overflow: 'clip' },
          { height: `${height}px`, overflow: 'clip' },
        ], { duration: 245, easing: 'cubic-bezier(.32,.1,.23,1)' }))
      }
    }
    return () => motions.forEach(motion => motion.cancel())
  }, [choice, from, selector, resize])

  return ref
}

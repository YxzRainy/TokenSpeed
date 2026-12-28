import { reducedMotion } from './useContentMotion'
import { cloneElement, useLayoutEffect, useRef, useState } from 'react'
import type { HTMLAttributes, ReactElement, ReactNode } from 'react'

interface DisclosureProps {
  className: string
  children: [ReactElement<HTMLAttributes<HTMLElement>>, ...ReactNode[]]
  open?: boolean
  onOpenChange?: (open: boolean) => void
  lazy?: boolean
  action?: ReactNode
}

// A fractional track follows late responses and changes in line wrapping.
// Keep <details> open until the reverse playback completes.
export function Disclosure({ className, children: [summary, ...body], open, onOpenChange, lazy, action }: DisclosureProps) {
  const [local, setLocal] = useState(false)
  const [retained, setRetained] = useState(false)
  const expanded = open ?? local
  const visible = expanded || retained
  const panel = useRef<HTMLDivElement>(null)
  const motion = useRef<Animation | null>(null)
  const turn = className === 'conversation-row'

  useLayoutEffect(() => {
    const node = panel.current
    if (!node || !visible) return
    const duration = turn ? 310 : 230
    const time = Number(motion.current?.currentTime)
    // play() at the end of its range rewinds. A second press before the
    // first paint should leave the row exactly where it is.
    const atTarget = motion.current && (expanded ? time >= duration : time <= 0)
    if (atTarget || !node.animate || reducedMotion()) {
      motion.current?.cancel()
      node.style.removeProperty('overflow')
      motion.current = null
      setRetained(expanded)
      return
    }

    setRetained(true)
    const start: Keyframe = { gridTemplateRows: '0fr', opacity: 0 }
    if (turn) start.transform = 'translateY(-5px)'
    const animation = motion.current ?? node.animate([start, { gridTemplateRows: '1fr', opacity: 1 }],
      { duration, easing: 'cubic-bezier(.32,.1,.23,1)', fill: 'both' })
    if (!motion.current && !expanded) animation.currentTime = duration
    node.style.overflow = 'clip'
    motion.current = animation
    animation.playbackRate = expanded ? 1 : -1.35
    animation.play()
    animation.onfinish = () => {
      motion.current = null
      animation.cancel()
      node.style.removeProperty('overflow')
      if (!expanded) setRetained(false)
    }
    return () => { animation.onfinish = null }
  }, [expanded, turn, visible])

  return <details className={className} open={visible}>
    {cloneElement(summary, {
      'aria-expanded': expanded,
      onClick(event) {
        event.preventDefault()
        if (open == null) setLocal(!expanded)
        onOpenChange?.(!expanded)
      },
    })}
    {action && visible && <div className="fold-action" inert={!expanded}>{action}</div>}
    {(!lazy || visible) && <div ref={panel} className="fold" inert={!expanded}
      onFocusCapture={({ target, currentTarget }) => {
        // A fast Tab can get ahead of the expanding track.
        if (motion.current && target.matches(':focus-visible')
          && target.getBoundingClientRect().bottom > currentTarget.getBoundingClientRect().bottom) {
          motion.current.finish()
        }
      }}>
      <div className="fold-content">{body}</div>
    </div>}
  </details>
}

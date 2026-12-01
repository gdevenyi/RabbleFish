import { type ReactNode, type RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

export function resolvePopoverAnchor(anchor: HTMLElement, fallback: HTMLElement | null | undefined): HTMLElement | null {
  if (anchor.isConnected) return anchor
  if (fallback?.isConnected) return fallback
  return null
}

/**
 * True when a pointer event outside the popover should close it.
 * Only the live trigger `anchor` is exempt — never `fallbackAnchorRef`, which may wrap
 * other interactive header controls (such as inline rename or collapse buttons).
 */
export function isPopoverOutsideClick(target: Node | null, popover: HTMLElement | null, anchor: HTMLElement): boolean {
  if (!popover || !target) return false
  if (popover.contains(target)) return false
  if (anchor.isConnected && anchor.contains(target)) return false
  return true
}

/**
 * A small panel in fixed position next to an anchor element, so that a narrow
 * Collapsed column does not clip it. Escape or a click outside closes it.
 */
export function Popover({
  anchor,
  fallbackAnchorRef,
  repositionKey,
  onClose,
  children,
  label,
}: {
  anchor: HTMLElement
  fallbackAnchorRef?: RefObject<HTMLElement | null>
  /** Changing this triggers a synchronous reposition (e.g. switching popover mode). */
  repositionKey?: string | number
  onClose: () => void
  children: ReactNode
  label: string
}) {
  const ref = useRef<HTMLDivElement>(null)
  const [pos, setPos] = useState({ left: 0, top: 0 })

  const resolveAnchor = useCallback((): HTMLElement | null => resolvePopoverAnchor(anchor, fallbackAnchorRef?.current), [anchor, fallbackAnchorRef])

  const reposition = useCallback(() => {
    const target = resolveAnchor()
    if (!target) {
      onClose()
      return
    }
    const a = target.getBoundingClientRect()
    const w = ref.current?.offsetWidth ?? 260
    const h = ref.current?.offsetHeight ?? 160
    const left = Math.max(8, Math.min(a.left, window.innerWidth - w - 8))
    const top = Math.max(8, Math.min(a.bottom + 4, window.innerHeight - h - 8))
    setPos((prev) => (prev.left === left && prev.top === top ? prev : { left, top }))
  }, [resolveAnchor, onClose])

  useLayoutEffect(() => {
    reposition()
  }, [reposition, repositionKey])

  useLayoutEffect(() => {
    const el = ref.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(reposition)
    ro.observe(el)
    if (anchor.isConnected && anchor !== el) ro.observe(anchor)
    const fallback = fallbackAnchorRef?.current
    if (fallback && fallback !== el && fallback !== anchor) ro.observe(fallback)
    return () => ro.disconnect()
  }, [anchor, reposition, fallbackAnchorRef])

  useEffect(() => {
    const down = (e: PointerEvent) => {
      if (isPopoverOutsideClick(e.target as Node | null, ref.current, anchor)) onClose()
    }
    const key = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    document.addEventListener('pointerdown', down)
    document.addEventListener('keydown', key)
    window.addEventListener('resize', reposition)
    window.addEventListener('scroll', reposition, true)
    return () => {
      document.removeEventListener('pointerdown', down)
      document.removeEventListener('keydown', key)
      window.removeEventListener('resize', reposition)
      window.removeEventListener('scroll', reposition, true)
    }
  }, [anchor, onClose, reposition])

  // A portal, so that no parent clips it. React events still bubble to the parent
  // component, so stop click and keydown here (a Collapsed column expands on click, and
  // Timeline's scroll container listens for ArrowUp/PageUp/Home).
  return createPortal(
    <div
      ref={ref}
      className="tl-popover"
      role="dialog"
      aria-label={label}
      style={pos}
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => {
        if (e.key === 'Escape') onClose()
        e.stopPropagation()
      }}
    >
      {children}
    </div>,
    document.body,
  )
}

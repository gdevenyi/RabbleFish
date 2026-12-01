import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { Api } from '../api'
import { ColumnHeader, ColumnMenu, pinAction, popoverRepositionKey } from './ColumnHeader'
import { coalesceSpans, Overview } from './Overview'
import { isPopoverOutsideClick, resolvePopoverAnchor } from './Popover'
import { initialState, reduceAll, type Segment, type Speaker } from './state'
import { DISMISSED_STORAGE_KEY, readDismissedMerges, saveDismissedMerge, Timeline, visibleSegmentRange, visibleTicks } from './Timeline'
import { buildTimeScale, type Fold } from './timeScale'

const makeSeg = (id: string, start: number, end: number): Segment => ({
  id,
  sourceKey: 'mon',
  speakerId: 'mon#1',
  start,
  end,
  text: id,
  words: [],
  lang: 'en',
})

describe('visibleSegmentRange', () => {
  it('returns the exact slice matching linear visibility scan, including long earlier segments', () => {
    const segs = [
      makeSeg('short-early', 0, 2),
      makeSeg('very-long', 3, 120),
      makeSeg('mid-1', 10, 12),
      makeSeg('mid-2', 50, 55),
      makeSeg('late-1', 150, 155),
      makeSeg('late-2', 300, 305),
    ]
    const prefixMaxEnd: number[] = []
    let m = 0
    for (const s of segs) {
      m = Math.max(m, s.end)
      prefixMaxEnd.push(m)
    }
    const scale = buildTimeScale(
      segs.map((s) => ({ start: s.start, end: s.end })),
      310,
      { pxPerSec: 18 },
    )
    for (const [yMin, yMax] of [
      [-100, 500],
      [1000, 1800],
      [2000, 3000],
      [5000, 6000],
    ]) {
      const [lo, hi] = visibleSegmentRange(segs, prefixMaxEnd, scale, yMin, yMax)
      const got = segs
        .slice(lo, hi)
        .filter((s) => scale.y(s.end) + 200 >= yMin)
        .map((s) => s.id)
      const expected = segs.filter((s) => scale.y(s.end) + 200 >= yMin && scale.y(s.start) <= yMax).map((s) => s.id)
      expect(got).toEqual(expected)
    }
  })

  it('handles empty segment lists', () => {
    const scale = buildTimeScale([], 10, { pxPerSec: 18 })
    expect(visibleSegmentRange([], [], scale, 0, 100)).toEqual([0, 0])
  })
})

describe('visibleTicks', () => {
  function naiveTicks(folds: readonly Fold[], viewFrom: number, viewTo: number, minor: number, now: number): number[] {
    const out: number[] = []
    let fi = 0
    const startT = Math.max(0, Math.floor(viewFrom / minor) * minor - 10 * minor)
    const endT = Math.min(now, viewTo + 10 * minor)
    for (let t = startT; t <= endT; t += minor) {
      while (fi < folds.length && folds[fi].end <= t) fi++
      if (fi >= folds.length || t <= folds[fi].start) out.push(t)
    }
    return out
  }

  it('matches linear tick scan across aligned, unaligned, multiple, and boundary folds', () => {
    const folds: Fold[] = [
      { start: 10, end: 50, silence: 46, y: 100 }, // exact multiples on both ends
      { start: 63, end: 117, silence: 60, y: 256 }, // unaligned on both ends
      { start: 150, end: 205, silence: 61, y: 612 }, // start aligned, end unaligned
      { start: 235, end: 300, silence: 71, y: 938 }, // start unaligned, end aligned
    ]
    for (const minor of [10, 30, 60]) {
      for (const [viewFrom, viewTo, now] of [
        [0, 350, 350],
        [75, 180, 350], // viewFrom inside a fold
        [0, 120, 90], // now inside a fold
        [200, 320, 310],
      ]) {
        expect(visibleTicks(folds, viewFrom, viewTo, minor, now)).toEqual(naiveTicks(folds, viewFrom, viewTo, minor, now))
      }
    }
  })

  it('jumps directly past a very long visible silence fold without stepping through it', () => {
    // 1e12 seconds: stepping t += 10 would require 1e11 iterations and hang.
    const hugeEnd = 1e12 + 3
    const folds: Fold[] = [{ start: 13, end: hugeEnd, silence: 1e12 + 6, y: 130 }]
    expect(visibleTicks(folds, 0, 1e12 + 20, 10, 1e12 + 20)).toEqual([0, 10, 1e12 + 10, 1e12 + 20])
  })

  it('preserves fold-end boundary ticks under float division overshoot and terminates at precision limits', () => {
    // 0.14 / 0.01 === 14.000000000000002; naive Math.ceil would skip the 0.14 boundary tick.
    const ticks = visibleTicks([{ start: 0.05, end: 0.14, silence: 0.09, y: 0 }], 0, 0.16, 0.01, 0.16)
    expect(ticks).toContain(0.14)
    expect(ticks).not.toContain(0.06)
    expect(ticks).not.toContain(0.13)
    expect(visibleTicks([], 0, 100, Infinity, 100)).toEqual([])
    for (const hugeStart of [1e17, 1e18]) {
      const huge = visibleTicks([], hugeStart, hugeStart + 100, 10, hugeStart + 100)
      expect(huge.length).toBeGreaterThan(0)
      expect(huge.length).toBeLessThanOrEqual(2)
      expect(huge.every((t, i) => i === 0 || t > huge[i - 1])).toBe(true)
    }
  })
})

describe('coalesceSpans', () => {
  it('merges adjacent and sub-pixel spans to bound Overview bars', () => {
    const segs = Array.from({ length: 2000 }, (_, i) => ({ start: i * 3, end: i * 3 + 2 }))
    const total = 6000
    const coalesced = coalesceSpans(segs, total / 400)
    expect(coalesced.length).toBeLessThanOrEqual(400)
    expect(coalesced[0].start).toBe(0)
    expect(coalesced[coalesced.length - 1].end).toBe(5999)
  })

  it('keeps widely separated spans distinct', () => {
    const spans = coalesceSpans(
      [
        { start: 0, end: 5 },
        { start: 100, end: 110 },
      ],
      10,
    )
    expect(spans).toEqual([
      { start: 0, end: 5 },
      { start: 100, end: 110 },
    ])
  })
})

describe('dismissed merges storage', () => {
  function memoryStorage() {
    const data = new Map<string, string>()
    return {
      data,
      getItem: (k: string) => data.get(k) ?? null,
      setItem: (k: string, v: string) => {
        data.set(k, v)
      },
    }
  }

  it('bounds the number of stored sessions and reads legacy per-session keys', () => {
    const store = memoryStorage()
    store.setItem(`${DISMISSED_STORAGE_KEY}.999`, JSON.stringify(['a>b']))
    expect([...readDismissedMerges(999, store)]).toEqual(['a>b'])

    for (let i = 1; i <= 5; i++) saveDismissedMerge(i, `m${i}>t`, store, 3)
    const raw = JSON.parse(store.getItem(DISMISSED_STORAGE_KEY) ?? '{}')
    expect(Object.keys(raw)).toEqual(['3', '4', '5'])
    expect([...readDismissedMerges(1, store)]).toEqual([])
    expect([...readDismissedMerges(5, store)]).toEqual(['m5>t'])
  })

  it('never throws when localStorage raises QuotaExceededError', () => {
    const broken = {
      getItem: () => {
        throw new Error('SecurityError')
      },
      setItem: () => {
        throw new Error('QuotaExceededError')
      },
    }
    expect([...readDismissedMerges(100, broken)]).toEqual([])
    expect(() => saveDismissedMerge(100, 'a>b', broken)).not.toThrow()
  })
})

const stubApi: Api = {
  startSession: async () => {},
  stopSession: async () => {},
  renameSpeaker: async () => {},
  mergeSpeakers: async () => {},
  updateSource: async () => {},
}

describe('component SSR rendering', () => {
  it('aligns Overview lane bars to the exact `total` axis rather than ceil(total)', () => {
    const sp: Speaker = { id: 'mon#1', sourceKey: 'mon', label: 'Speaker 1', displayName: null, order: 0 }
    const seg = makeSeg('s1', 0, 1.5)
    const html = renderToStaticMarkup(
      createElement(Overview, {
        speakers: [sp],
        bySpeaker: new Map([['mon#1', [seg]]]),
        wide: new Set(['mon#1']),
        end: 1.5,
        view: { from: 0, to: 1.5 },
        following: true,
        headHeight: 92,
        onSeek: () => {},
      }),
    )
    expect(html).toContain('height:max(1px, 100%)')
    expect(html).not.toContain('height:max(1px, 75%)')
  })

  it('renders collapsed ColumnHeader with nested .tl-vname span inside .tl-expand-btn and sibling .tl-more button', () => {
    const sp: Speaker = { id: 'mon#1', sourceKey: 'mon', label: 'Speaker 1', displayName: 'Alice', order: 0 }
    const html = renderToStaticMarkup(
      createElement(ColumnHeader, {
        col: { sp, wide: false, pinned: false, active: false, x: 0 },
        width: 34,
        sp,
        api: stubApi,
        groups: [],
        onError: () => {},
        lastSpokeAt: 10,
        onTogglePin: () => {},
      }),
    )
    expect(html).not.toContain('role="button"')
    expect(html).not.toContain('tl-vname tl-expand-btn')
    expect(html).not.toContain('tl-expand-btn tl-vname')
    expect(html).toContain('<button type="button" class="tl-expand-btn" aria-label="Expand and pin Alice"><span class="tl-vname">Alice</span></button>')
    expect(html).toContain('class="tl-more"')
    expect(html).toContain('aria-label="Rename or merge Alice"')
  })

  it('updates ColumnMenu pin action label when a collapsed column auto-expands', () => {
    const sp: Speaker = { id: 'mon#1', sourceKey: 'mon', label: 'Speaker 1', displayName: 'Alice', order: 0 }
    const renderMenu = (col: { wide: boolean; pinned: boolean }) =>
      renderToStaticMarkup(
        createElement(ColumnMenu, {
          col,
          sp,
          api: stubApi,
          onError: () => {},
          last: '0:10',
          onTogglePin: () => {},
          onMerge: () => {},
          onDone: () => {},
        }),
      )
    expect(renderMenu({ wide: false, pinned: false })).toContain('>Expand and pin</button>')
    expect(renderMenu({ wide: true, pinned: false })).toContain('>Collapse</button>')
    expect(renderMenu({ wide: true, pinned: false })).not.toContain('>Expand and pin</button>')
    expect(renderMenu({ wide: true, pinned: true })).toContain('>Unpin</button>')
    expect(pinAction({ wide: false, pinned: false }).label).toBe('Expand and pin')
    expect(pinAction({ wide: true, pinned: false }).label).toBe('Collapse')
    expect(pinAction({ wide: true, pinned: true }).label).toBe('Unpin')
  })

  it('changes popoverRepositionKey when mode, wide, width, or x changes, and falls back when anchor disconnects', () => {
    const base = popoverRepositionKey('menu', { wide: false, x: 0 }, 34)
    expect(popoverRepositionKey('merge', { wide: false, x: 0 }, 34)).not.toBe(base)
    expect(popoverRepositionKey('menu', { wide: true, x: 0 }, 34)).not.toBe(base)
    expect(popoverRepositionKey('menu', { wide: false, x: 0 }, 240)).not.toBe(base)
    expect(popoverRepositionKey('menu', { wide: false, x: 120 }, 34)).not.toBe(base)

    const anchor = { isConnected: true } as HTMLElement
    const fallback = { isConnected: true } as HTMLElement
    expect(resolvePopoverAnchor(anchor, fallback)).toBe(anchor)
    expect(resolvePopoverAnchor({ isConnected: false } as HTMLElement, fallback)).toBe(fallback)
    expect(resolvePopoverAnchor({ isConnected: false } as HTMLElement, { isConnected: false } as HTMLElement)).toBeNull()

    const insideNode = {} as Node
    const anchorNode = {} as Node
    const headerNode = {} as Node
    const popEl = { contains: (n: Node | null) => n === insideNode } as unknown as HTMLElement
    const liveAnchor = { isConnected: true, contains: (n: Node | null) => n === anchorNode } as unknown as HTMLElement
    const detachedAnchor = { isConnected: false, contains: (n: Node | null) => n === anchorNode } as unknown as HTMLElement
    expect(isPopoverOutsideClick(insideNode, popEl, liveAnchor)).toBe(false)
    expect(isPopoverOutsideClick(anchorNode, popEl, liveAnchor)).toBe(false)
    expect(isPopoverOutsideClick(headerNode, popEl, liveAnchor)).toBe(true)
    // When anchor disconnects (e.g. collapsed column auto-expands), clicking the header closes the popover.
    expect(isPopoverOutsideClick(headerNode, popEl, detachedAnchor)).toBe(true)
    expect(isPopoverOutsideClick(anchorNode, popEl, detachedAnchor)).toBe(true)
  })

  it('renders Timeline safely even when accessing global localStorage throws SecurityError', () => {
    const orig = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
    Object.defineProperty(globalThis, 'localStorage', {
      configurable: true,
      get() {
        throw new Error('SecurityError')
      },
    })
    try {
      const state = reduceAll(initialState(), [
        {
          event: {
            type: 'session',
            state: 'started',
            started_at: 100,
            sources: [{ key: 'mon', description: 'Monitor', mode: 'diarize' }],
          },
          at: 100,
        },
        { event: { type: 'speaker', id: 'mon#1', source_key: 'mon', label: 'Speaker 1', display_name: null }, at: 100 },
        {
          event: {
            type: 'segment',
            id: 'mon/1',
            source_key: 'mon',
            speaker_id: 'mon#1',
            start: 0,
            end: 2,
            text: 'hello',
            words: [],
            lang: 'en',
          },
          at: 102,
        },
      ])
      const html = renderToStaticMarkup(createElement(Timeline, { state, clientNow: 105, api: stubApi, onError: () => {} }))
      expect(html).toContain('data-testid="timeline"')
      expect(html).toContain('hello')
    } finally {
      if (orig) Object.defineProperty(globalThis, 'localStorage', orig)
      else delete (globalThis as Record<string, unknown>).localStorage
    }
  })
})

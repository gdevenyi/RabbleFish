// The Timeline: one Column per Speaker, grouped by Source, time on the vertical axis
// (linear, with Silence folds), the Live edge at the bottom, and the Overview on the right.
import { type CSSProperties, Fragment, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { Api } from '../api'
import { COLLAPSED_PX, type ColumnInput, layoutColumns, type PinState, togglePin } from './columns'
import { ColumnHeader, type HeaderColumn, hueStyle } from './ColumnHeader'
import { buildModel, formatDuration, formatTime, liveEdge, nameOf, sourceMode } from './model'
import { Overview } from './Overview'
import { segmentBoxHeight } from './segmentBox'
import { type AppState, type Merge, type Segment, type Speaker, warningHint, warningLabel } from './state'
import { buildTimeScale, type Fold, type TimeScale } from './timeScale'
import './timeline.css'

const HEAD = 92 // header height in px (source group title + Column headers)
const GUTTER = 56
const TAIL = 150 // space below the Live edge, for the Partial text
const SCALES = [4, 8, 12, 18, 26, 36] // px per second
const DEFAULT_SCALE = 3
const FINALIZING_S = 3
export const MERGE_FADE_S = 6
const OVERSCAN_PX = 900
const FOLLOW_GAP_PX = 40 // the user left the Live edge when the gap is larger
const PARTIAL_MIN_W = 240
const SEGMENT_TAIL_PAD_PX = 200

export const DISMISSED_STORAGE_KEY = 'rabblefish.dismissedMerges'
export const MAX_DISMISSED_SESSIONS = 50

/**
 * Exact `[lo, hi)` slice of a Speaker's sorted Segments that may intersect `[yMin, yMax]`,
 * computed in O(log N) using the running maximum end time `prefixMaxEnd`.
 */
export function visibleSegmentRange(
  segs: readonly Segment[],
  prefixMaxEnd: readonly number[],
  scale: TimeScale,
  yMin: number,
  yMax: number,
): [number, number] {
  const n = segs.length
  if (n === 0) return [0, 0]
  let lo = 0
  let hi = n
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (scale.y(prefixMaxEnd[mid]) + SEGMENT_TAIL_PAD_PX < yMin) lo = mid + 1
    else hi = mid
  }
  const startIdx = lo
  hi = n
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (scale.y(segs[mid].start) <= yMax) lo = mid + 1
    else hi = mid
  }
  return [startIdx, lo]
}

/**
 * Gutter tick timestamps in the visible window (with margin), jumping directly past any
 * silence folds so a long visible fold never iterates across folded time.
 */
export function visibleTicks(folds: readonly Fold[], viewFrom: number, viewTo: number, minor: number, now: number): number[] {
  const out: number[] = []
  if (!(minor > 0) || !Number.isFinite(minor) || !Number.isFinite(now)) return out
  const startK = Math.max(0, Math.floor(viewFrom / minor) - 10)
  const startT = startK * minor
  const endT = Math.min(now, viewTo + 10 * minor)
  if (!Number.isFinite(startT) || !Number.isFinite(endT) || startT > endT) return out
  let lo = 0
  let hi = folds.length
  while (lo < hi) {
    const mid = (lo + hi) >>> 1
    if (folds[mid].end <= startT) lo = mid + 1
    else hi = mid
  }
  let fi = lo
  for (let k = startK; ; ) {
    const t = k * minor
    if (t > endT) break
    while (fi < folds.length && folds[fi].end <= t) fi++
    if (fi < folds.length && t > folds[fi].start) {
      let nextK = Math.ceil(folds[fi].end / minor)
      if ((nextK - 1) * minor >= folds[fi].end) nextK--
      else if (nextK * minor < folds[fi].end) nextK++
      if (nextK <= k) nextK = k + 1
      fi++
      if (nextK === k || nextK * minor <= t) break
      k = nextK
      continue
    }
    out.push(t)
    const nextK = k + 1
    if (nextK === k || nextK * minor <= t) break
    k = nextK
  }
  return out
}

interface Col extends HeaderColumn {
  key: string
  kind: 'speaker' | 'merged' | 'pending'
  sourceKey: string
  x: number
  w: number
}

interface Group {
  key: string
  description: string
  x: number
  w: number
  cols: Col[]
}

export const Timeline = memo(function Timeline({
  state,
  clientNow,
  api,
  onError,
}: {
  state: AppState
  clientNow: number
  api: Api
  onError: (e: unknown) => void
}) {
  const model = useMemo(() => buildModel(state), [state])
  const now = liveEdge(state, clientNow)
  const running = state.session.state === 'started'

  const scrollRef = useRef<HTMLDivElement>(null)
  const expectedTop = useRef<number | null>(null)
  const pendingCenter = useRef<number | null>(null)
  const [scaleIdx, setScaleIdx] = useState(DEFAULT_SCALE)
  const [pins, setPins] = useState<Record<string, PinState>>({})
  const [follow, setFollow] = useState(true)
  const [port, setPort] = useState({ top: 0, height: 600, width: 900 })
  const [showTranslation, setShowTranslation] = useState(true)
  const [dismissed, dismiss] = useDismissedMerges(state.session.startedAt)

  // --- time axis ------------------------------------------------------------------
  const px = SCALES[scaleIdx]
  const spans = useMemo(
    () => [...model.segments.map((s) => ({ start: s.start, end: s.end })), ...Object.values(state.partials).map((p) => ({ start: p.since, end: p.audioTime }))],
    [model, state.partials],
  )
  const scale = useMemo(() => buildTimeScale(spans, now, { pxPerSec: px }), [spans, now, px])
  const bodyHeight = scale.height + TAIL

  // --- Columns --------------------------------------------------------------------
  const width = Math.max(200, port.width - GUTTER)
  const { groups, cols } = useMemo(() => {
    const recentMerges = state.merges.filter((m) => clientNow - m.receivedAt < MERGE_FADE_S)
    const inputs: ColumnInput[] = []
    const effPins: Record<string, PinState> = { ...pins }
    const draft: { key: string; description: string; cols: Omit<Col, 'x' | 'w' | 'wide' | 'pinned' | 'active'>[] }[] = []
    for (const g of model.groups) {
      const gcols: (typeof draft)[number]['cols'] = []
      // While a Source has Partial text, its most recent Speaker stays wide, so that the
      // Source group has room for the Partial text.
      let partialHolder: Speaker | undefined
      if (state.partials[g.key])
        for (const sp of g.speakers) if (!partialHolder || (model.lastSpokeAt.get(sp.id) ?? -1) > (model.lastSpokeAt.get(partialHolder.id) ?? -1)) partialHolder = sp
      for (const sp of g.speakers) {
        gcols.push({ key: sp.id, kind: 'speaker', sourceKey: g.key, sp })
        inputs.push({ id: sp.id, lastSpokeAt: model.lastSpokeAt.get(sp.id) ?? null, forceWide: sp === partialHolder })
      }
      for (const m of recentMerges) {
        const sp = state.speakers[m.from]
        if (!sp || sp.sourceKey !== g.key) continue
        const into = state.speakers[model.targets.get(m.from) ?? m.into]
        gcols.push({ key: `merged:${sp.id}`, kind: 'merged', sourceKey: g.key, sp, mergedInto: into })
        inputs.push({ id: `merged:${sp.id}`, lastSpokeAt: null })
        effPins[`merged:${sp.id}`] = 'collapsed'
      }
      // A merged Column fades out in its old place.
      gcols.sort((a, b) => a.sp.order - b.sp.order)
      if (g.speakers.length === 0) {
        // No Speaker yet: a provisional Column holds the Partial text of the Source.
        const sp: Speaker = { id: `pending:${g.key}`, sourceKey: g.key, label: 'No Speaker yet', displayName: null, order: -1 }
        gcols.push({ key: sp.id, kind: 'pending', sourceKey: g.key, sp })
        inputs.push({ id: sp.id, lastSpokeAt: null, forceWide: true })
      }
      draft.push({ key: g.key, description: g.description, cols: gcols })
    }
    const layout = new Map(layoutColumns(inputs, { now, width, pins: effPins }).map((l) => [l.id, l]))
    const wideCount = [...layout.values()].filter((l) => l.wide).length
    const collapsedCount = layout.size - wideCount
    const wideW = wideCount ? (width - collapsedCount * COLLAPSED_PX) / wideCount : 0
    let x = 0
    const groups: Group[] = draft.map((g) => {
      const gx = x
      const gcols = g.cols.map((c) => {
        const l = layout.get(c.key)!
        const w = l.wide ? wideW : COLLAPSED_PX
        const col: Col = { ...c, wide: l.wide, pinned: l.pinned, active: l.active, x, w }
        x += w
        return col
      })
      return { key: g.key, description: g.description, x: gx, w: x - gx, cols: gcols }
    })
    return { groups, cols: groups.flatMap((g) => g.cols) }
  }, [model, state.partials, state.merges, state.speakers, pins, clientNow, now, width])

  // --- scrolling and follow mode ---------------------------------------------------
  const programmaticScroll = useCallback((top: number) => {
    const el = scrollRef.current
    if (!el) return
    el.scrollTop = top
    expectedTop.current = el.scrollTop
  }, [])
  const measure = useCallback(() => {
    const el = scrollRef.current
    if (!el) return
    const top = el.scrollTop
    const height = el.clientHeight
    const w = el.clientWidth
    setPort((prev) => (prev.top === top && prev.height === height && prev.width === w ? prev : { top, height, width: w }))
  }, [])

  useLayoutEffect(() => {
    const el = scrollRef.current
    if (!el) return
    measure()
    const ro = new ResizeObserver(measure)
    ro.observe(el)
    return () => ro.disconnect()
  }, [measure])

  useLayoutEffect(() => {
    const el = scrollRef.current
    if (!el) return
    if (pendingCenter.current !== null && !follow) programmaticScroll(scale.y(pendingCenter.current) - (el.clientHeight - HEAD) / 2)
    pendingCenter.current = null
    if (follow) {
      const target = el.scrollHeight - el.clientHeight
      if (Math.abs(el.scrollTop - target) > 1) programmaticScroll(target)
    }
    measure()
  }, [bodyHeight, follow, scale, programmaticScroll, measure])

  const onScroll = () => {
    const el = scrollRef.current!
    measure()
    if (expectedTop.current !== null && Math.abs(el.scrollTop - expectedTop.current) < 2) return
    expectedTop.current = null
    const gap = el.scrollHeight - el.scrollTop - el.clientHeight
    if (gap >= FOLLOW_GAP_PX && follow) setFollow(false)
    // Follow again only when the user scrolled all the way down.
    if (gap < 2 && !follow) setFollow(true)
  }
  // The user moves up: stop following at once, so that the next tick does not pull back.
  const userIntent = () => {
    expectedTop.current = null
    if (follow) setFollow(false)
  }
  const scrollToTime = useCallback(
    (t: number) => {
      const el = scrollRef.current
      if (!el) return
      programmaticScroll(scale.y(t) - (el.clientHeight - HEAD) / 2)
      setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < FOLLOW_GAP_PX)
      measure()
    },
    [scale, programmaticScroll, measure],
  )
  const jumpToLive = () => {
    setFollow(true)
    const el = scrollRef.current
    if (el) programmaticScroll(el.scrollHeight - el.clientHeight)
  }
  const zoom = (d: number) => {
    const next = Math.min(SCALES.length - 1, Math.max(0, scaleIdx + d))
    if (next === scaleIdx) return
    const el = scrollRef.current
    if (el) pendingCenter.current = scale.time(el.scrollTop + (el.clientHeight - HEAD) / 2)
    setScaleIdx(next)
  }

  // --- visible range ----------------------------------------------------------------
  const viewFrom = scale.time(port.top)
  const viewTo = scale.time(port.top + port.height - HEAD)
  const yMin = port.top - OVERSCAN_PX
  const yMax = port.top + port.height + OVERSCAN_PX
  const visible = (s: { start: number; end: number }) => scale.y(s.end) + SEGMENT_TAIL_PAD_PX >= yMin && scale.y(s.start) <= yMax

  // --- gutter ticks -------------------------------------------------------------------
  const [minor, major] = px >= 18 ? [10, 30] : px >= 8 ? [30, 60] : [60, 300]
  const ticks = useMemo(() => visibleTicks(scale.folds, viewFrom, viewTo, minor, now), [scale.folds, viewFrom, viewTo, minor, now])

  const finalizingFrom = Math.min(now - FINALIZING_S, ...Object.values(state.partials).map((p) => p.since))
  const columnSpeakers = useMemo(() => cols.filter((c) => c.kind === 'speaker'), [cols])
  const overviewSpeakers = useMemo(() => columnSpeakers.map((c) => c.sp), [columnSpeakers])
  const overviewWide = useMemo(() => new Set(columnSpeakers.filter((c) => c.wide).map((c) => c.sp.id)), [columnSpeakers])
  const overviewView = useMemo(() => ({ from: viewFrom, to: viewTo }), [viewFrom, viewTo])

  const mergeStats = useMemo(() => {
    const counts = new Map<string, number>()
    const firstStart = new Map<string, number>()
    for (const s of model.segments) {
      counts.set(s.speakerId, (counts.get(s.speakerId) ?? 0) + 1)
      if (!firstStart.has(s.speakerId)) firstStart.set(s.speakerId, s.start)
    }
    return { counts, firstStart }
  }, [model.segments])

  const merges = state.merges.filter((m) => !dismissed.has(mergeKey(m)))
  const empty = groups.length === 0

  return (
    <div className="tl-root">
      <div className="tl-toolbar">
        <span className="tl-zoom" role="group" aria-label="Zoom">
          Zoom
          <button onClick={() => zoom(-1)} disabled={scaleIdx === 0} title="Zoom out (fewer px per second)" aria-label="Zoom out">
            −
          </button>
          <button onClick={() => zoom(1)} disabled={scaleIdx === SCALES.length - 1} title="Zoom in (more px per second)" aria-label="Zoom in">
            +
          </button>
          <small>{px} px/s</small>
        </span>
        <label>
          <input type="checkbox" checked={showTranslation} onChange={(e) => setShowTranslation(e.target.checked)} /> Translation
        </label>
        <span className={`tl-follow ${follow && running ? 'on' : ''}`} data-testid="follow-state">
          {!running ? '' : follow ? 'Following the Live edge' : 'Follow is off'}
        </span>
      </div>
      <div className="tl-main">
        <div
          className="tl-scroll"
          ref={scrollRef}
          onScroll={onScroll}
          onWheel={(e) => e.deltaY < 0 && userIntent()}
          onKeyDown={(e) => {
            if (e.target instanceof HTMLElement && /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return
            if (['ArrowUp', 'PageUp', 'Home'].includes(e.key)) userIntent()
          }}
          tabIndex={0}
          data-testid="timeline"
        >
          <div className="tl-head" style={{ height: HEAD }}>
            <div className="tl-gutter tl-gutter-head">time</div>
            <div className="tl-groups">
              {groups.map((g) => {
                const st = state.sourceStatus[g.key]
                const warning = st?.warning ?? null
                return (
                  <div key={g.key} className={`tl-group${warning ? ' tl-group-warn' : ''}`} style={{ width: g.w }} data-testid="source-group">
                    <div
                      className="tl-group-title"
                      title={`${g.description} (${g.key})${st?.message ? `: ${st.message}` : ''}${warning ? `\n${warningHint(warning)}` : ''}`}
                    >
                      {st && <span className={`tl-status tl-status-${st.state}`} aria-label={`Source status: ${st.state}`} />}
                      <span className="tl-group-name">{g.description}</span>
                      {warning && (
                        <span className="tl-warn" data-testid="column-warning" title={warningHint(warning)}>
                          {warningLabel(warning)}
                        </span>
                      )}
                    </div>
                    <div className="tl-group-row">
                      {g.cols.map((c) =>
                        c.kind === 'pending' ? (
                          <div key={c.key} className="tl-hcell tl-wide tl-pending-head" style={{ width: c.w }}>
                            <span className="tl-name">No Speaker yet</span>
                            {warning ? (
                              <small className="tl-sub tl-sub-warn" title={warningHint(warning)}>
                                {warning === 'muted' ? 'The Source is muted: no audio' : 'No sound from this Source'}
                              </small>
                            ) : (
                              <small className="tl-sub">Partial text of this Source shows here</small>
                            )}
                          </div>
                        ) : (
                          <ColumnHeader
                            key={c.key}
                            col={c}
                            width={c.w}
                            sp={c.sp}
                            api={api}
                            groups={model.groups}
                            onError={onError}
                            lastSpokeAt={model.lastSpokeAt.get(c.sp.id)}
                            onTogglePin={() => setPins((p) => togglePin(p, { id: c.sp.id, wide: c.wide, pinned: c.pinned, active: c.active }))}
                          />
                        ),
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          </div>

          <div className="tl-body" style={{ height: bodyHeight }}>
            <div className="tl-gutter tl-axis">
              {ticks.map((t) => (
                <div key={t} className={t % major === 0 ? 'tl-tick tl-tick-major' : 'tl-tick'} style={{ top: scale.y(t) }}>
                  {t % major === 0 && formatTime(t)}
                </div>
              ))}
              {scale.folds.map((f) => (
                <div key={f.start} className="tl-fold-label" style={{ top: f.y, height: scale.y(f.end) - f.y }} title={`Silence fold: ${formatTime(f.start)}–${formatTime(f.end)}`}>
                  <span>{formatTime(f.start)}</span>
                  <span>{formatTime(f.end)}</span>
                </div>
              ))}
              {model.overlaps.bands.filter(visible).map((b) => (
                <div key={b.start} className="tl-gutter-overlap" style={{ top: scale.y(b.start), height: Math.max(3, scale.y(b.end) - scale.y(b.start)) }} />
              ))}
              {running && (
                <div className="tl-live-label" style={{ top: scale.y(now) }}>
                  {formatTime(now)}
                </div>
              )}
            </div>

            <div className="tl-cols" style={{ left: GUTTER }}>
              {cols.map((c) => {
                const expandable = c.kind === 'speaker' && !c.wide
                const expand = () => setPins((p) => togglePin(p, { id: c.sp.id, wide: c.wide, pinned: c.pinned, active: c.active }))
                return (
                  <div
                    key={c.key}
                    className={`tl-col ${c.wide ? 'tl-wide' : 'tl-collapsed'} tl-col-${c.kind}`}
                    style={{ ...hueStyle(c.sp), left: c.x, width: c.w }}
                    data-testid="column"
                    data-speaker={c.sp.id}
                    data-wide={c.wide}
                    role={expandable ? 'button' : undefined}
                    tabIndex={expandable ? 0 : undefined}
                    aria-label={expandable ? `Expand and pin ${nameOf(c.sp)}` : undefined}
                    onClick={expandable ? expand : undefined}
                    onKeyDown={
                      expandable
                        ? (e) => {
                            if (e.key === 'Enter' || e.key === ' ') {
                              e.preventDefault()
                              expand()
                            }
                          }
                        : undefined
                    }
                    title={expandable ? `${nameOf(c.sp)}: click to expand and pin` : undefined}
                  />
                )
              })}

              {scale.folds.map((f) => (
                <div key={f.start} className="tl-fold" style={{ top: f.y, height: scale.y(f.end) - f.y }} data-testid="silence-fold">
                  Silence {formatDuration(f.silence)}
                </div>
              ))}

              {model.overlaps.bands.filter(visible).map((b) => (
                <div
                  key={b.start}
                  className="tl-overlap"
                  style={{ top: scale.y(b.start), height: Math.max(3, scale.y(b.end) - scale.y(b.start)) }}
                  title="Overlapping speech"
                  data-testid="overlap-band"
                />
              ))}

              {columnSpeakers.map((c) => {
                const list = model.bySpeaker.get(c.sp.id)
                if (!list || list.length === 0) return null
                const maxEnds = model.prefixMaxEnd.get(c.sp.id)!
                const [lo, hi] = visibleSegmentRange(list, maxEnds, scale, yMin, yMax)
                const items = []
                for (let i = lo; i < hi; i++) {
                  const s = list[i]
                  if (scale.y(s.end) + SEGMENT_TAIL_PAD_PX < yMin) continue
                  if (c.wide) {
                    const top = scale.y(s.start)
                    items.push(
                      <SegmentBox
                        key={s.id}
                        seg={s}
                        x={c.x}
                        w={c.w}
                        top={top}
                        height={scale.y(s.end) - top}
                        room={
                          i + 1 < list.length
                            ? scale.y(list[i + 1].start) - top - 2
                            : state.partials[c.sourceKey] // do not run under the Partial text
                              ? scale.y(now) + 4 - top
                              : Infinity
                        }
                        hue={hueStyle(c.sp)}
                        overlap={model.overlaps.ids.has(s.id)}
                        switchFrom={model.switchFrom.get(s.id) ?? null}
                        translation={showTranslation ? state.translations[s.id] : undefined}
                        mergedFrom={s.speakerId !== c.sp.id ? state.speakers[s.speakerId] : undefined}
                      />,
                    )
                  } else {
                    items.push(
                      <div
                        key={s.id}
                        className="tl-mark"
                        style={{ ...hueStyle(c.sp), left: c.x + 9, width: c.w - 18, top: scale.y(s.start), height: Math.max(3, scale.y(s.end) - scale.y(s.start)) }}
                      />,
                    )
                  }
                }
                return items
              })}

              {running && (
                <>
                  <div className="tl-finalizing" style={{ top: scale.y(finalizingFrom), height: scale.y(now) - scale.y(finalizingFrom) }} data-testid="finalizing">
                    finalizing…
                  </div>
                  <div className="tl-live" style={{ top: scale.y(now) }} data-testid="live-edge" />
                </>
              )}

              {groups.map((g) => {
                // Partial text sits just below the Live edge, across its Source group, like a
                // live caption: it has no Speaker yet, and it must not cover final Segments.
                // A dashed bracket on the left of the group marks the audio time that it covers.
                const p = state.partials[g.key]
                if (!p) return null
                const w = Math.min(width, Math.max(g.w - 6, PARTIAL_MIN_W))
                const x = Math.max(0, Math.min(g.x + 3, width - w))
                const from = scale.y(p.since)
                const diarized = sourceMode(state, g.key) !== 'single'
                return (
                  <Fragment key={g.key}>
                    <div className="tl-partial-span" style={{ left: g.x + 1, top: from, height: Math.max(4, scale.y(now) - from) }} />
                    <div
                      className="tl-partial"
                      style={{ left: x, width: w, top: scale.y(now) + 6 }}
                      data-testid="partial"
                      title={`Partial text of ${g.description}, ${formatTime(p.since)}–${formatTime(p.audioTime)}. It is not final${diarized ? ', and its Speaker is not known yet' : ''}.`}
                    >
                      <div className="tl-meta">
                        <span className="tl-partial-tag">Partial</span>
                        <span>
                          {g.description}
                          {diarized ? ' · Speaker not known yet' : ''} · since {formatTime(p.since)}
                        </span>
                      </div>
                      <div className="tl-partial-text">
                        <span>{p.text}</span>
                      </div>
                    </div>
                  </Fragment>
                )
              })}
            </div>
          </div>
          {empty && (
            <div className="tl-empty">
              {running ? 'Waiting for speech…' : 'No Session yet. Select the Sources, then push Start.'}
            </div>
          )}
        </div>

        {merges.length > 0 && (
          <div className="tl-notices" style={{ top: HEAD + 8 }}>
            {merges.map((m) => (
              <MergeNotice
                key={mergeKey(m)}
                merge={m}
                state={state}
                count={mergeStats.counts.get(m.from) ?? 0}
                firstStart={mergeStats.firstStart.get(m.from)}
                onShow={scrollToTime}
                onDismiss={() => dismiss(mergeKey(m))}
              />
            ))}
          </div>
        )}

        {!follow && (
          <button className="tl-jump" onClick={jumpToLive} data-testid="jump-to-live">
            ↓ Jump to live ({formatTime(now)})
          </button>
        )}
      </div>
      <Overview
        speakers={overviewSpeakers}
        bySpeaker={model.bySpeaker}
        wide={overviewWide}
        end={now}
        view={overviewView}
        following={follow}
        headHeight={HEAD}
        onSeek={scrollToTime}
      />
    </div>
  )
})

function SegmentBox({
  seg,
  x,
  w,
  top,
  height,
  room,
  hue,
  overlap,
  switchFrom,
  translation,
  mergedFrom,
}: {
  seg: Segment
  x: number
  w: number
  top: number
  /** Height of the speech in px (linear time). */
  height: number
  /** Space down to the next Segment of the Column, in px. The box grows to fit its text up to there. */
  room: number
  hue: CSSProperties
  overlap: boolean
  switchFrom: string | null
  translation: { text: string; targetLang: string } | undefined
  mergedFrom: Speaker | undefined
}) {
  const { min, max, thin } = segmentBoxHeight(height, room)
  return (
    <div
      className={`tl-seg ${switchFrom ? 'tl-switch' : ''} ${overlap ? 'tl-seg-overlap' : ''} ${thin ? 'tl-seg-thin' : ''}`}
      style={{ ...hue, left: x + 3, width: w - 6, top, minHeight: min, maxHeight: max }}
      title={`${formatTime(seg.start)}–${formatTime(seg.end)}${seg.lang ? ` · ${seg.lang}` : ' · language not detected'}\n${seg.text}${translation ? `\n→ ${translation.text}` : ''}`}
      data-testid="segment"
      tabIndex={-1}
    >
      <div className="tl-meta">
        <span className="tl-time">{formatTime(seg.start)}</span>
        {seg.lang && <span className="tl-lang" data-testid="lang-tag">{seg.lang}</span>}
        {switchFrom && (
          <span className="tl-switch-badge" data-testid="language-switch">
            Language switch {switchFrom.toUpperCase()} → {seg.lang!.toUpperCase()}
          </span>
        )}
        {mergedFrom && <span className="tl-from" title={`This Segment was in the Column of ${nameOf(mergedFrom)} before a Merge`}>from {nameOf(mergedFrom)}</span>}
      </div>
      <div className="tl-text">{seg.text}</div>
      {translation && (
        <div className="tl-tr" data-testid="translation">
          <span className="tl-lang">{translation.targetLang}</span> {translation.text}
        </div>
      )}
    </div>
  )
}

function mergeKey(m: Merge) {
  return `${m.from}>${m.into}`
}

function MergeNotice({
  merge,
  state,
  count,
  firstStart,
  onShow,
  onDismiss,
}: {
  merge: Merge
  state: AppState
  count: number
  firstStart: number | undefined
  onShow: (t: number) => void
  onDismiss: () => void
}) {
  const from = nameOf(state.speakers[merge.from])
  const into = nameOf(state.speakers[merge.into])
  return (
    <div className="tl-notice" role="status" data-testid="merge-notice">
      <b>Merge:</b> {from} joined {into}. {count === 1 ? 'Its Segment is' : `Its ${count} Segments are`} now in the Column of {into}, and the Column of {from} closed.
      {firstStart !== undefined && <button onClick={() => onShow(firstStart)}>Show {formatTime(firstStart)}</button>}
      <button onClick={onDismiss} aria-label="Dismiss">
        Dismiss
      </button>
    </div>
  )
}

type StorageLike = Pick<Storage, 'getItem' | 'setItem'>

function defaultStorage(): StorageLike | undefined {
  try {
    return typeof localStorage === 'undefined' ? undefined : localStorage
  } catch {
    return undefined
  }
}

function sessionStorageKey(startedAt: number | null): string {
  return String(startedAt ?? 'none')
}

function readAllDismissed(storage: StorageLike | undefined): Record<string, string[]> {
  if (!storage) return {}
  try {
    const raw = JSON.parse(storage.getItem(DISMISSED_STORAGE_KEY) ?? '{}')
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {}
    const out: Record<string, string[]> = {}
    for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
      if (Array.isArray(v)) out[k] = v.filter((x): x is string => typeof x === 'string')
    }
    return out
  } catch {
    return {}
  }
}

export function readDismissedMerges(startedAt: number | null, storage: StorageLike | undefined = defaultStorage()): Set<string> {
  const id = sessionStorageKey(startedAt)
  const fromMap = readAllDismissed(storage)[id] ?? []
  let legacy: string[] = []
  if (storage) {
    try {
      const raw = JSON.parse(storage.getItem(`${DISMISSED_STORAGE_KEY}.${id}`) ?? '[]')
      if (Array.isArray(raw)) legacy = raw.filter((x): x is string => typeof x === 'string')
    } catch {
      // Ignore corrupt or blocked storage.
    }
  }
  return new Set<string>([...legacy, ...fromMap])
}

export function saveDismissedMerge(
  startedAt: number | null,
  key: string,
  storage: StorageLike | undefined = defaultStorage(),
  maxSessions: number = MAX_DISMISSED_SESSIONS,
): void {
  if (!storage) return
  const id = sessionStorageKey(startedAt)
  const map = readAllDismissed(storage)
  const existing = new Set<string>(map[id] ?? [])
  existing.add(key)
  // Move this Session to the end so eviction drops the oldest Sessions first.
  delete map[id]
  map[id] = [...existing]
  const keys = Object.keys(map)
  while (keys.length > maxSessions) {
    const oldest = keys.shift()!
    delete map[oldest]
  }
  try {
    storage.setItem(DISMISSED_STORAGE_KEY, JSON.stringify(map))
  } catch {
    // Storage quota exceeded or disabled: keep working in memory.
  }
}

/** Dismissed Merge notices, kept per Session in bounded localStorage (and in memory if storage fails). */
function useDismissedMerges(startedAt: number | null): [Set<string>, (key: string) => void] {
  const [set, setDismissed] = useState<Set<string>>(() => readDismissedMerges(startedAt))
  useEffect(() => {
    setDismissed(readDismissedMerges(startedAt))
  }, [startedAt])
  const dismiss = useCallback(
    (key: string) => {
      setDismissed((prev) => {
        if (prev.has(key)) return prev
        const next = new Set(prev)
        next.add(key)
        return next
      })
      saveDismissedMerge(startedAt, key)
    },
    [startedAt],
  )
  return [set, dismiss]
}

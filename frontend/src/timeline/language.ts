// Language switch: a change in the detected language between Segments of the same
// Speaker. Segments with no language (`lang: null`) do not start or end a switch.
// The input uses the Speaker after Merges, so a Merge computes the switches again.
import type { Segment } from './state'

/**
 * Returns a map from Segment id to the previous language of the same Speaker for every
 * Segment that starts a Language switch.
 * @param segments Segments sorted by start time.
 * @param speakerOf The Speaker of a Segment after Merges.
 */
export function languageSwitchMap(segments: Segment[], speakerOf: (s: Segment) => string): Map<string, string> {
  const last = new Map<string, string>()
  const out = new Map<string, string>()
  for (const s of segments) {
    if (!s.lang) continue
    const sp = speakerOf(s)
    const prev = last.get(sp)
    if (prev && prev !== s.lang) out.set(s.id, prev)
    last.set(sp, s.lang)
  }
  return out
}

/**
 * Returns the ids of the Segments that start a Language switch.
 * @param segments Segments sorted by start time.
 * @param speakerOf The Speaker of a Segment after Merges.
 */
export function languageSwitches(segments: Segment[], speakerOf: (s: Segment) => string): Set<string> {
  return new Set(languageSwitchMap(segments, speakerOf).keys())
}

import type { JourneyOption, JourneyResult, LiveArrival } from './types'

const identity = (value: { vehicle_id?: string | null; registration?: string | null }) =>
  (value.registration || value.vehicle_id || '').trim().toUpperCase()

// Keep a recently matched card during a partial search only when the new
// stop board still identifies the same bus and ordered direction.
export function retainConfirmedJourneyCards(previous: JourneyResult | null, next: JourneyResult, now = Date.now()): JourneyResult {
  if (!previous || !next.live_matching_partial || previous.origin !== next.origin ||
      previous.destination !== next.destination || next.live_stop_board?.status !== 'available') return next
  const oldRows = previous.live_stop_board?.arrivals ?? []
  const newRows = next.live_stop_board.arrivals ?? []
  const samePattern = (a: LiveArrival, b: LiveArrival) => {
    const pattern = (row: LiveArrival) => row.route_mapping?.stop_sequence?.map(stop => stop.local_stop_id).join('|')
    return a.route_mapping?.confidence === 'VERIFIED' && b.route_mapping?.confidence === 'VERIFIED' &&
      !!pattern(a) && pattern(a) === pattern(b) && a.route_id === b.route_id
  }
  const planKey = (option: JourneyOption) =>
    [option.live_first_leg?.route_id, option.journey_type, option.interchange || option.alight_stop || ''].join('|')
  const existing = new Set(next.options.filter(option => option.live_first_leg).map(planKey))
  const retained: JourneyOption[] = []
  for (const option of previous.options) {
    const leg = option.live_first_leg
    if (!leg || existing.has(planKey(option))) continue
    const id = identity(leg)
    const matchedAt = option.previous_live_match_at || previous.retrieved_at
    const matchedMs = matchedAt ? Date.parse(matchedAt) : NaN
    if (!id || !Number.isFinite(matchedMs) || now - matchedMs > 45_000 || now < matchedMs) continue
    const oldRow = oldRows.find(row => identity(row) === id && row.route_id === leg.route_id)
    const newRow = newRows.find(row => identity(row) === id && row.route_id === leg.route_id)
    if (!oldRow || !newRow || !samePattern(oldRow, newRow) || (newRow.feed_age_seconds ?? Infinity) > 90) continue
    const arrival = Date.parse(newRow.predicted_arrival || '')
    const oldArrival = Date.parse(oldRow.predicted_arrival || '')
    if (!Number.isFinite(arrival) || !Number.isFinite(oldArrival) || arrival < now || Math.abs(arrival - oldArrival) > 30_000) continue
    if (option.transfers > 0 && arrival > oldArrival) {
      const interchange = Date.parse(option.journey_estimate?.first_leg_arrival_at || '')
      const onward = Date.parse(option.legs?.[1]?.scheduled?.departure_at || '')
      const transfer = option.legs?.[0]?.transfer_after
      const required = (transfer?.minimum_change_seconds ?? 180) + (transfer?.walk_minutes ?? 0) * 60
      if (!Number.isFinite(interchange) || !Number.isFinite(onward) ||
          interchange + (arrival - oldArrival) + required * 1000 > onward) continue
    }
    const eta = Math.max(0, Math.round((arrival - now) / 1000))
    const legs = option.legs?.map((item, index) => index === 0 && item.live?.vehicles
      ? { ...item, live: { ...item.live, vehicles: item.live.vehicles.map(vehicle =>
          ({ ...vehicle, boarding_eta_seconds: eta })) } } : item)
    retained.push({ ...option, previous_live_match_at: matchedAt, legs,
      live_first_leg: { ...leg, boarding_eta_seconds: eta, next_buses: [] } })
    existing.add(planKey(option))
  }
  if (!retained.length) return next
  const live = next.options.filter(option => option.live_first_leg)
  const scheduled = next.options.filter(option => !option.live_first_leg)
  return { ...next, options: [...live, ...retained, ...scheduled].slice(0, 5) }
}

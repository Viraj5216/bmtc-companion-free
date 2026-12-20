import { useState } from 'react'
import { AnimatePresence, motion, useReducedMotion } from 'framer-motion'
import { ArrowRight, BusFront, ChevronDown, Clock3, Footprints } from 'lucide-react'
import type { DownstreamGuarantee, JourneyOption } from '../lib/types'

const clock = (value?: string | null) => {
  if (!value) return '—'
  const gtfsMatch = value.match(/^(\d{1,2}):(\d{2})(?::\d{2})?$/)
  if (gtfsMatch) {
    const hours = Number(gtfsMatch[1]) % 24
    const minutes = Number(gtfsMatch[2])
    const synthetic = new Date(Date.UTC(2026, 0, 1, hours, minutes))
    return synthetic.toLocaleTimeString('en-IN', { hour: 'numeric', minute: '2-digit', timeZone: 'UTC' })
  }
  const date = new Date(value)
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleTimeString('en-IN', { hour: 'numeric', minute: '2-digit', timeZone: 'Asia/Kolkata' })
}

const istDateKey = (date: Date) =>
  new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit' }).format(date)

function serviceDayLabel(iso?: string | null, nowMs = Date.now()): string | null {
  if (!iso) return null
  const date = new Date(iso)
  if (Number.isNaN(date.valueOf())) return null
  const targetDay = istDateKey(date)
  const todayDay = istDateKey(new Date(nowMs))
  if (targetDay === todayDay) return null
  const tomorrowDay = istDateKey(new Date(nowMs + 86_400_000))
  if (targetDay === tomorrowDay) return 'Tomorrow'
  return date.toLocaleDateString('en-IN', { day: 'numeric', month: 'short', timeZone: 'Asia/Kolkata' })
}

function downstreamText(proof: DownstreamGuarantee) {
  const target=proof.display_target || proof.target_stop || 'the destination'
  const board=proof.boarding_stop || 'the boarding stop'
  if (proof.guarantee === 'serves_all_matching_variants' && proof.claim_allowed) {
    const count=proof.remaining_variant_count ?? 0
    return 'All ' + count + ' matching variants serve ' + target + ' after ' + board + '.'
  }
  if (proof.guarantee === 'serves_some_matching_variants') {
    const names=proof.nonserving_variants?.map(item => item.long_name || item.route_label).filter(Boolean).join(', ')
    return 'Some matching variants skip ' + target + (names ? ' (' + names + ')' : '') + '. Check the destination board before boarding.'
  }
  if (proof.guarantee === 'does_not_serve_target') return 'No matching variant serves ' + target + ' after ' + board + '.'
  return 'The live bus route variants do not yet establish whether it serves ' + target + '.'
}

export function JourneyCard({ option, index = 0 }: { option: JourneyOption; index?: number }) {
  const [expanded, setExpanded] = useState(false)
  const reducedMotion = useReducedMotion()
  const allArrivals = option.live?.arrivals ?? []
  const allVehicles = option.live?.vehicles ?? []
  const arrivals = allArrivals.filter((item) => item.trip_id_mapping === 'VERIFIED')
  const vehicles = allVehicles.filter((item) => item.trip_id_mapping === 'VERIFIED')
  const hasValidatedLive = option.live?.status === 'available' && (arrivals.length > 0 || vehicles.length > 0)
  const hasRouteLevelLive = option.classification === 'route_level_live' || option.classification === 'partially_live'
  const duration = option.scheduled?.duration_seconds
  const departureValue = option.scheduled?.departure_at || option.scheduled?.departure_time
  const arrivalValue = option.scheduled?.arrival_at || option.scheduled?.arrival_time
  const departureDay = serviceDayLabel(option.scheduled?.departure_at)
  const arrivalDay = serviceDayLabel(option.scheduled?.arrival_at)
  const stopSequence = option.stop_sequence ?? []
  const routeCode = (option.route_name ?? option.route_id ?? 'BMTC').split(/\s+/)[0]
  const liveFirstLeg = option.live_first_leg && option.legs?.[0]?.classification === 'route_level_live'
    ? option.legs[0] : null
  const boardingEtaSeconds = liveFirstLeg?.live?.vehicles?.[0]?.boarding_eta_seconds ?? option.live_first_leg?.boarding_eta_seconds
  const hasBoardingEta = typeof boardingEtaSeconds === 'number' && Number.isFinite(boardingEtaSeconds)
  const confirmedFeedMinuteEta = liveFirstLeg?.live?.vehicles?.[0]?.boarding_eta_source_unit === 'minutes' || option.live_first_leg?.boarding_eta_source_unit === 'minutes'
  const estimatedRideMinutes = liveFirstLeg?.live?.estimate_minutes_from_next_stop
  const journeyType = option.journey_type ?? (option.final_walk ? 'ride_walk' : undefined)
  const alightStop = option.alight_stop || option.final_walk?.from_stop.name || option.legs?.[0]?.destination?.name
  const journeyTypeLabel = journeyType === 'direct'
    ? 'Direct'
    : journeyType === 'ride_walk'
      ? `Ride to ${alightStop || 'stop'}, walk about ${option.walking_distance_m ?? option.final_walk?.distance_m ?? '—'} m (straight-line)`
      : journeyType === 'transfer'
        ? `Transfer · ${option.interchange || option.legs?.[0]?.destination?.name || 'interchange'}`
        : 'Path not verified'
  const nextBuses = option.live_first_leg?.next_buses ?? []
  const nextBusMinutes = nextBuses
    .map(bus => bus.boarding_eta_seconds)
    .filter((seconds): seconds is number => typeof seconds === 'number' && Number.isFinite(seconds))
    .map(seconds => Math.ceil(seconds / 60))

  return (
    <motion.article
      className="journey-card"
      initial={reducedMotion ? false : { opacity: 0, y: 15 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.34, delay: index * 0.06 }}
    >
      <div className="journey-topline">
        <div className="route-mark"><BusFront size={19} aria-hidden="true" /><span>{routeCode}</span></div>
        <div className="journey-chips">
          <span className={`status-chip ${hasValidatedLive || hasRouteLevelLive ? 'status-live' : 'status-scheduled'}`}>
            {(hasValidatedLive || hasRouteLevelLive) && <span className="status-dot" aria-hidden="true" />}
            {hasValidatedLive ? 'Live · trip verified' : hasRouteLevelLive ? 'Live · trip unknown' : 'Scheduled'}
          </span>
        </div>
      </div>

      <div className="journey-title-row">
        <div className="route-title-group">
          <h3>{option.route_name || option.route_id || 'BMTC service'}</h3>
          <p>{option.origin?.name} <ArrowRight size={14} aria-hidden="true" /> {option.destination?.name}</p>
        </div>
        <span className="transfer-tag">{journeyTypeLabel}</span>
      </div>

      <div className="time-grid">
        <div className="time-block">
          <span className="eyebrow">{liveFirstLeg ? hasBoardingEta ? 'LIVE ETA AT BOARDING STOP' : 'LIVE BUS NEAR START' : 'SCHEDULED DEPARTURE'}</span>
          <strong className={liveFirstLeg && hasBoardingEta ? 'live-eta-value' : undefined}>{liveFirstLeg ? hasBoardingEta ? boardingEtaSeconds < 60 ? 'Arriving now' : `About ${Math.ceil(boardingEtaSeconds / 60)} min` : liveFirstLeg.route_name : <>{clock(departureValue)}{departureDay && <small className="schedule-day-tag">{departureDay}</small>}</>}</strong>
          {option.live_first_leg && nextBusMinutes.length > 0 && <small>Next: {nextBusMinutes.join(', ')} min</small>}
          <span>{liveFirstLeg ? `${option.origin?.name}${hasBoardingEta ? confirmedFeedMinuteEta ? ' · live feed ETA' : ' · provisional feed ETA' : ` · ${option.live_first_leg?.distance_to_origin_m ?? '—'} m away`}` : option.origin?.name}</span>
        </div>
        <div className="time-arrow" aria-hidden="true"><span /></div>
        <div className="time-block"><span className="eyebrow">{liveFirstLeg ? journeyType === 'ride_walk' ? 'ESTIMATED ARRIVAL · BUS + WALK' : journeyType === 'transfer' ? 'SCHEDULED ARRIVAL · IF CONNECTION WORKS' : 'ESTIMATED ARRIVAL · TIMETABLE RUNNING TIME' : 'SCHEDULED ARRIVAL'}</span><strong>{clock(arrivalValue)}{arrivalDay && arrivalDay !== departureDay && <small className="schedule-day-tag">{arrivalDay}</small>}</strong><span>{option.destination?.name}</span>{liveFirstLeg && journeyType === 'direct' && <small>Estimate only · not a live destination prediction</small>}{option.guidance?.arrives_tomorrow && <small className="arrival-tomorrow">Arrives tomorrow</small>}</div>
        <div className="duration-block"><Clock3 size={15} aria-hidden="true" /><span>{journeyType === 'ride_walk' ? `~${estimatedRideMinutes ?? '—'} min by bus + ${option.walking_minutes ?? option.final_walk?.walk_minutes ?? '—'} min walk estimate` : liveFirstLeg ? journeyType === 'transfer' ? `~${estimatedRideMinutes ?? '—'} min to interchange · estimate` : `~${estimatedRideMinutes ?? '—'} min · scheduled running-time estimate` : typeof duration === 'number' ? `${Math.round(duration / 60)} min` : 'Duration unavailable'}</span></div>
      </div>
      {option.final_walk && <div className="journey-final-walk"><Footprints size={16} aria-hidden="true" /><span>Alight at <strong>{option.final_walk.from_stop.name}</strong>; walk about {option.final_walk.distance_m} m straight-line (about {option.final_walk.walk_minutes} min) to {option.final_walk.to_stop.name}. Pedestrian path, crossings and flyovers are not verified.</span></div>}
      {liveFirstLeg && <details className="journey-data-note"><summary>Live and journey details</summary>
        {(option.live_first_leg?.registration || option.live_first_leg?.vehicle_id) && <p>{option.live_first_leg.registration ? `Plate · ${option.live_first_leg.registration}` : `Vehicle ID · ${option.live_first_leg.vehicle_id}`}</p>}
        {nextBuses.length > 0 && <p>Next buses: {nextBuses.map(bus => `${bus.registration || bus.vehicle_id || 'Bus'}${typeof bus.boarding_eta_seconds === 'number' ? ` · ${Math.ceil(bus.boarding_eta_seconds / 60)} min` : ''}`).join('; ')}</p>}
        {option.live_first_leg?.direction_towards && <p>Feed destination: {option.live_first_leg.direction_towards}. Direction matched to one exact ordered timetable pattern; this bus’s trip is not identified.</p>}
        <p>{journeyType === 'transfer' ? `${hasBoardingEta && !confirmedFeedMinuteEta ? 'The route ETA is provisional. ' : ''}Timing to the interchange uses scheduled running times. A scheduled connection is not guaranteed.` : `${hasBoardingEta && !confirmedFeedMinuteEta ? 'The route ETA is provisional. ' : ''}Arrival time uses a timetable running-time estimate, not a live destination prediction.`}</p>
        {option.downstream_guarantees?.map((proof,index) => <p key={(proof.display_target || proof.target_stop || 'target') + index}>{downstreamText(proof)}</p>)}
      </details>}

      {(option.legs?.length ?? 0) > 1 && (
        <div className="journey-legs" aria-label="Scheduled transfer legs">
          {option.legs!.map((leg, legIndex) => {
            const legTripLive = leg.live_identity_verified === true && leg.live?.status === 'available'
            const legRouteLive = leg.classification === 'route_level_live' && leg.live?.status === 'available'
            const legUnverified = leg.live?.status === 'available' && !legTripLive && !legRouteLive
            const waitMinutes = legIndex > 0 && option.legs?.[legIndex - 1]?.scheduled?.arrival_at && leg.scheduled?.departure_at
              ? Math.max(0, Math.round((Date.parse(leg.scheduled.departure_at) - Date.parse(option.legs[legIndex - 1].scheduled!.arrival_at!)) / 60_000)) : null
            return <div className="journey-leg" key={`${leg.route_id}-${leg.trip_id ?? legIndex}`}>
              <div className="journey-leg-heading"><strong>{leg.route_name || leg.route_id}</strong><span className={`leg-status ${legTripLive || legRouteLive ? 'leg-status-live' : legUnverified ? 'leg-status-unverified' : ''}`}>{legTripLive ? 'Live' : legRouteLive ? 'Live · trip unknown' : legUnverified ? 'Unverified' : 'Scheduled'}</span></div>
              {legRouteLive && liveFirstLeg ? <div className="journey-leg-times"><span>{leg.origin.name}</span><ArrowRight size={14} aria-hidden="true" /><span>{leg.destination.name} · est. arrival {clock(leg.live?.estimated_transfer_arrival_at)}</span></div> : <div className="journey-leg-times"><span>{clock(leg.scheduled?.departure_at || leg.scheduled?.departure_time)} · {leg.origin.name}</span><ArrowRight size={14} aria-hidden="true" /><span>{clock(leg.scheduled?.arrival_at || leg.scheduled?.arrival_time)} · {leg.destination.name}</span></div>}
              {leg.transfer_after?.type === 'walk' ? <div className="journey-leg-wait walk-transfer"><Footprints size={15} aria-hidden="true" /><span>Walk about {leg.transfer_after.walk_minutes ?? 0} min ({leg.transfer_after.distance_m ?? 0} m straight-line) to {leg.transfer_after.to_stop_name || leg.destination.name}</span></div> : legRouteLive && leg.transfer_after?.wait_seconds != null ? <small className="journey-leg-wait">About {Math.ceil(leg.transfer_after.wait_seconds / 60)} min scheduled wait</small> : waitMinutes !== null && <small className="journey-leg-wait">Wait about {waitMinutes} min</small>}
              {(leg.transfer_after?.next_bus_if_missed_minutes != null || leg.guidance?.last_bus_warning) && <details className="journey-data-note"><summary>Transfer details</summary>
                {leg.transfer_after?.next_bus_if_missed_minutes != null && <p>If missed, next {leg.transfer_after.next_bus_if_missed_route_name || 'bus'} in {leg.transfer_after.next_bus_if_missed_minutes} min.</p>}
                {leg.guidance?.last_bus_warning && <p>{leg.guidance.last_bus_warning}</p>}
              </details>}
              {leg.scheduled?.arrives_tomorrow && <small className="arrival-tomorrow">This leg arrives tomorrow.</small>}
            </div>
          })}
        </div>
      )}

      {option.transfers > 0 && <details className="journey-data-note"><summary>Timing and walking notes</summary><p>Transfer times are timetable estimates; connections are not guaranteed. Walking distances are straight-line estimates, not walking directions.</p></details>}

      {stopSequence.length > 0 && (
        <>
          <button className="timeline-toggle" type="button" aria-expanded={expanded} onClick={() => setExpanded((value) => !value)}>
            <span>{expanded ? 'Hide' : 'View'} {stopSequence.length} ordered stops</span>
            <ChevronDown size={16} className={expanded ? 'chevron-up' : ''} aria-hidden="true" />
          </button>
          <AnimatePresence initial={false}>
            {expanded && (
              <motion.div className="timeline-panel" initial={{ height: 0, opacity: 0 }} animate={{ height: 'auto', opacity: 1 }} exit={{ height: 0, opacity: 0 }} transition={{ duration: reducedMotion ? 0 : 0.24 }}>
                <ol className="stop-timeline">
                  {stopSequence.map((stop, stopIndex) => (
                    <li key={`${stop.id}-${stopIndex}`} className={`${stop.id === option.origin?.id ? 'timeline-origin' : ''} ${stop.id === option.destination?.id ? 'timeline-destination' : ''}`}>
                      <span className="timeline-node" aria-hidden="true" /><span>{stop.name}</span>
                      {(stop.id === option.origin?.id || stop.id === option.destination?.id) && <small>{stop.id === option.origin?.id ? 'Board' : 'Alight'}</small>}
                    </li>
                  ))}
                </ol>
                <p className="timeline-note">Stop order only; it does not show or verify the road taken.</p>
              </motion.div>
            )}
          </AnimatePresence>
        </>
      )}
    </motion.article>
  )
}

import type { ArrivalResult, JourneyType, LiveArrival } from '../lib/types'
import { journeyTypeLabel } from '../lib/journeyLabels'
import { formatClock } from '../lib/format'

type Language = 'en' | 'kn'

export function ArrivalPanel({ result, language, journeyMode = false }: { result: ArrivalResult; language: Language; journeyMode?: boolean }) {
  const isKn = language === 'kn'
  const arrivals = result.arrivals ?? []
  const arrivalIdentity=(item:typeof arrivals[number])=>item.registration || item.vehicle_id
  const arrivalsByVehicle = new Map(arrivals.map((item, index) => {
    // Only coalesce records with a vehicle identity. Similar route/ETA values
    // are not proof that two unidentified records are the same bus.
    const identity=arrivalIdentity(item)
    const key = identity ? `vehicle:${identity}` : `unidentified:${index}`
    return [key, item] as const
  }))
  for (const [key, item] of arrivalsByVehicle) {
    if (key.startsWith('unidentified:')) continue
    const newer = arrivals.find(candidate => `vehicle:${arrivalIdentity(candidate)}` === key &&
      (candidate.age_seconds ?? Number.MAX_SAFE_INTEGER) < (item.age_seconds ?? Number.MAX_SAFE_INTEGER))
    if (newer) arrivalsByVehicle.set(key, newer)
  }
  const etaSortValue = (item: typeof arrivals[number]): [number, number] => {
    if (item.predicted_arrival) return [0, Date.parse(item.predicted_arrival)]
    if (item.eta_value != null && (item.eta_unit === 'seconds' || item.eta_unit === 'seconds_provisional')) return [1, item.eta_value]
    if (item.eta_value != null && item.eta_unit === 'minutes') return [1, item.eta_value * 60]
    return [2, 0]
  }
  const uniqueArrivals = [...arrivalsByVehicle.values()].sort((a,b)=>{
    const left=etaSortValue(a); const right=etaSortValue(b)
    return left[0]-right[0] || left[1]-right[1]
  })
  // On the Plan screen, never present an arrival as useful for this trip unless
  // the backend matched its feed direction to GTFS and found a feasible path.
  // The Arrivals tab remains a stop-wide feed view with uncertainty labelled.
  const relevantArrivals = journeyMode
    ? uniqueArrivals.filter(item => item.journey_check?.status === 'journey_found')
    : uniqueArrivals
  const arrivalsByRouteDirection = new Map<string, { route: string; direction: string; arrivals: LiveArrival[] }>()
  for (const item of relevantArrivals) {
    const route = item.route_name || item.route_id || 'BMTC'
    const direction = item.towards?.trim() || ''
    const key = `${route.toLocaleLowerCase()}|${direction.toLocaleLowerCase()}`
    const group = arrivalsByRouteDirection.get(key) ?? { route, direction, arrivals: [] }
    group.arrivals.push(item)
    arrivalsByRouteDirection.set(key, group)
  }
  const routeDirectionRows = [...arrivalsByRouteDirection.entries()].map(([key, group]) => ({ key, ...group }))
  const arrivalEtaLabel = (item: LiveArrival) => {
    if (item.eta_value != null) {
      if (item.eta_unit === 'seconds' || item.eta_unit === 'seconds_provisional') {
        return `${isKn ? 'ಸುಮಾರು ' : '~'}${Math.ceil(item.eta_value / 60)} ${isKn ? 'ನಿಮಿಷ' : 'min'}`
      }
      if (item.eta_unit === 'minutes') {
        return `${isKn ? 'ಸುಮಾರು ' : '~'}${Math.ceil(item.eta_value)} ${isKn ? 'ನಿಮಿಷ' : 'min'}`
      }
      if (item.eta_unit !== 'timestamp') {
        return `${item.eta_value} ${isKn ? 'ಫೀಡ್ ಮೌಲ್ಯ' : 'feed value'}`
      }
    }
    return formatClock(item.predicted_arrival)
  }
  const busEtaDetailLabel = (item: LiveArrival) => {
    if ((item.eta_unit === 'seconds' || item.eta_unit === 'seconds_provisional') && item.eta_value != null) {
      const estimate = `${isKn ? 'ಸುಮಾರು ' : 'About '}${Math.ceil(item.eta_value / 60)} ${isKn ? 'ನಿಮಿಷ' : 'min'}`
      return item.eta_unit === 'seconds_provisional'
        ? `${estimate} · ${isKn ? 'ಘಟಕ ಊಹಿತ' : 'ETA unit inferred'}`
        : `${estimate} · ${isKn ? 'ಲೈವ್ ಫೀಡ್' : 'live feed'}`
    }
    if (item.eta_unit === 'minutes' && item.eta_value != null) {
      return `${isKn ? 'ಸುಮಾರು ' : 'About '}${Math.ceil(item.eta_value)} ${isKn ? 'ನಿಮಿಷ · ಲೈವ್ ಫೀಡ್' : 'min · live feed'}`
    }
    const time = formatClock(item.predicted_arrival)
    if (time && time !== '—') return `${isKn ? 'ETA' : 'ETA'} ${time}`
    return isKn ? 'ETA ಲಭ್ಯವಿಲ್ಲ' : 'ETA unavailable'
  }
  const nearbyByVehicle = new Map<string, NonNullable<ArrivalResult['nearby_vehicles']>[number]>()
  const unidentifiedNearby: NonNullable<ArrivalResult['nearby_vehicles']> = []
  for (const bus of result.nearby_vehicles ?? []) {
    const identity = bus.registration || bus.vehicle_id
    if (!identity) { unidentifiedNearby.push(bus); continue }
    const previous = nearbyByVehicle.get(identity)
    if (!previous || (bus.gps_age_seconds ?? Number.MAX_SAFE_INTEGER) < (previous.gps_age_seconds ?? Number.MAX_SAFE_INTEGER)) {
      nearbyByVehicle.set(identity, bus)
    }
  }
  const allNearbyVehicles = [...nearbyByVehicle.values(), ...unidentifiedNearby]
  const nearbyVehicles = journeyMode
    ? allNearbyVehicles.filter(bus => bus.journey_check?.status === 'scheduled_continuation_found')
    : allNearbyVehicles
  const directionUnverifiedCount = journeyMode
    ? uniqueArrivals.filter(item => item.journey_check?.status === 'direction_unverified').length +
      allNearbyVehicles.filter(bus => ['route_unverified', 'direction_unverified'].includes(bus.journey_check?.status || '')).length
    : 0
  const awayFromDestinationCount = journeyMode
    ? uniqueArrivals.filter(item => item.journey_check?.reject_reason === 'away_from_destination').length
    : 0
  const noFeasibleRouteCount = journeyMode
    ? uniqueArrivals.filter(item => item.journey_check?.status === 'no_feasible_journey' && item.journey_check?.reject_reason !== 'away_from_destination').length +
      allNearbyVehicles.filter(bus => ['no_feasible_continuation_found', 'no_verified_journey_through_requested_stop'].includes(bus.journey_check?.status || '')).length
    : 0
  const scheduled = result.upcoming_scheduled_departures ?? []
  const gpsLabel = nearbyVehicles.length
    ? `${nearbyVehicles.length} ${isKn ? 'GPS ಬಸ್‌ಗಳು' : 'GPS buses'} · ${result.nearby_radius_m ?? 600} m`
    : result.nearby_status === 'unavailable'
      ? (isKn ? 'GPS ಸ್ಥಳ ಮಾಹಿತಿ ಲಭ್ಯವಿಲ್ಲ' : 'GPS locations unavailable')
    : relevantArrivals.length
        ? (isKn ? 'ಹತ್ತಿರದ GPS ಸ್ಥಳಗಳಿಲ್ಲ · ಕೆಳಗಿನ ಮಾರ್ಗ ಆಗಮನಗಳು ಲಭ್ಯ' : 'No nearby GPS positions · route arrivals are listed below')
        : (isKn ? 'ಈ ವ್ಯಾಪ್ತಿಯಲ್ಲಿ ಹೊಸ GPS ಸ್ಥಳಗಳಿಲ್ಲ' : 'No fresh GPS positions within this radius')
  return (
    <section className="arrival-results arrival-results-compact" aria-label={isKn ? 'ನಿಲ್ದಾಣದ ಬಸ್ ಮಾಹಿತಿ' : 'Buses at this stop'}>
      <div className="compact-board-heading"><div><span className="eyebrow">{journeyMode ? (isKn ? 'ಗಮ್ಯಸ್ಥಾನಕ್ಕೆ ಹೊಂದುವ ಬಸ್‌ಗಳು' : 'BUSES THAT CAN CONTINUE TOWARD YOUR DESTINATION') : (isKn ? 'ನಿಲ್ದಾಣದ ಬಸ್‌ಗಳು' : 'BUSES AT THIS STOP')}</span><h3>{result.stop?.name || (isKn ? 'ಆಯ್ದ ನಿಲ್ದಾಣ' : 'Selected stop')}</h3></div>
        <span className="data-stamp">{result.nearby_retrieved_at ? `${isKn ? 'ನವೀಕರಿಸಲಾಗಿದೆ' : 'Updated'} ${formatClock(result.nearby_retrieved_at)}` : result.retrieved_at ? `${isKn ? 'ಪರಿಶೀಲಿಸಲಾಗಿದೆ' : 'Checked'} ${formatClock(result.retrieved_at)}` : ''}</span></div>
      <div className="compact-gps-status"><span className={nearbyVehicles.length ? 'compact-live-dot' : 'compact-idle-dot'} aria-hidden="true" />
        <span>{gpsLabel}</span>
        <small>{isKn ? '20 ಸೆಕೆಂಡಿಗೆ ನವೀಕರಣ' : 'Refreshes every 20 sec'}</small></div>
      {relevantArrivals.length > 0 ? <>
        <div className="compact-section-label"><span>{isKn ? 'ನೇರ ಆಗಮನ' : 'LIVE ARRIVALS'}</span><small>{isKn ? `Reclaim City · ನಿಖರ ಬಸ್ ಪ್ರಯಾಣ ಹೊಂದಾಣಿಕೆ ಇಲ್ಲದಿರಬಹುದು${result.feed_age_seconds != null ? ` · ಫೀಡ್ ${Math.round(result.feed_age_seconds)} ಸೆಕೆಂಡು ಹಳೆಯದು` : ''}` : `Reclaim City · exact bus trip may be unknown${result.feed_age_seconds != null ? ` · feed ${Math.round(result.feed_age_seconds)}s old` : ''}`}</small></div>
        <div className="compact-eta-list">{routeDirectionRows.map((group) => {
          const item = group.arrivals[0]
          const path = item.journey_check?.options?.[0]
          const journeyType: JourneyType | undefined = journeyMode ? path?.journey_type : undefined
          const transfer = journeyType === 'transfer'
          const rideWalk = journeyType === 'ride_walk'
          const direct = journeyType === 'direct'
          const directionMatched = group.arrivals.some(arrival => arrival.direction_status === 'headsign_matched_gtfs')
          const tripMatched = group.arrivals.some(arrival => arrival.trip_id_mapping === 'VERIFIED')
          const statusText = transfer || rideWalk || direct
            ? journeyTypeLabel(path ?? {}, isKn)
            : journeyMode
              ? journeyTypeLabel({}, isKn)
              : tripMatched
                ? (isKn ? 'ಪ್ರಯಾಣ ಹೊಂದಿದೆ' : 'Trip matched')
                : directionMatched
                  ? (isKn ? 'ಲೈವ್ ಮಾರ್ಗ' : 'Live route')
                  : (isKn ? 'ದಿಕ್ಕು ತಿಳಿದಿಲ್ಲ' : 'Direction unknown')
          const statusClass = transfer ? 'route-row-transfer' : direct || rideWalk || (!journeyMode && (tripMatched || directionMatched)) ? 'route-row-verified' : 'route-row-unverified'
          return <article className="compact-eta-row" key={group.key}>
            <div className="live-route-main">
              <strong>{group.route}</strong>
              <span className="live-route-direction">{group.direction ? `→ ${group.direction}` : (isKn ? 'ದಿಕ್ಕು ನೀಡಿಲ್ಲ' : 'Direction not provided')}</span>
            </div>
            <div className="live-route-eta">
              <span className="live-next-bus-label">{isKn ? 'ಈ ದಿಕ್ಕಿನ ಮುಂದಿನ ಬಸ್' : 'Next bus in this direction'}</span>
              <strong className="route-eta-value">{arrivalEtaLabel(item)}</strong>
              <span className={`route-row-status ${statusClass}`}>{!transfer && (direct || rideWalk || (!journeyMode && (tripMatched || directionMatched))) && <span aria-hidden="true">✓ </span>}{statusText}</span>
            </div>
            <details className="live-route-details">
              <summary>{isKn ? `ವಾಹನ ವಿವರಗಳು (${group.arrivals.length})` : `Bus details (${group.arrivals.length})`}</summary>
              <div className="live-route-detail-list">{group.arrivals.map((bus, index) => <div className="live-route-detail" key={`${bus.vehicle_id || bus.registration || 'vehicle'}-${index}`}>
                <span>{bus.registration ? `${isKn ? 'ನೋಂದಣಿ ಸಂಖ್ಯೆ' : 'Plate'} · ${bus.registration}` : bus.vehicle_id ? `${isKn ? 'ವಾಹನ ID' : 'Vehicle ID'} · ${bus.vehicle_id}` : (isKn ? 'ವಾಹನ ಗುರುತು ಲಭ್ಯವಿಲ್ಲ' : 'Vehicle identity unavailable')}</span>
                <strong className="live-route-detail-eta">{busEtaDetailLabel(bus)}</strong>
                <span>{bus.towards ? `${isKn ? 'ದಿಕ್ಕು' : 'Towards'} ${bus.towards} · ` : ''}{bus.direction_status === 'headsign_matched_gtfs' ? (isKn ? 'GTFS ದಿಕ್ಕು ಹೊಂದಿದೆ' : 'Direction matched to GTFS') : (isKn ? 'ದಿಕ್ಕು ಪರಿಶೀಲನೆಯಾಗಿಲ್ಲ' : 'Direction not verified')}</span>
                <span>{bus.eta_unit === 'seconds_provisional' ? (isKn ? 'ETA ಘಟಕ ಊಹಿತ' : 'ETA unit inferred') : bus.trip_id_mapping === 'VERIFIED' ? (isKn ? 'ಪ್ರಯಾಣ ಹೊಂದಾಣಿಕೆ ಪರಿಶೀಲಿಸಲಾಗಿದೆ' : 'GTFS trip identity verified') : (isKn ? 'ನಿಖರ ಬಸ್ ಪ್ರಯಾಣ ಪರಿಶೀಲನೆಯಾಗಿಲ್ಲ' : 'Exact bus trip not verified')}</span>
                {journeyMode && bus.journey_check?.options?.[0]?.journey_type === 'transfer' ? <span>{isKn ? 'ಮುಂದಿನ ಬಸ್ ವೇಳಾಪಟ್ಟಿಯದು; ಸಂಪರ್ಕ ಖಚಿತವಲ್ಲ.' : 'Onward bus is scheduled; the connection is not guaranteed.'}</span> : null}
                {journeyMode && <span>{journeyTypeLabel(bus.journey_check?.options?.[0] ?? {}, isKn)}</span>}
              </div>)}</div>
            </details>
          </article>
        })}</div>
      </> : <div className="compact-empty">{result.status === 'loading'
        ? (isKn ? 'ಲೈವ್ ಆಗಮನಗಳನ್ನು ಪರಿಶೀಲಿಸಲಾಗುತ್ತಿದೆ…' : 'Checking live arrivals…')
        : result.status === 'unavailable' || result.status === 'stale'
          ? (isKn ? 'ಲೈವ್ ಆಗಮನಗಳನ್ನು ಈಗ ಪಡೆಯಲು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ. ವೇಳಾಪಟ್ಟಿ ಆಯ್ಕೆಗಳು ಕೆಳಗಿವೆ.' : 'Live arrivals could not be loaded. Scheduled journey options remain below.')
          : journeyMode && result.status === 'empty'
            ? (isKn ? 'ಫೀಡ್ ಈ ನಿಲ್ದಾಣಕ್ಕೆ ಯಾವುದೇ ಮುಂದಿನ ಲೈವ್ ಆಗಮನ ನೀಡಿಲ್ಲ.' : 'The feed reported no upcoming live arrivals for this stop.')
            : journeyMode
              ? (isKn ? 'ಗಮ್ಯಸ್ಥಾನಕ್ಕೆ ಹೊಂದುವ ದಿಕ್ಕಿನ ಬಸ್ ಈಗ ದೃಢಪಟ್ಟಿಲ್ಲ. ಪರಿಶೀಲಿಸದ ದಿಕ್ಕಿನ ಬಸ್‌ಗಳನ್ನು ಇಲ್ಲಿ ಮರೆಮಾಡಲಾಗಿದೆ.' : 'No live bus with a verified direction and feasible path to this destination right now. Unverified or opposite-direction buses are hidden here.')
              : (isKn ? 'ಪರಿಶೀಲಿಸಿದ ನೇರ ಆಗಮನ ಲಭ್ಯವಿಲ್ಲ' : 'No live arrival was verified at this stop.')}</div>}
      {journeyMode && (directionUnverifiedCount + noFeasibleRouteCount + awayFromDestinationCount > 0) && <p className="result-caveat">{isKn
        ? `${directionUnverifiedCount} ಬಸ್‌ಗಳ ದಿಕ್ಕು ದೃಢವಾಗಿಲ್ಲ. ${noFeasibleRouteCount} ಬಸ್‌ಗಳಿಗೆ ಗಮ್ಯಸ್ಥಾನಕ್ಕೆ ಪರಿಶೀಲಿಸಿದ ಮಾರ್ಗವಿಲ್ಲ.${awayFromDestinationCount ? ` ${awayFromDestinationCount} ಬಸ್‌ಗಳು ವಿರುದ್ಧ ದಿಕ್ಕಿನಲ್ಲಿ ಸಾಗುತ್ತಿವೆ.` : ''}`
        : `${directionUnverifiedCount} buses: direction not confirmed. ${noFeasibleRouteCount} buses: no verified route to your destination.${awayFromDestinationCount ? ` ${awayFromDestinationCount} heading the other way.` : ''}`}</p>}
      {nearbyVehicles.length > 0 && <>
        <div className="compact-section-label"><span>{isKn ? 'ಹತ್ತಿರದ GPS ಸ್ಥಾನಗಳು' : 'NEARBY GPS POSITIONS'}</span><small>{isKn ? 'ವಾಹನ ವಿವರಗಳನ್ನು ತೆರೆಯಿರಿ' : 'Expand for vehicle details'}</small></div>
        <details className="compact-details nearby-gps-details">
        <summary>{isKn ? `GPS ವಾಹನ ವಿವರಗಳು (${nearbyVehicles.length})` : `Nearby vehicle details (${nearbyVehicles.length})`}</summary>
        <div className="compact-bus-list">{nearbyVehicles.slice(0, 6).map((bus, index) => <div className="compact-bus-row" key={`${bus.vehicle_id || 'unknown'}-${index}`}>
          <strong>{bus.route_name || (isKn ? 'ಬಿಎಂಟಿಸಿ ಬಸ್' : 'BMTC bus')}</strong><span>{bus.registration ? `${isKn ? 'ನೋಂದಣಿ ಸಂಖ್ಯೆ' : 'Plate'} · ${bus.registration}` : `${isKn ? 'ನೋಂದಣಿ ಸಂಖ್ಯೆ ಲಭ್ಯವಿಲ್ಲ' : 'Plate unavailable'}${bus.vehicle_id ? ` · ${isKn ? 'ವಾಹನ ID' : 'vehicle ID'} ${bus.vehicle_id}` : ''}`}</span>
          <small>{bus.distance_to_stop_m != null ? `${bus.distance_to_stop_m} m` : ''}{bus.direction_status === 'approaching' ? (isKn ? ' · ಬರುತ್ತಿದೆ' : ' · approaching') : bus.direction_status === 'already_passed' ? (isKn ? ' · ದಾಟಿದೆ' : ' · passed') : (isKn ? ' · ದಿಕ್ಕು ಪರಿಶೀಲನೆಯಾಗಿಲ್ಲ' : ' · direction unverified')}</small>
          {journeyMode && bus.journey_check?.options?.[0] && <small className="live-journey-path">{journeyTypeLabel(bus.journey_check.options[0], isKn)}</small>}
        </div>)}</div>
        </details>
      </>}
      {scheduled.length > 0 && <details className="compact-details"><summary>{isKn ? `ವೇಳಾಪಟ್ಟಿ ನಿರ್ಗಮನಗಳು (${scheduled.length})` : `Scheduled departures (${scheduled.length})`}</summary>
        <div className="compact-schedule-list">{scheduled.slice(0, 5).map((item, index) => <div className="compact-schedule-row" key={`${item.route_id}-${item.service_date}-${index}`}><strong>{item.route_number || item.route_id || 'BMTC'}</strong><span>{formatClock(item.scheduled_departure_at_stop)}</span><small>{item.direction_from || '—'} → {item.direction_to || '—'}</small></div>)}</div>
      </details>}
      <details className="compact-details compact-data-notes"><summary>{isKn ? 'ಮಾಹಿತಿಯ ಬಗ್ಗೆ' : 'About this data'}</summary>
        <p>{isKn ? 'GPS ಅಂತರ ನೇರ ರೇಖೆಯ ಅಂದಾಜು. ಮಾರ್ಗ ETA ನಿಖರ ಬಸ್ ಪ್ರಯಾಣಕ್ಕೆ ಹೊಂದಿಸಿಲ್ಲ; ಅದರ ಘಟಕ ಊಹಿತ. ಖಾಲಿ GPS ಪಟ್ಟಿಯು ಬಸ್ ಸೇವೆ ಇಲ್ಲವೆಂದಲ್ಲ.' : 'GPS distance is straight-line. Route ETAs are not matched to an exact bus trip; their unit is inferred. An empty GPS list does not mean no buses are operating.'}</p>
      </details>
    </section>
  )
}


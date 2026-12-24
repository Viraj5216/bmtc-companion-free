import type { JourneyType } from './types'

type JourneyPathLabel = { journey_type?: JourneyType; interchange?: string; alight_stop?: string; walking_distance_m?: number; routes?: string[] }
export function journeyTypeLabel(path: JourneyPathLabel, isKn: boolean) {
  if (path.journey_type === 'direct') return isKn ? 'ನೇರ ಮಾರ್ಗ' : 'Direct'
  if (path.journey_type === 'ride_walk') return isKn
    ? `${path.alight_stop || path.interchange || 'ನಿಲ್ದಾಣ'} ವರೆಗೆ, ಸುಮಾರು ${path.walking_distance_m ?? '—'} ಮೀ ನೇರ ಅಂದಾಜು ನಡೆ`
    : `Ride to ${path.alight_stop || path.interchange || 'stop'}, walk about ${path.walking_distance_m ?? '—'} m (straight-line)`
  if (path.journey_type === 'transfer') {
    const interchange = path.interchange || path.alight_stop
    return `${isKn ? 'ಬದಲಾವಣೆ' : 'Transfer'}${interchange ? ` · ${interchange}` : ''}`
  }
  return isKn ? 'ಮಾರ್ಗ ದೃಢಪಟ್ಟಿಲ್ಲ' : 'Path not confirmed'
}


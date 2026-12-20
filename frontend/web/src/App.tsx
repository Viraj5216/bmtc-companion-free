import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { AnimatePresence, motion, useReducedMotion, useScroll, useTransform } from 'framer-motion'
import {
  ArrowDownUp, ArrowRight, BusFront, Clock3,
  LocateFixed, Moon, Navigation, Send, Sparkles, Sun, X,
} from 'lucide-react'
import { JourneyCard } from './components/JourneyCard'
import { StopAutocomplete } from './components/StopAutocomplete'
import { api, ApiError, jsonPost } from './lib/api'
import type { AgentResponse, AgentStatus, ArrivalResult, ChatMessage, JourneyOption, JourneyResult, JourneyType, LiveArrival, NearbyLiveResult, StopSuggestion } from './lib/types'
import './index.css'

type Tab = 'plan' | 'arrivals' | 'ask'
type Language = 'en' | 'kn'
type Localized = readonly [string, string]
type FleetPhoto = { file: string; label: Localized; alt: Localized }
type FleetItem = { id: string; title: Localized; description: Localized; tags: readonly ('ac' | 'non-ac' | 'diesel' | 'electric')[]; photos: readonly FleetPhoto[] }

const fleetItems: readonly FleetItem[] = [
  {
    id: 'sarige', title: ['Bengaluru Sarige', 'ಬೆಂಗಳೂರು ಸಾರಿಗೆ'],
    description: ['Non-AC diesel city buses shown in older BS4 and newer BS6 liveries.', 'ಎಸಿ ಇಲ್ಲದ ಡೀಸೆಲ್ ನಗರ ಬಸ್‌ಗಳು: ಹಳೆಯ BS4 ಮತ್ತು ಹೊಸ BS6 ಬಣ್ಣ ವಿನ್ಯಾಸ.'], tags: ['non-ac', 'diesel'],
    photos: [
      { file: 'sarige-bs4.webp', label: ['BS4 · older dark blue and white', 'BS4 · ಹಳೆಯ ಗಾಢ ನೀಲಿ ಮತ್ತು ಬಿಳಿ'], alt: ['Older dark blue and white non-AC Bengaluru Sarige bus', 'ಹಳೆಯ ಗಾಢ ನೀಲಿ ಮತ್ತು ಬಿಳಿ ಎಸಿ ಇಲ್ಲದ ಬೆಂಗಳೂರು ಸಾರಿಗೆ ಬಸ್'] },
      { file: 'sarige-bs6.webp', label: ['BS6 · newer light blue and white', 'BS6 · ಹೊಸ ತಿಳಿ ನೀಲಿ ಮತ್ತು ಬಿಳಿ'], alt: ['Newer light blue and white Bengaluru Sarige buses', 'ಹೊಸ ತಿಳಿ ನೀಲಿ ಮತ್ತು ಬಿಳಿ ಬೆಂಗಳೂರು ಸಾರಿಗೆ ಬಸ್‌ಗಳು'] },
    ],
  },
  {
    id: 'astra', title: ['Astra', 'ಆಸ್ಟ್ರಾ'],
    description: ['Non-AC electric buses: Ashok Leyland, Tata Starbus EV and JBM EV mini bus.', 'ಎಸಿ ಇಲ್ಲದ ವಿದ್ಯುತ್ ಬಸ್‌ಗಳು: ಅಶೋಕ್ ಲೇಲ್ಯಾಂಡ್, ಟಾಟಾ ಸ್ಟಾರ್‌ಬಸ್ EV ಮತ್ತು JBM EV ಮಿನಿ ಬಸ್.'], tags: ['non-ac', 'electric'],
    photos: [
      { file: 'astra-switch-violet.webp', label: ['Ashok Leyland · violet and white', 'ಅಶೋಕ್ ಲೇಲ್ಯಾಂಡ್ · ನೇರಳೆ ಮತ್ತು ಬಿಳಿ'], alt: ['Violet and white non-AC electric bus', 'ನೇರಳೆ ಮತ್ತು ಬಿಳಿ ಎಸಿ ಇಲ್ಲದ ವಿದ್ಯುತ್ ಬಸ್'] },
      { file: 'astra-tata-starbus-ev.webp', label: ['Tata Starbus EV · blue', 'ಟಾಟಾ ಸ್ಟಾರ್‌ಬಸ್ EV · ನೀಲಿ'], alt: ['Blue Tata Starbus EV', 'ನೀಲಿ ಟಾಟಾ ಸ್ಟಾರ್‌ಬಸ್ EV'] },
      { file: 'astra-jbm-turquoise.webp', label: ['JBM EV mini bus · turquoise', 'JBM EV ಮಿನಿ ಬಸ್ · ವೈಡೂರ್ಯ ಬಣ್ಣ'], alt: ['Turquoise JBM EV mini bus', 'ವೈಡೂರ್ಯ ಬಣ್ಣದ JBM EV ಮಿನಿ ಬಸ್'] },
    ],
  },
  {
    id: 'vajra', title: ['Vajra', 'ವಜ್ರ'],
    description: ['AC Volvo city service for major Bengaluru corridors.', 'ಬೆಂಗಳೂರಿನ ಪ್ರಮುಖ ಮಾರ್ಗಗಳಲ್ಲಿ ಎಸಿ ವೋಲ್ವೋ ನಗರ ಸೇವೆ.'], tags: ['ac', 'diesel'],
    photos: [{ file: 'vajra-volvo.webp', label: ['Volvo city service', 'ವೋಲ್ವೋ ನಗರ ಸೇವೆ'], alt: ['Blue BMTC Volvo AC city bus', 'ನೀಲಿ ಬಿಎಂಟಿಸಿ ವೋಲ್ವೋ ಎಸಿ ನಗರ ಬಸ್'] }],
  },
  {
    id: 'vayu-vajra', title: ['Vayu Vajra', 'ವಾಯು ವಜ್ರ'],
    description: ['AC electric airport service using Switch EiV12 buses.', 'ಸ್ವಿಚ್ EiV12 ಬಸ್‌ಗಳೊಂದಿಗೆ ಎಸಿ ವಿದ್ಯುತ್ ವಿಮಾನ ನಿಲ್ದಾಣ ಸೇವೆ.'], tags: ['ac', 'electric'],
    photos: [{ file: 'vayu-eiv12.webp', label: ['Switch EiV12 · airport service', 'ಸ್ವಿಚ್ EiV12 · ವಿಮಾನ ನಿಲ್ದಾಣ ಸೇವೆ'], alt: ['Turquoise Switch EiV12 AC electric airport bus', 'ವೈಡೂರ್ಯ ಬಣ್ಣದ ಸ್ವಿಚ್ EiV12 ಎಸಿ ವಿದ್ಯುತ್ ವಿಮಾನ ನಿಲ್ದಾಣ ಬಸ್'] }],
  },
]

const copy = {
  en: {
    plan: 'Plan', arrivals: 'Arrivals', ask: 'Ask AI', from: 'From', to: 'To',
    origin: 'Starting stop', destination: 'Destination stop', search: 'Find my bus',
    arrivalsAt: 'Arrivals at', checkArrivals: 'Check arrivals',
    currentLocation: 'Use my location', locationCaption: 'One-time location fix · coordinates are not saved.',
    locationLoading: 'Finding nearby stops…', locationUnsupported: 'This browser does not support location. You can enter a stop above.',
    locationDenied: 'Location permission was denied. Enter a stop manually.', locationTimeout: 'Location took too long. Try again or enter a stop manually.',
    locationUnavailable: 'Your location is unavailable right now. Enter a stop manually.',
    useAsOrigin: 'Use as starting stop', nearby: 'Nearby BMTC stops', straightLine: 'straight-line GPS distance',
    aiOff: 'AI off · scheduled data only', aiReady: 'AI assistant ready',
    askPlaceholder: 'Ask about a BMTC journey or stop…', send: 'Send message',
    suggestions: ['Huskur Gate to Silk Board', 'When is the next bus at Majestic?', 'Which journey is fastest?'],
    heroEyebrow: 'Bengaluru moves with BMTC', heroTitle: 'A better way to get across the city.',
    heroText: 'Find a route, check verified live arrivals, or ask a question. Your journey starts with the stop you know.',
    live: 'LIVE', scheduled: 'SCHEDULED', liveUnavailable: 'LIVE UNAVAILABLE',
    noJourneys: 'No matching timetable options were found. Try another nearby stop name.',
    noArrivals: 'No current live arrival was verified for this stop.',
    noArrivalsExtra: 'Upcoming timetable times are shown separately below.',
    noResults: 'Enter a starting stop and destination to see BMTC journey options.',
    noMessages: 'Ask about a stop, a route, or a journey across Bengaluru.',
    loading: 'Checking BMTC data…', errorTitle: 'That did not work',
    fleetTitle: 'BMTC fleet guide', fleetIntro: 'Four bus services and the different vehicles used for them.',
    fleetPhotoNote: 'Fares and AC status per route are not verified in this app',
    fleetTags: { ac: 'AC', 'non-ac': 'Non-AC', diesel: 'Diesel', electric: 'Electric' },
    fleetShowcaseKicker: 'BENGALURU TRANSIT',
    fleetTagline: 'Meet the fleet. Powered by intelligence.',
    fleetShowcaseAlt: 'AI-generated illustrative lineup of differently styled city, Vajra-style and electric buses in Bengaluru',
    fleetArtworkNote: 'AI-generated illustration · service appearance is illustrative, not a verified fleet inventory.',
    fleetTypes: ['Ordinary city bus', 'Vajra-style AC service', 'Electric bus'],
    vajra: 'AC Vajra', vajraCaption: 'BMTC Volvo service',
    electric: 'Electric bus', electricCaption: 'JBM EcoLife pictured on BMTC trial, 2020',
    sarige: 'Ordinary service', sarigeCaption: 'Original illustration · service type is not inferred from route results',
    majestic: 'Kempegowda Bus Station', majesticCaption: 'Majestic · Bengaluru’s central bus hub',
    credits: 'Photo credits and licences',
    dataNote: 'Schedules use the imported Vonter/bmtc-gtfs feed. Stop arrivals use Reclaim City’s independent Bengaluru BMTC feed; nearby GPS direction checks still use Namma BMTC 2.0. Neither feed is operated by BMTC, and an empty result does not mean no bus is running.',
    direct: 'Direct', transfer: 'transfer', transfers: 'transfers',
    noMatch: 'No close stop match yet. Try another spelling or nearby stop name.',
    ambiguous: 'I found more than one matching stop. Choose the one you mean:',
    routeError: 'Could not find that journey in the imported BMTC data.',
    aiFallback: 'Gemini is unavailable, so I checked the deterministic BMTC journey service instead.',
    scheduleFallback: 'Timetable information only; live data is not being presented as an arrival prediction.',
    close: 'Close', stop: 'stop', stops: 'stops',
  },
  kn: {
    plan: 'ಪ್ರಯಾಣ', arrivals: 'ಆಗಮನ', ask: 'AI ಕೇಳಿ', from: 'ಇಂದ', to: 'ವರೆಗೆ',
    origin: 'ಆರಂಭದ ನಿಲ್ದಾಣ', destination: 'ಗಮ್ಯ ನಿಲ್ದಾಣ', search: 'ಬಸ್ ಹುಡುಕಿ',
    arrivalsAt: 'ನಿಲ್ದಾಣದ ಆಗಮನ', checkArrivals: 'ಆಗಮನ ಪರಿಶೀಲಿಸಿ',
    currentLocation: 'ನನ್ನ ಸ್ಥಳ ಬಳಸಿ', locationCaption: 'ಒಮ್ಮೆ ಮಾತ್ರ ಸ್ಥಳ · ನಿರ್ದೇಶಾಂಕಗಳನ್ನು ಉಳಿಸುವುದಿಲ್ಲ.',
    locationLoading: 'ಹತ್ತಿರದ ನಿಲ್ದಾಣಗಳನ್ನು ಹುಡುಕಲಾಗುತ್ತಿದೆ…', locationUnsupported: 'ಈ ಬ್ರೌಸರ್ ಸ್ಥಳ ಸೇವೆಯನ್ನು ಬೆಂಬಲಿಸುವುದಿಲ್ಲ. ನಿಲ್ದಾಣದ ಹೆಸರನ್ನು ನಮೂದಿಸಿ.',
    locationDenied: 'ಸ್ಥಳ ಅನುಮತಿ ನಿರಾಕರಿಸಲಾಗಿದೆ. ನಿಲ್ದಾಣದ ಹೆಸರನ್ನು ನಮೂದಿಸಿ.', locationTimeout: 'ಸ್ಥಳ ಪತ್ತೆಗೆ ಹೆಚ್ಚು ಸಮಯವಾಯಿತು. ಮತ್ತೊಮ್ಮೆ ಪ್ರಯತ್ನಿಸಿ.',
    locationUnavailable: 'ಈಗ ನಿಮ್ಮ ಸ್ಥಳ ಲಭ್ಯವಿಲ್ಲ. ನಿಲ್ದಾಣದ ಹೆಸರನ್ನು ನಮೂದಿಸಿ.',
    useAsOrigin: 'ಆರಂಭದ ನಿಲ್ದಾಣವಾಗಿ ಬಳಸಿ', nearby: 'ಹತ್ತಿರದ ಬಿಎಂಟಿಸಿ ನಿಲ್ದಾಣಗಳು', straightLine: 'ನೇರ GPS ದೂರ',
    aiOff: 'AI ಆಫ್ · ವೇಳಾಪಟ್ಟಿ ಮಾತ್ರ', aiReady: 'AI ಸಹಾಯಕ ಸಿದ್ಧ',
    askPlaceholder: 'ಬಿಎಂಟಿಸಿ ಪ್ರಯಾಣ ಅಥವಾ ನಿಲ್ದಾಣದ ಬಗ್ಗೆ ಕೇಳಿ…', send: 'ಸಂದೇಶ ಕಳುಹಿಸಿ',
    suggestions: ['ಹುಸ್ಕೂರು ಗೇಟ್‌ನಿಂದ ಸಿಲ್ಕ್ ಬೋರ್ಡ್', 'ಮೆಜೆಸ್ಟಿಕ್‌ನಲ್ಲಿ ಮುಂದಿನ ಬಸ್ ಯಾವಾಗ?', 'ಯಾವ ಪ್ರಯಾಣ ವೇಗವಾಗಿದೆ?'],
    heroEyebrow: 'ಬೆಂಗಳೂರು ಬಿಎಂಟಿಸಿಯೊಂದಿಗೆ ಸಾಗುತ್ತದೆ', heroTitle: 'ನಗರದಾದ್ಯಂತ ಸುಲಭವಾಗಿ ಪ್ರಯಾಣಿಸಿ.',
    heroText: 'ಮಾರ್ಗ ಹುಡುಕಿ, ಪರಿಶೀಲಿಸಿದ ಆಗಮನ ನೋಡಿ ಅಥವಾ ಪ್ರಶ್ನೆ ಕೇಳಿ. ನಿಮಗೆ ಗೊತ್ತಿರುವ ನಿಲ್ದಾಣದಿಂದ ಪ್ರಾರಂಭಿಸಿ.',
    live: 'ನೇರ', scheduled: 'ವೇಳಾಪಟ್ಟಿ', liveUnavailable: 'ನೇರ ಮಾಹಿತಿ ಲಭ್ಯವಿಲ್ಲ',
    noJourneys: 'ಹೊಂದುವ ವೇಳಾಪಟ್ಟಿ ಆಯ್ಕೆಗಳು ಕಂಡುಬಂದಿಲ್ಲ. ಹತ್ತಿರದ ನಿಲ್ದಾಣದ ಹೆಸರನ್ನು ಪ್ರಯತ್ನಿಸಿ.',
    noArrivals: 'ಈ ನಿಲ್ದಾಣಕ್ಕೆ ಪರಿಶೀಲಿಸಿದ ನೇರ ಆಗಮನ ಲಭ್ಯವಿಲ್ಲ.',
    noArrivalsExtra: 'ಮುಂಬರುವ ವೇಳಾಪಟ್ಟಿ ಸಮಯಗಳನ್ನು ಪ್ರತ್ಯೇಕವಾಗಿ ತೋರಿಸಲಾಗಿದೆ.',
    noResults: 'ಪ್ರಯಾಣ ಆಯ್ಕೆಗಳನ್ನು ನೋಡಲು ಆರಂಭದ ನಿಲ್ದಾಣ ಮತ್ತು ಗಮ್ಯವನ್ನು ನಮೂದಿಸಿ.',
    noMessages: 'ನಿಲ್ದಾಣ, ಮಾರ್ಗ ಅಥವಾ ಬೆಂಗಳೂರಿನ ಪ್ರಯಾಣದ ಬಗ್ಗೆ ಕೇಳಿ.',
    loading: 'ಬಿಎಂಟಿಸಿ ಮಾಹಿತಿಯನ್ನು ಪರಿಶೀಲಿಸಲಾಗುತ್ತಿದೆ…', errorTitle: 'ಇದು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ',
    fleetTitle: 'ಬಿಎಂಟಿಸಿ ಬಸ್ ಮಾರ್ಗದರ್ಶಿ', fleetIntro: 'ನಾಲ್ಕು ಬಸ್ ಸೇವೆಗಳು ಮತ್ತು ಅವುಗಳಲ್ಲಿ ಬಳಸುವ ವಿವಿಧ ವಾಹನಗಳು.',
    fleetPhotoNote: 'ಈ ಆ್ಯಪ್‌ನಲ್ಲಿ ಮಾರ್ಗವಾರು ದರಗಳು ಮತ್ತು ಎಸಿ ಸ್ಥಿತಿಯನ್ನು ಪರಿಶೀಲಿಸಿಲ್ಲ',
    fleetTags: { ac: 'ಎಸಿ', 'non-ac': 'ಎಸಿ ಇಲ್ಲದ', diesel: 'ಡೀಸೆಲ್', electric: 'ವಿದ್ಯುತ್' },
    fleetShowcaseKicker: 'ಬೆಂಗಳೂರು ಸಾರಿಗೆ',
    fleetTagline: 'ಬೆಂಗಳೂರಿನ ಬಸ್ ಶ್ರೇಣಿ. ಬುದ್ಧಿವಂತಿಕೆಯ ಬಲ.',
    fleetShowcaseAlt: 'ನಗರ, ವಜ್ರ ಶೈಲಿ ಮತ್ತು ವಿದ್ಯುತ್ ಬಸ್‌ಗಳ AI ರಚಿಸಿದ ಚಿತ್ರಣ',
    fleetArtworkNote: 'AI ರಚಿಸಿದ ಚಿತ್ರಣ · ಸೇವೆಗಳ ರೂಪವು ಕೇವಲ ಉದಾಹರಣೆ; ದೃಢೀಕೃತ ವಾಹನ ಪಟ್ಟಿ ಅಲ್ಲ.',
    fleetTypes: ['ಸಾಮಾನ್ಯ ನಗರ ಬಸ್', 'ವಜ್ರ ಶೈಲಿಯ ಎಸಿ ಸೇವೆ', 'ವಿದ್ಯುತ್ ಬಸ್'],
    vajra: 'ಎಸಿ ವಜ್ರ', vajraCaption: 'ಬಿಎಂಟಿಸಿ ವೋಲ್ವೋ ಸೇವೆ',
    electric: 'ವಿದ್ಯುತ್ ಬಸ್', electricCaption: '2020ರ ಬಿಎಂಟಿಸಿ ಪ್ರಯೋಗದ JBM EcoLife ಚಿತ್ರ',
    sarige: 'ಸಾಮಾನ್ಯ ಸೇವೆ', sarigeCaption: 'ಮೂಲ ಚಿತ್ರಣ · ಮಾರ್ಗದಿಂದ ಸೇವಾ ಪ್ರಕಾರ ಊಹಿಸಲಾಗುವುದಿಲ್ಲ',
    majestic: 'ಕೆಂಪೇಗೌಡ ಬಸ್ ನಿಲ್ದಾಣ', majesticCaption: 'ಮೆಜೆಸ್ಟಿಕ್ · ಬೆಂಗಳೂರಿನ ಕೇಂದ್ರ ಬಸ್ ನಿಲ್ದಾಣ',
    credits: 'ಚಿತ್ರ ಕೃತಜ್ಞತೆ ಮತ್ತು ಪರವಾನಗಿಗಳು',
    dataNote: 'ವೇಳಾಪಟ್ಟಿಗಳು Vonter/bmtc-gtfs ದತ್ತಾಂಶದಿಂದ. ನಿಲ್ದಾಣದ ಆಗಮನಗಳು Reclaim Cityಯ ಸ್ವತಂತ್ರ ಬೆಂಗಳೂರು BMTC ಫೀಡ್‌ನಿಂದ; ಹತ್ತಿರದ GPS ದಿಕ್ಕು ಪರಿಶೀಲನೆಗಳು Namma BMTC 2.0ನಿಂದ. ಇವೆರಡನ್ನೂ BMTC ನಡೆಸುವುದಿಲ್ಲ. ಖಾಲಿ ಫಲಿತಾಂಶ ಎಂದರೆ ಬಸ್ ಓಡುತ್ತಿಲ್ಲ ಎಂದಲ್ಲ.',
    direct: 'ನೇರ', transfer: 'ಬದಲಾವಣೆ', transfers: 'ಬದಲಾವಣೆಗಳು',
    noMatch: 'ಹತ್ತಿರದ ನಿಲ್ದಾಣ ಸಿಗಲಿಲ್ಲ. ಮತ್ತೊಂದು ಕಾಗುಣಿತ ಪ್ರಯತ್ನಿಸಿ.',
    ambiguous: 'ಒಂದಕ್ಕಿಂತ ಹೆಚ್ಚು ನಿಲ್ದಾಣ ಹೊಂದಿಕೆಯಾಗಿವೆ. ಸರಿಯಾದುದನ್ನು ಆರಿಸಿ:',
    routeError: 'ಆಮದು ಮಾಡಿದ ಬಿಎಂಟಿಸಿ ಮಾಹಿತಿಯಲ್ಲಿ ಈ ಪ್ರಯಾಣ ಸಿಗಲಿಲ್ಲ.',
    aiFallback: 'Gemini ಲಭ್ಯವಿಲ್ಲ. ಬಿಎಂಟಿಸಿ ಪ್ರಯಾಣ ಸೇವೆಯಿಂದ ಪರಿಶೀಲಿಸಿದೆ.',
    scheduleFallback: 'ವೇಳಾಪಟ್ಟಿ ಮಾಹಿತಿ ಮಾತ್ರ; ಅದನ್ನು ನೇರ ಆಗಮನವೆಂದು ತೋರಿಸಲಾಗುವುದಿಲ್ಲ.',
    close: 'ಮುಚ್ಚಿ', stop: 'ನಿಲ್ದಾಣ', stops: 'ನಿಲ್ದಾಣಗಳು',
  },
} as const

const formatClock = (value?: string | null) => {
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

const formatClockSeconds = (value?: string | null) => {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.valueOf()) ? '—' : date.toLocaleTimeString('en-IN', {
    hour: '2-digit', minute: '2-digit', second: '2-digit', timeZone: 'Asia/Kolkata',
  })
}

function withFallbackJourneyChecks(board: ArrivalResult, result: JourneyResult): ArrivalResult {
  const now = Date.now()
  const arrivals = (board.arrivals ?? []).map((arrival): LiveArrival => {
    const mapping = arrival.route_mapping
    const orderedIds = (mapping?.stop_sequence ?? []).map(stop => stop.local_stop_id).filter((id): id is string => Boolean(id))
    const startIndex = arrival.stop_id ? orderedIds.indexOf(arrival.stop_id) : -1
    const age = arrival.feed_age_seconds ?? arrival.age_seconds
    const usableEta = arrival.eta_unit === 'minutes' && typeof arrival.eta_value === 'number' &&
      Number.isFinite(arrival.eta_value) && arrival.eta_value >= 0 && arrival.eta_value <= 60
    if (mapping?.confidence !== 'VERIFIED' || !mapping.local_route_id || startIndex < 0 ||
        age == null || age > 90 || !usableEta) {
      return { ...arrival, journey_check: { status: 'direction_unverified', message: 'A fresh exact route and direction match was not available.' } }
    }

    const options: NonNullable<LiveArrival['journey_check']>['options'] = []
    const indexAfterBoarding = (stopId: string) => orderedIds.indexOf(stopId, startIndex + 1)
    const orderedSubsequence = (stopIds: string[]) => {
      let cursor = startIndex
      for (const stopId of stopIds) {
        const found = orderedIds.indexOf(stopId, cursor)
        if (found < 0) return false
        cursor = found + 1
      }
      return true
    }
    for (const option of result.options ?? []) {
      const first = option.legs?.[0]
      if (option.journey_type === 'direct' && option.route_id === mapping.local_route_id && option.destination?.id) {
        const targetIndex = indexAfterBoarding(option.destination.id)
        if (targetIndex > startIndex && orderedSubsequence((option.stop_sequence ?? []).map(stop => stop.id))) {
          options.push({ first_route_id: option.route_id, first_route_name: option.route_name || arrival.route_name || undefined,
            routes: [], route_names: [arrival.route_name || option.route_name || option.route_id || 'BMTC'],
            journey_type: 'direct', transfers: 0, destination: option.destination.name, connection_guaranteed: false })
        }
        continue
      }
      const legs = option.legs ?? []
      const next = legs[1]
      if (option.journey_type === 'ride_walk' && first &&
          first.route_id === mapping.local_route_id && first.destination?.id &&
          indexAfterBoarding(first.destination.id) > startIndex &&
          orderedSubsequence((first.stop_sequence ?? []).map(stop => stop.id))) {
        options.push({ first_route_id: first.route_id, first_route_name: first.route_name || arrival.route_name || undefined,
          journey_type: 'ride_walk', alight_stop: first.destination.name,
          walking_distance_m: option.final_walk?.distance_m ?? option.walking_distance_m,
          walking_minutes: option.final_walk?.walk_minutes ?? option.walking_minutes,
          routes: [], route_names: [arrival.route_name || first.route_name || first.route_id || 'BMTC'],
          transfers: 0, destination: option.destination?.name, connection_guaranteed: false })
        continue
      }
      if (option.transfers < 1 || !first || !next || first.route_id !== mapping.local_route_id || !first.destination?.id) continue
      const interchangeIndex = indexAfterBoarding(first.destination.id)
      if (interchangeIndex <= startIndex || !orderedSubsequence((first.stop_sequence ?? []).map(stop => stop.id))) continue
      const scheduledDuration = first.scheduled?.duration_seconds ?? (() => {
        const departure = Date.parse(first.scheduled?.departure_at || '')
        const arrive = Date.parse(first.scheduled?.arrival_at || '')
        return Number.isFinite(departure) && Number.isFinite(arrive) && arrive > departure
          ? (arrive - departure) / 1000 : null
      })()
      const nextDeparture = Date.parse(next.scheduled?.departure_at || '')
      if (scheduledDuration == null || !Number.isFinite(nextDeparture)) continue
      const transfer = first.transfer_after
      const walkSeconds = transfer?.type === 'walk' ? (transfer.walk_minutes ?? 0) * 60 : 0
      const estimatedArrival = now + arrival.eta_value! * 60_000 + scheduledDuration * 1000 + walkSeconds * 1000
      const waitSeconds = (nextDeparture - estimatedArrival) / 1000
      const minimumChange = transfer?.minimum_change_seconds ?? 300
      if (waitSeconds < minimumChange || waitSeconds > 30 * 60) continue
      options.push({ first_route_id: first.route_id, first_route_name: first.route_name || arrival.route_name || undefined,
        interchange: first.destination.name, routes: legs.slice(1).map(leg => leg.route_name || leg.route_id),
        route_names: [arrival.route_name || first.route_name || first.route_id || 'BMTC', ...legs.slice(1).map(leg => leg.route_name || leg.route_id)],
        journey_type: 'transfer', alight_stop: first.destination.name,
        walking_distance_m: option.walking_distance_m, walking_minutes: option.walking_minutes,
        transfers: option.transfers, destination: option.destination?.name, connection_guaranteed: false })
    }
    return { ...arrival, journey_check: options.length
      ? { status: 'journey_found', options: options.slice(0, 3), message: 'Exact feed route ID and direction matched GTFS; onward connection timing is scheduled and not guaranteed.' }
      : { status: 'no_feasible_journey', message: 'Direction matched, but no direct or feasible scheduled continuation was found.' } }
  })
  return { ...board, arrivals }
}

function BengaluruClock() {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000)
    return () => window.clearInterval(timer)
  }, [])
  const label = new Date(now).toLocaleTimeString('en-IN', {
    hour: 'numeric',
    minute: '2-digit',
    timeZone: 'Asia/Kolkata',
  })
  return (
    <span className="ist-clock-pill" title="Current local time in Bengaluru (Asia/Kolkata)">
      <Clock3 size={12} aria-hidden="true" />
      <span>Bengaluru · {label} IST</span>
    </span>
  )
}

function friendlyError(error: unknown, language: Language) {
  if (error instanceof ApiError && error.status === 409) {
    const detail = error.detail as { matches?: string[]; error?: string }
    if (detail?.matches?.length) return `${copy[language].ambiguous} ${detail.matches.join(' · ')}`
  }
  if (error instanceof ApiError && error.status === 404) return copy[language].routeError
  return error instanceof Error ? error.message : copy[language].errorTitle
}

function SkeletonList() {
  return <div className="skeleton-stack" aria-label="Loading journey results"><div className="skeleton-card" /><div className="skeleton-card" /></div>
}

type JourneyPathLabel = { journey_type?: JourneyType; interchange?: string; alight_stop?: string; walking_distance_m?: number; routes?: string[] }
function journeyTypeLabel(path: JourneyPathLabel, isKn: boolean) {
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

function ArrivalPanel({ result, language, journeyMode = false }: { result: ArrivalResult; language: Language; journeyMode?: boolean }) {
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
  const arrivalEtaLabel = (item: LiveArrival) => item.eta_value != null
    ? item.eta_unit === 'seconds_provisional'
      ? `~${Math.ceil(item.eta_value / 60)} min`
      : item.eta_unit === 'minutes'
        ? `${Math.ceil(item.eta_value)} min`
        : `${item.eta_value} ${isKn ? 'ಫೀಡ್ ಮೌಲ್ಯ' : 'feed value'}`
    : formatClock(item.predicted_arrival)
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
      {result.search_completeness === 'limited_to_next_12_scheduled_route_patterns' &&
        <p className="result-caveat" role="status">{isKn
          ? 'ಸೀಮಿತ ನೇರ ಪರಿಶೀಲನೆ: GTFS ವೇಳಾಪಟ್ಟಿಯ ಮುಂದಿನ 12 ಮಾರ್ಗ ಮಾದರಿಗಳನ್ನು ಮಾತ್ರ ಪರಿಶೀಲಿಸಲಾಗಿದೆ. Namma BMTCಯಲ್ಲಿ ಕಾಣುವ ಇತರ ಬಸ್‌ಗಳು ಇಲ್ಲಿ ಕಾಣಿಸದಿರಬಹುದು.'
          : 'Limited live coverage: only the next 12 GTFS route patterns were checked. Other buses shown in Namma BMTC may be missing.'}</p>}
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
              <strong className="route-eta-value">{arrivalEtaLabel(item)}</strong>
              <span className={`route-row-status ${statusClass}`}>{!transfer && (direct || rideWalk || (!journeyMode && (tripMatched || directionMatched))) && <span aria-hidden="true">✓ </span>}{statusText}</span>
            </div>
            <details className="live-route-details">
              <summary>{isKn ? `ವಾಹನ ವಿವರಗಳು (${group.arrivals.length})` : `Bus details (${group.arrivals.length})`}</summary>
              <div className="live-route-detail-list">{group.arrivals.map((bus, index) => <div className="live-route-detail" key={`${bus.vehicle_id || bus.registration || 'vehicle'}-${index}`}>
                <span>{bus.registration ? `${isKn ? 'ನೋಂದಣಿ ಸಂಖ್ಯೆ' : 'Plate'} · ${bus.registration}` : bus.vehicle_id ? `${isKn ? 'ವಾಹನ ID' : 'Vehicle ID'} · ${bus.vehicle_id}` : (isKn ? 'ವಾಹನ ಗುರುತು ಲಭ್ಯವಿಲ್ಲ' : 'Vehicle identity unavailable')}</span>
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

function renderChatContent(content: string): ReactNode {
  const parts: ReactNode[] = []
  const links = /\[([^\]\n]+)\]\((https:\/\/[^\s)]+)\)|(https:\/\/[^\s<>]+)/g
  let end = 0
  for (const match of content.matchAll(links)) {
    const index = match.index
    parts.push(content.slice(end, index))
    const url = (match[2] || match[3]).replace(/[.,;!?]+$/, '')
    const suffix = match[3] ? match[3].slice(url.length) : ''
    parts.push(<a key={index} href={url} target="_blank" rel="noopener noreferrer">{match[1] || url}</a>, suffix)
    end = index + match[0].length
  }
  parts.push(content.slice(end))
  return parts
}

function App() {
  const [language, setLanguage] = useState<Language>('en')
  const [dark, setDark] = useState(() => window.localStorage.getItem('bmtc-theme') !== 'light')
  const [tab, setTab] = useState<Tab>('plan')
  const [agent, setAgent] = useState<AgentStatus | null>(null)
  const [origin, setOrigin] = useState('')
  const [destination, setDestination] = useState('')
  const [maxWalkM, setMaxWalkM] = useState<300 | 600 | 900>(() => {
    const saved = Number(window.localStorage.getItem('bmtc-max-walk-m'))
    return saved === 300 || saved === 900 ? saved : 600
  })
  const [journeys, setJourneys] = useState<JourneyResult | null>(null)
  const [journeyQuery,setJourneyQuery]=useState<{origin:string;destination:string;max_walk_m:300|600|900}|null>(null)
  const journeyGeneration=useRef(0)
  const [journeySearchKey, setJourneySearchKey] = useState(0)
  const [journeyLoading, setJourneyLoading] = useState(false)
  const [journeyError, setJourneyError] = useState('')
  const [arrivalStop, setArrivalStop] = useState('')
  const [arrival, setArrival] = useState<ArrivalResult | null>(null)
  const hasArrival=Boolean(arrival)
  const [arrivalLoading, setArrivalLoading] = useState(false)
  const [arrivalError, setArrivalError] = useState('')
  const [locating, setLocating] = useState(false)
  const [nearby, setNearby] = useState<Array<{ name: string; distance_m: number; id?: string }>>([])
  const [locationError, setLocationError] = useState('')
  const [chatMessages, setChatMessages] = useState<ChatMessage[]>([])
  const [chatText, setChatText] = useState('')
  const [chatBusy, setChatBusy] = useState(false)
  const [chatError, setChatError] = useState('')
  const [chatJourneys, setChatJourneys] = useState<JourneyOption[]>([])
  const [chatJourneyResult, setChatJourneyResult] = useState<JourneyResult | null>(null)
  const [chatArrivals, setChatArrivals] = useState<ArrivalResult | null>(null)
  const [chatScroll, setChatScroll] = useState(false)
  const heroRef = useRef<HTMLElement>(null)
  const chatEndRef = useRef<HTMLDivElement>(null)
  const reduceMotion = useReducedMotion()
  const t = copy[language]

  useEffect(() => {
    api<AgentStatus>('/agent/status').then(setAgent).catch(() => setAgent({ available: false, model: '', mode: 'deterministic_only' }))
    document.title = 'BMTC Companion · Bengaluru'
  }, [])

  useEffect(() => {
    document.documentElement.dataset.theme = dark ? 'dark' : 'light'
    window.localStorage.setItem('bmtc-theme', dark ? 'dark' : 'light')
  }, [dark])

  useEffect(() => { chatEndRef.current?.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'nearest' }) }, [chatMessages, chatBusy, reduceMotion])

  const { scrollYProgress } = useScroll({ target: heroRef, offset: ['start start', 'end start'] })
  const heroY = useTransform(scrollYProgress, [0, 1], [0, reduceMotion ? 0 : 64])

  const sortedSuggestions = useMemo(() => t.suggestions, [t])

  const switchStops = () => {
    setOrigin(destination)
    setDestination(origin)
  }

  const refineJourneyWithLive = (query: { origin: string; destination: string; max_walk_m: number }, scheduled: JourneyResult, generation: number) => {
    void api<JourneyResult>('/journeys', jsonPost(query), 20_000).then(live => {
      if (generation === journeyGeneration.current) setJourneys(live)
    }).catch(() => {
      if (generation === journeyGeneration.current) setJourneys({ ...scheduled, client_fallback: 'scheduled_after_live_timeout' })
    })
  }

  const searchJourney = async (event: FormEvent) => {
    event.preventDefault()
    setJourneyError('')
    setJourneys(null)
    if (!origin.trim() || !destination.trim()) { setJourneyError('Enter both stops to plan your journey.'); return }
    const query={origin:origin.trim(),destination:destination.trim(),max_walk_m:maxWalkM}
    journeyGeneration.current+=1
    const generation=journeyGeneration.current
    setJourneyQuery(query)
    setJourneySearchKey(key=>key+1)
    setJourneyLoading(true)
    try {
      const scheduled=await api<JourneyResult>('/journeys/scheduled',jsonPost(query),10_000)
      if (generation === journeyGeneration.current) {
        setJourneys({ ...scheduled, client_fallback: 'checking_live' })
        refineJourneyWithLive(query,scheduled,generation)
      }
    } catch (error) { setJourneyError(friendlyError(error, language)) }
    finally { setJourneyLoading(false) }
  }

  const continueFromStop = useCallback(async (stop: string) => {
    if (!journeys?.destination) return
    setOrigin(stop)
    setJourneyLoading(true)
    setJourneyError('')
    const query={origin:stop,destination:journeys.destination,max_walk_m:maxWalkM}
    journeyGeneration.current+=1
    const generation=journeyGeneration.current
    setJourneyQuery(query)
    setJourneySearchKey(key=>key+1)
    try {
      const scheduled=await api<JourneyResult>('/journeys/scheduled',jsonPost(query),10_000)
      if (generation===journeyGeneration.current) {
        setJourneys({ ...scheduled, client_fallback: 'checking_live' })
        refineJourneyWithLive(query,scheduled,generation)
      }
    } catch (error) { setJourneyError(friendlyError(error,language)) }
    finally { setJourneyLoading(false) }
  },[journeys?.destination,maxWalkM,language])

  const refreshJourney = useCallback(async (signal?: AbortSignal) => {
    const query=journeyQuery
    if (!query) return false
    const generation=journeyGeneration.current
    try {
      // Re-run the same live-aware journey service so the lead live bus and
      // its feasible continuation stay current with the stop board.
      const refreshed=await api<JourneyResult>('/journeys',{...jsonPost(query),signal},20_000)
      if (generation===journeyGeneration.current) {
        setJourneys(refreshed)
        setJourneyError('')
      }
      return true
    } catch {
      return false
    }
  },[journeyQuery])

  const checkArrivals = async (event: FormEvent) => {
    event.preventDefault()
    setArrivalError('')
    setArrival(null)
    if (!arrivalStop.trim()) { setArrivalError('Enter a BMTC stop name first.'); return }
    setArrivalLoading(true)
    const stop=encodeURIComponent(arrivalStop.trim())
    let nearbyResult: NearbyLiveResult | null=null
    const arrivalsPromise=api<ArrivalResult>(`/live/arrivals?stop=${stop}`, {}, 35_000)
      .then((arrivalsResult) => setArrival(current=>({...arrivalsResult,
        nearby_vehicles:current?.nearby_vehicles ?? nearbyResult?.buses ?? [],
        nearby_status:current?.nearby_status ?? nearbyResult?.status ?? 'unavailable',
        nearby_error:current?.nearby_error ?? nearbyResult?.error ?? null,
        nearby_retrieved_at:current?.nearby_retrieved_at ?? nearbyResult?.retrieved_at,
        nearby_radius_m:current?.nearby_radius_m ?? nearbyResult?.search_radius_m,
        nearby_radius_widened:current?.nearby_radius_widened ?? nearbyResult?.radius_widened})))
      .catch((error) => setArrivalError(friendlyError(error,language)))
    try {
      nearbyResult=await api<NearbyLiveResult>(`/live/near-stop?stop=${stop}&radius_m=600`, {}, 20_000)
      setArrival(current=>({...current,stop:nearbyResult?.stop ?? current?.stop,status:'available',nearby_vehicles:nearbyResult?.buses ?? [],
        nearby_status:nearbyResult?.status,nearby_error:nearbyResult?.error || nearbyResult?.empty_message,
        nearby_retrieved_at:nearbyResult?.retrieved_at,nearby_radius_m:nearbyResult?.search_radius_m,
        nearby_radius_widened:nearbyResult?.radius_widened,
        arrivals:current?.arrivals ?? [],upcoming_scheduled_departures:current?.upcoming_scheduled_departures ?? []}))
    } catch (error) {
      setArrival({status:'unavailable',nearby_vehicles:[],nearby_status:'unavailable',
        nearby_error:error instanceof Error?error.message:'Live nearby-bus check failed.',
        arrivals:[],upcoming_scheduled_departures:[]})
    } finally { setArrivalLoading(false) }
    void arrivalsPromise
  }

  useEffect(() => {
    if (tab !== 'arrivals' || !hasArrival || !arrivalStop.trim()) return
    let active=true
    let requestInFlight=false
    const refresh=async () => {
      if (document.visibilityState !== 'visible' || requestInFlight) return
      requestInFlight=true
      const stop=encodeURIComponent(arrivalStop.trim())
      const [boardResult,nearbyResult]=await Promise.allSettled([
        api<ArrivalResult>(`/live/arrivals?stop=${stop}`,{},35_000),
        api<NearbyLiveResult>(`/live/near-stop?stop=${stop}&radius_m=600`,{},20_000),
      ])
      requestInFlight=false
      if (!active) return
      const board=boardResult.status==='fulfilled' ? boardResult.value : null
      const nearby=nearbyResult.status==='fulfilled' ? nearbyResult.value : null
      if (board || nearby) setArrival(current=>current ? {...current,...board,
        stop:board?.stop ?? nearby?.stop ?? current.stop,
        nearby_vehicles:nearby?.buses ?? current.nearby_vehicles ?? [],
        nearby_status:nearby?.status ?? current.nearby_status,
        nearby_error:nearby?.error ?? nearby?.empty_message ?? current.nearby_error,
        nearby_retrieved_at:nearby?.retrieved_at ?? current.nearby_retrieved_at,
        nearby_radius_m:nearby?.search_radius_m ?? current.nearby_radius_m,
        nearby_radius_widened:nearby?.radius_widened ?? current.nearby_radius_widened} : current)
    }
    const timer=window.setInterval(refresh,20_000)
    const onVisibility=()=>{if(document.visibilityState==='visible') void refresh()}
    document.addEventListener('visibilitychange',onVisibility)
    return () => {active=false;window.clearInterval(timer);document.removeEventListener('visibilitychange',onVisibility)}
  },[tab,arrivalStop,hasArrival])

  const useCurrentLocation = () => {
    setLocationError('')
    setNearby([])
    if (!('geolocation' in navigator)) { setLocationError(t.locationUnsupported); return }
    setLocating(true)
    navigator.geolocation.getCurrentPosition(async (position) => {
      try {
        const data = await api<{ stops: Array<{ name: string; distance_m: number; stop_id?: string }> }>('/stops/nearby', jsonPost({ latitude: position.coords.latitude, longitude: position.coords.longitude, radius_m: 1800, limit: 7 }), 12_000)
        setNearby(data.stops.map((stop) => ({ name: stop.name, distance_m: stop.distance_m, id: stop.stop_id })))
        if (data.stops.length === 0) setLocationError('No GTFS stops were found near this location. You can enter a stop manually.')
      } catch (error) { setLocationError(error instanceof Error ? error.message : t.locationUnavailable) }
      finally { setLocating(false) }
    }, (error) => {
      setLocating(false)
      if (error.code === error.PERMISSION_DENIED) setLocationError(t.locationDenied)
      else if (error.code === error.TIMEOUT) setLocationError(t.locationTimeout)
      else setLocationError(t.locationUnavailable)
    }, { enableHighAccuracy: false, timeout: 12_000, maximumAge: 0 })
  }

  const sendChat = async (message = chatText) => {
    const text = message.trim()
    if (!text || chatBusy) return
    const history = chatMessages.slice(-10)
    setChatMessages((items) => [...items, { role: 'user', content: text }])
    setChatText('')
    setChatError('')
    setChatJourneys([])
    setChatJourneyResult(null)
    setChatArrivals(null)
    setChatBusy(true)
    try {
      if (agent?.available) {
        try {
          const response = await api<AgentResponse>('/agent/chat', jsonPost({ message: text, history }), 115_000)
          if (response.status === 'ok' && response.mode === 'gemini_tool_agent') {
            setChatMessages((items) => [...items, { role: 'assistant', content: response.answer || 'I checked the verified BMTC data. See the details below.' }])
            setChatJourneys(response.journeys || [])
            const planResult = response.tool_results?.find((item) => item.tool === 'plan_journey')?.result?.data?.journey_search
            if (planResult) setChatJourneyResult(planResult as JourneyResult)
            const arrivalResult = response.tool_results?.find((item) => item.tool === 'get_live_arrivals')?.result
            if (arrivalResult?.data) setChatArrivals({...arrivalResult.data,
              nearby_vehicles:arrivalResult.data.buses_near_stop ?? [],
              nearby_status:arrivalResult.data.nearby_live_status,
              nearby_retrieved_at:arrivalResult.data.nearby_retrieved_at} as ArrivalResult)
            return
          }
          throw new Error(response.reason || 'Gemini could not complete this request.')
        } catch {
          setChatMessages((items) => [...items, { role: 'assistant', content: t.aiFallback }])
        }
      }
      const fallback = await api<Record<string, any>>('/query', jsonPost({ text,
        previous_origin:chatJourneyResult?.origin,
        previous_destination:chatJourneyResult?.destination }), 35_000)
      if (fallback.intent === 'journey') {
        const result = fallback.result as JourneyResult
        setChatJourneys(result?.options || [])
        setChatJourneyResult(result)
        const count = result?.options?.length ?? 0
        const liveFirst=result?.options?.find(option=>option.live_first_leg && (option.legs?.length ?? 0)>1)
        const liveLegs=liveFirst?.legs ?? []
        const routeLabel=liveLegs.map(leg=>leg.route_name).join(' → ')
        const viaAnswer=result?.via_stop ? (count
          ? `I found ${count} verified timetable option${count===1?'':'s'} through ${result.via_stop}. The route stops are shown in order below.`
          : `I could not verify a journey through ${result.via_stop} within the available BMTC route and timetable data.`) : ''
        const liveAnswer=liveFirst && routeLabel
          ? `A verified nearby ${liveLegs[0]?.route_name} can continue via ${liveLegs[0]?.destination.name}; then take scheduled bus${liveLegs.length>2?'es':''} ${liveLegs.slice(1).map(leg=>leg.route_name).join(' → ')}. The interchange time is timetable-estimated, and the connection is not guaranteed.` : ''
        const answer=viaAnswer || liveAnswer || (count
          ? `I found ${count} timetable option${count === 1 ? '' : 's'}. Live data is labeled separately on each option.` : t.noJourneys)
        setChatMessages((items) => [...items, { role: 'assistant', content: `${agent?.available ? '' : t.aiFallback + ' '}${answer}` }])
      } else if (fallback.intent === 'arrivals') {
        const result = fallback.result as ArrivalResult
        setChatArrivals(result)
        setChatMessages((items) => [...items, { role: 'assistant', content: `${agent?.available ? '' : t.aiFallback + ' '}${result?.arrivals?.length ? 'I found live arrival information for that stop.' : t.noArrivals}` }])
      } else {
        setChatMessages((items) => [...items, { role: 'assistant', content: fallback.clarification || t.noJourneys }])
      }
    } catch (error) {
      setChatError(error instanceof Error ? error.message : 'The BMTC service is unavailable right now.')
    } finally { setChatBusy(false) }
  }

  const setAsOrigin = (stop: StopSuggestion) => {
    setOrigin(stop.name)
    setNearby([])
    setTab('plan')
    setLocationError('')
    document.getElementById('planner-card')?.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'center' })
  }

  const tabContent = (
    <AnimatePresence mode="wait" initial={false}>
      {tab === 'plan' && (
        <motion.div key="plan" className="tab-panel" role="tabpanel" id="panel-plan" aria-labelledby="tab-plan" initial={reduceMotion ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -5 }} transition={{ duration: 0.18 }}>
          <form onSubmit={searchJourney} className="plan-form">
            <div className="journey-inputs">
              <StopAutocomplete label={t.origin} value={origin} placeholder={language === 'kn' ? 'ನಿಲ್ದಾಣದ ಹೆಸರನ್ನು ನಮೂದಿಸಿ' : 'Enter a BMTC stop'} onChange={setOrigin} language={language} leading={<span className="origin-dot" />} />
              <button className="swap-button" type="button" onClick={switchStops} aria-label={language === 'kn' ? 'ಆರಂಭ ಮತ್ತು ಗಮ್ಯವನ್ನು ಬದಲಿಸಿ' : 'Swap starting point and destination'} title="Swap stops"><ArrowDownUp size={17} /></button>
              <StopAutocomplete label={t.destination} value={destination} placeholder={language === 'kn' ? 'ಎಲ್ಲಿ ಹೋಗಬೇಕು?' : 'Where are you going?'} onChange={setDestination} language={language} leading={<span className="destination-dot" />} />
            </div>
            <label className="walk-distance-control">
              <span>{language === 'kn' ? 'ಗರಿಷ್ಠ ನಡಿಗೆ ಅಂತರ' : 'Maximum straight-line walk'}</span>
              <select aria-label={language === 'kn' ? 'ಗರಿಷ್ಠ ನಡಿಗೆ ಅಂತರ' : 'Maximum straight-line walk'} value={maxWalkM}
                onChange={(event) => { const value = Number(event.target.value) as 300 | 600 | 900; setMaxWalkM(value); window.localStorage.setItem('bmtc-max-walk-m', String(value)) }}>
                {[300, 600, 900].map((distance) => <option key={distance} value={distance}>{distance} {language === 'kn' ? 'ಮೀಟರ್' : 'm'}</option>)}
              </select>
            </label>
            <div className="plan-actions">
              <div className="location-group">
                <button className="location-button" type="button" onClick={useCurrentLocation} disabled={locating}>
                  {locating ? <span className="mini-spinner" /> : <LocateFixed size={16} />}
                  <span>{locating ? t.locationLoading : t.currentLocation}</span>
                </button>
                <span className="location-caption">{t.locationCaption}</span>
              </div>
              <button className="primary-button" type="submit" disabled={journeyLoading}>
                {journeyLoading ? <span className="mini-spinner spinner-white" /> : <SearchIcon />}
                {journeyLoading ? t.loading : t.search}<ArrowRight size={17} />
              </button>
            </div>
          </form>
          {locationError && <div className="notice notice-warning" role="status"><span>{locationError}</span><button type="button" aria-label={t.close} onClick={() => setLocationError('')}><X size={15} /></button></div>}
          {nearby.length > 0 && (
            <div className="nearby-panel">
              <div className="nearby-header"><strong>{t.nearby}</strong><button type="button" onClick={() => setNearby([])} aria-label={t.close}><X size={15} /></button></div>
              <p>Distances are {t.straightLine}, not walking distances.</p>
              <div className="nearby-list">{nearby.map((stop, index) => <div className="nearby-stop" key={`${stop.id}-${stop.name}-${index}`}><div><strong>{stop.name}</strong><span>{stop.distance_m} m {t.straightLine}</span></div><button type="button" onClick={() => setAsOrigin({ id: stop.id || stop.name, name: stop.name })}>{t.useAsOrigin}</button></div>)}</div>
            </div>
          )}
          <ResultArea error={journeyError} loading={journeyLoading} empty={!journeys} emptyText={t.noResults}>
            {journeys && <JourneyResults key={journeySearchKey} result={journeys} language={language} journeySearchKey={journeySearchKey}
              onContinueFromStop={continueFromStop} onRefreshJourney={refreshJourney} />}
          </ResultArea>
          <details className="journey-assistant-prompt">
            <summary className="journey-assistant-trigger">
              <span className="journey-assistant-trigger-copy"><span className="ai-icon"><Sparkles size={16} /></span><span><strong>{language === 'kn' ? 'ಬಿಎಂಟಿಸಿ ಸಹಾಯಕರನ್ನು ಕೇಳಿ' : 'Ask your BMTC assistant'}</strong><small>{language === 'kn' ? 'ಪ್ರಯಾಣ ಯೋಜನೆ ಮತ್ತು ನಿಲ್ದಾಣದ ಲೈವ್ ಮಾಹಿತಿಯಿಂದ ಉತ್ತರಗಳು' : 'Answers use the journey planner and live stop feed'}</small></span></span>
              <span className={`ai-status ${agent?.available ? 'ai-status-ready' : ''}`}><i />{agent?.available ? t.aiReady : 'Grounded mode'}</span>
            </summary>
            <div className="journey-assistant-content">
              {chatMessages.slice(-2).map((message,index)=><p className={`assistant-inline-message message-${message.role}`} key={`${message.role}-${index}`}>{message.role === 'assistant' ? renderChatContent(message.content) : message.content}</p>)}
              <form className="chat-input-row" onSubmit={(event)=>{event.preventDefault();void sendChat()}}>
                <input value={chatText} onChange={(event)=>setChatText(event.target.value)} placeholder={t.askPlaceholder} aria-label={t.askPlaceholder} maxLength={1800} disabled={chatBusy}/>
                <button className="send-button" type="submit" disabled={!chatText.trim()||chatBusy} aria-label={t.send}>{chatBusy?<span className="mini-spinner"/>:<Send size={17}/>}</button>
              </form>
              {chatError && <div className="notice notice-error" role="alert">{chatError}</div>}
            </div>
          </details>
        </motion.div>
      )}
      {tab === 'arrivals' && (
        <motion.div key="arrivals" className="tab-panel" role="tabpanel" id="panel-arrivals" aria-labelledby="tab-arrivals" initial={reduceMotion ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -5 }} transition={{ duration: 0.18 }}>
          <form className="arrivals-form" onSubmit={checkArrivals}>
            <StopAutocomplete label={t.arrivalsAt} value={arrivalStop} placeholder={language === 'kn' ? 'ನಿಲ್ದಾಣದ ಹೆಸರನ್ನು ನಮೂದಿಸಿ' : 'e.g. Central Silk Board'} onChange={setArrivalStop} language={language} leading={<Clock3 size={17} />} />
            <button className="primary-button arrivals-submit" type="submit" disabled={arrivalLoading}>{arrivalLoading ? <span className="mini-spinner spinner-white" /> : <Clock3 size={17} />}{arrivalLoading ? t.loading : t.checkArrivals}<ArrowRight size={17} /></button>
          </form>
          <ResultArea error={arrivalError} loading={arrivalLoading} empty={!arrival} emptyText={language === 'kn' ? 'ಆಗಮನ ನೋಡಲು ನಿಲ್ದಾಣವನ್ನು ಆಯ್ಕೆಮಾಡಿ.' : 'Choose a stop to see arrival information.'}>
            {arrival && <ArrivalPanel result={arrival} language={language} />}
          </ResultArea>
        </motion.div>
      )}
      {tab === 'ask' && (
        <motion.div key="ask" className="tab-panel chat-panel" role="tabpanel" id="panel-ask" aria-labelledby="tab-ask" initial={reduceMotion ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -5 }} transition={{ duration: 0.18 }}>
          <div className="chat-header"><div><span className="ai-icon"><Sparkles size={16} /></span><div><strong>BMTC travel assistant</strong><small>Answers grounded in BMTC journey tools</small></div></div><span className={`ai-status ${agent?.available ? 'ai-status-ready' : ''}`}><i />{agent?.available ? t.aiReady : t.aiOff}</span></div>
          <div className={`chat-history ${chatScroll ? 'chat-history-active' : ''}`} onScroll={(event) => setChatScroll(event.currentTarget.scrollTop > 4)} aria-live="polite">
            {chatMessages.length === 0 ? <div className="chat-empty"><div className="chat-empty-icon"><Sparkles size={18} /></div><p>{t.noMessages}</p></div> : chatMessages.map((message, index) => <div className={`chat-message message-${message.role}`} key={`${index}-${message.role}`}><span className="message-avatar">{message.role === 'user' ? 'Y' : <BusFront size={14} />}</span><p>{message.role === 'assistant' ? renderChatContent(message.content) : message.content}</p></div>)}
            {chatBusy && <div className="chat-message message-assistant"><span className="message-avatar"><BusFront size={14} /></span><p className="typing-indicator"><i /><i /><i /></p></div>}
            <div ref={chatEndRef} />
          </div>
          {chatMessages.length === 0 && <div className="suggestion-chips">{sortedSuggestions.map((suggestion) => <button type="button" key={suggestion} onClick={() => void sendChat(suggestion)} disabled={chatBusy}>{suggestion}<ArrowRight size={13} /></button>)}</div>}
          <form className="chat-input-row" onSubmit={(event) => { event.preventDefault(); void sendChat() }}>
            <input value={chatText} onChange={(event) => setChatText(event.target.value)} placeholder={t.askPlaceholder} aria-label={t.askPlaceholder} maxLength={1800} disabled={chatBusy} />
            <button className="send-button" type="submit" disabled={!chatText.trim() || chatBusy} aria-label={t.send}><Send size={17} /></button>
          </form>
          {chatError && <div className="notice notice-error" role="alert">{chatError}</div>}
          {chatJourneys.length > 0 && <div className="chat-structured-results"><JourneyResults result={chatJourneyResult || { options: chatJourneys }} language={language} /></div>}
          {chatArrivals && <ArrivalPanel result={chatArrivals} language={language} />}
        </motion.div>
      )}
    </AnimatePresence>
  )

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-inner">
          <a className="brand" href="#top" aria-label="BMTC Companion home"><span className="brand-mark"><BusFront size={21} strokeWidth={2.2} /></span><span><strong>BMTC</strong><small>COMPANION</small></span></a>
          <nav className="header-nav" aria-label="Main navigation"><a href="#plan-section">Plan a ride</a><a href="#fleet">The fleet</a></nav>
          <div className="header-tools">
            <div className="language-switch" role="group" aria-label="Language">
              <button type="button" className={language === 'en' ? 'selected' : ''} onClick={() => setLanguage('en')}>EN</button><span aria-hidden="true">/</span><button type="button" className={language === 'kn' ? 'selected' : ''} onClick={() => setLanguage('kn')}>ಕನ್ನಡ</button>
            </div>
            <button className="theme-button" type="button" aria-label={dark ? 'Use light theme' : 'Use dark theme'} onClick={() => setDark((value) => !value)}>{dark ? <Sun size={17} /> : <Moon size={17} />}</button>
          </div>
        </div>
      </header>

      <main id="top">
        <section className="hero" ref={heroRef} aria-labelledby="hero-title">
          <motion.img className="hero-photo" src="/images/hero-big10.webp" alt="A BMTC city bus on a tree-lined Bengaluru street" loading="eager" fetchPriority="high" style={{ y: heroY }} initial={reduceMotion ? false : { scale: 1.055 }} animate={{ scale: 1 }} transition={{ duration: reduceMotion ? 0 : 1.15, ease: [0.2, 0.7, 0.2, 1] }} />
          <div className="hero-shade" />
          <div className="hero-copy"><span className="hero-eyebrow"><span />{t.heroEyebrow}</span><h1 id="hero-title">{t.heroTitle}</h1><p>{t.heroText}</p><a href="#plan-section" className="hero-link">Plan your ride <ArrowRight size={17} /></a></div>
          <div className="hero-credit">Photo: Ramesh NG / Wikimedia Commons · CC BY-SA 2.0</div>
        </section>

        <section className="planner-wrap" id="plan-section" aria-label="Journey tools">
          <div className="planner-card" id="planner-card">
            <div className="planner-card-top"><div><span className="section-kicker">YOUR NEXT RIDE</span><h2>Where to?</h2></div><div className="planner-meta"><BengaluruClock /><div className="data-source-note"><span className="data-source-dot" />GTFS schedules · live when verified</div></div></div>
            {tabContent}
          </div>
        </section>

        <section className="fleet-section" id="fleet">
          <motion.div className="section-heading" initial={reduceMotion ? false : { opacity: 0, y: 12 }} whileInView={{ opacity: 1, y: 0 }} viewport={{ once: true, amount: 0.3 }} transition={{ duration: 0.45 }}>
            <div><span className="section-kicker">{language === 'en' ? 'BUILT FOR BENGALURU' : 'ಬೆಂಗಳೂರಿಗಾಗಿ ನಿರ್ಮಿತ'}</span><h2>{t.fleetTitle}</h2><p>{t.fleetIntro}</p></div><span className="fleet-count"><BusFront size={17} />{language === 'en' ? '4 service types' : '4 ಸೇವಾ ಪ್ರಕಾರಗಳು'}</span>
          </motion.div>
          <motion.div className="fleet-grid fleet-grid-four">
            {fleetItems.map((item, index) => <FleetCard key={item.id} item={item} index={index} language={language} tags={t.fleetTags} note={t.fleetPhotoNote} />)}
          </motion.div>
        </section>

        <motion.section
          className="fleet-showcase"
          aria-labelledby="fleet-tagline"
          initial={reduceMotion ? false : { opacity: 0, y: 16 }}
          whileInView={{ opacity: 1, y: 0 }}
          viewport={{ once: true, amount: 0.2 }}
          transition={{ duration: 0.45 }}
        >
          <figure className="fleet-showcase-frame">
            <div className="fleet-showcase-media">
              <img
                src="/images/bmtc-fleet-lineup.webp"
                alt={t.fleetShowcaseAlt}
                width={1024}
                height={576}
                loading="lazy"
              />
            </div>
            <figcaption className="fleet-showcase-caption">
              <span className="section-kicker">{t.fleetShowcaseKicker}</span>
              <div className="fleet-showcase-details">
                <p id="fleet-tagline" className="fleet-showcase-tagline">{t.fleetTagline}</p>
                <div className="fleet-type-list" aria-label={language === 'en' ? 'Bus types depicted' : 'ಚಿತ್ರದಲ್ಲಿರುವ ಬಸ್ ಪ್ರಕಾರಗಳು'}>
                  {t.fleetTypes.map((type) => <span className="fleet-type-chip" key={type}>{type}</span>)}
                </div>
                <p className="fleet-art-note">{t.fleetArtworkNote}</p>
              </div>
            </figcaption>
          </figure>
        </motion.section>

        <motion.section className="majestic-banner" initial={reduceMotion ? false : { opacity: 0, y: 14 }} whileInView={{ opacity: 1, y: 0 }} viewport={{ once: true, amount: 0.25 }} transition={{ duration: 0.45 }} aria-label={t.majestic}>
          <img src="/images/majestic-kbs2026.webp" alt="Rows of buses at Kempegowda Bus Station in Bengaluru" loading="eager" fetchPriority="high" />
          <div className="majestic-shade" />
          <div className="majestic-copy"><span className="section-kicker">THE CITY’S CENTRAL HUB</span><h2>{t.majestic}</h2><p>{t.majesticCaption}</p></div>
          <span className="majestic-credit">Gpkp / Wikimedia Commons · CC BY-SA 4.0</span>
        </motion.section>
      </main>

      <footer className="site-footer">
        <div className="footer-brand"><span className="brand-mark"><BusFront size={20} /></span><div><strong>BMTC Companion</strong><small>Move through Bengaluru with confidence.</small></div></div>
        <p className="footer-note">{t.dataNote}</p>
        <a className="credits-link" href="/CREDITS.md" target="_blank" rel="noreferrer">{t.credits}<ArrowRight size={15} /></a>
        <div className="footer-bottom"><span>Independent community project · Not affiliated with BMTC</span><span>Designed for Bengaluru <span className="footer-heart">♥</span></span></div>
      </footer>
    </div>
  )
}

function SearchIcon() { return <span className="search-icon" aria-hidden="true" /> }

function ResultArea({ children, error, loading, empty, emptyText }: { children: ReactNode; error: string; loading: boolean; empty: boolean; emptyText: string }) {
  if (loading) return <div className="result-area"><SkeletonList /></div>
  if (error) return <div className="result-area"><div className="inline-error" role="alert"><span className="error-symbol">!</span><div><strong>We couldn’t complete that search</strong><p>{error}</p></div></div></div>
  if (empty) return <div className="result-area"><div className="result-empty"><span className="empty-icon"><BusFront size={19} /></span><p>{emptyText}</p></div></div>
  return <div className="result-area">{children}</div>
}

function JourneyResults({ result, language, journeySearchKey = 0, onContinueFromStop, onRefreshJourney }: {
  result: JourneyResult; language: Language; journeySearchKey?: number
  onContinueFromStop?: (stop: string) => void | Promise<void>
  onRefreshJourney?: (signal?: AbortSignal) => Promise<boolean>
}) {
  const t = copy[language]
  const [now, setNow] = useState(() => Date.now())
  const [fallbackStopBoard,setFallbackStopBoard]=useState<ArrivalResult | null>(()=>result.live_stop_board ??
    (result.client_fallback === 'scheduled_after_live_timeout'
      ? { stop: result.options?.[0]?.origin, status: 'loading', arrivals: [], upcoming_scheduled_departures: [] }
      : null))
  const stopBoard=result.client_fallback==='scheduled_after_live_timeout'
    ? fallbackStopBoard ?? result.live_stop_board : result.live_stop_board ?? fallbackStopBoard
  const [journeyRefreshFailed,setJourneyRefreshFailed]=useState(false)
  const [journeyRefreshing,setJourneyRefreshing]=useState(false)
  const refreshFallbackBoard=useCallback(async(signal?:AbortSignal)=>{
    if(!result.origin)return false
    try {
      const board=await api<ArrivalResult>(`/live/arrivals?stop=${encodeURIComponent(result.origin)}`,{signal},35_000)
      setFallbackStopBoard(withFallbackJourneyChecks(board,result))
      return true
    } catch {
      if(!signal?.aborted)setFallbackStopBoard(previous=>({...previous,stop:previous?.stop??result.options?.[0]?.origin,
        status:'unavailable',error:'Live stop board could not be refreshed.'}))
      return false
    }
  },[result])
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000)
    return () => window.clearInterval(timer)
  }, [])
  useEffect(() => {
    if (!result.origin || !onRefreshJourney) return
    let active=true
    let scheduleRefreshInFlight=false
    let requestController:AbortController|null=null
    const refreshSchedule=async()=>{
      if(document.visibilityState!=='visible'||!onRefreshJourney||scheduleRefreshInFlight)return
      scheduleRefreshInFlight=true
      const controller=new AbortController()
      requestController=controller
      setJourneyRefreshing(true)
      try {
        const isFallback=result.client_fallback==='scheduled_after_live_timeout'
        const journeyUpdated=isFallback
          ? (await Promise.all([onRefreshJourney(controller.signal),refreshFallbackBoard(controller.signal)]))[0]
          : await onRefreshJourney(controller.signal)
        if(active&&!controller.signal.aborted)setJourneyRefreshFailed(!journeyUpdated)
      } catch {
        if(active&&!controller.signal.aborted)setJourneyRefreshFailed(true)
      } finally {
        if(requestController===controller) {
          requestController=null
          scheduleRefreshInFlight=false
          if(active)setJourneyRefreshing(false)
        }
      }
    }
    const scheduleTimer=window.setInterval(()=>void refreshSchedule(),20_000)
    if(result.client_fallback==='scheduled_after_live_timeout') void refreshSchedule()
    const onVisibility=()=>{
      if(document.visibilityState==='hidden') {
        requestController?.abort()
        requestController=null
        scheduleRefreshInFlight=false
        setJourneyRefreshing(false)
      } else void refreshSchedule()
    }
    document.addEventListener('visibilitychange',onVisibility)
    return()=>{active=false;requestController?.abort();window.clearInterval(scheduleTimer);document.removeEventListener('visibilitychange',onVisibility)}
  },[result.origin,result.client_fallback,result.options,journeySearchKey,onRefreshJourney,refreshFallbackBoard])
  const searchStoppedForTime = result.candidate_limits?.time_budget_exceeded === true
  const showPartialLiveFirst = result.client_fallback === 'scheduled_after_live_timeout' || searchStoppedForTime
  const fallbackLiveArrival = (stopBoard?.arrivals ?? [])
    .filter(item => item.journey_check?.status === 'journey_found' && item.eta_unit === 'minutes' && item.eta_value != null)
    .sort((a, b) => (a.eta_value ?? Number.MAX_SAFE_INTEGER) - (b.eta_value ?? Number.MAX_SAFE_INTEGER))[0]
  const fallbackPath = fallbackLiveArrival?.journey_check?.options?.[0]
  const fallbackLiveCard = showPartialLiveFirst && fallbackLiveArrival ? <article className="journey-card">
    <div className="journey-topline"><div className="route-mark"><BusFront size={16} />{fallbackLiveArrival.route_name || fallbackLiveArrival.route_id || 'BMTC'}</div>
      <span className="status-chip status-live">{language === 'kn' ? 'ಲೈವ್ ಫೀಡ್' : 'LIVE FEED'}</span></div>
    <div className="journey-title-row"><div className="route-title-group"><h3>{result.origin || (language === 'kn' ? 'ಪ್ರಾರಂಭ' : 'Origin')} <ArrowRight size={14} /> {result.destination || (language === 'kn' ? 'ಗಮ್ಯಸ್ಥಾನ' : 'Destination')}</h3>
      <p>{language === 'kn' ? `ಸುಮಾರು ${Math.ceil(fallbackLiveArrival.eta_value!)} ನಿಮಿಷ (ಲೈವ್ ಫೀಡ್)` : `about ${Math.ceil(fallbackLiveArrival.eta_value!)} min (live feed)`}</p></div>
      <span className="transfer-tag">{journeyTypeLabel(fallbackPath ?? {}, language === 'kn')}</span></div>
    {fallbackPath?.journey_type === 'transfer' && <p className="result-caveat">{(fallbackPath.routes || fallbackPath.route_names || []).join(' → ')}</p>}
    <p className="result-caveat">{language === 'kn' ? 'ನಿಖರ ಬಸ್ ಪ್ರಯಾಣ ಪರಿಶೀಲನೆಯಾಗಿಲ್ಲ; ಬಸ್ ಫಲಕ ಪರಿಶೀಲಿಸಿ.' : 'Exact bus trip not verified; check the destination board.'}</p>
  </article> : null
  const timeLimitMessage = language === 'kn'
    ? `ಹುಡುಕಾಟವು ${result.candidate_limits?.time_budget_seconds ?? '—'} ಸೆಕೆಂಡ್ ಸಮಯ ಮಿತಿಯಲ್ಲಿ ನಿಂತಿತು; ಫಲಿತಾಂಶಗಳು ಭಾಗಶಃ ಇರಬಹುದು.`
    : `Search stopped at its ${result.candidate_limits?.time_budget_seconds ?? '—'} second time budget; results may be partial. Limit hit: search time.`
  if (!result.options?.length) return <>
    {stopBoard && <ArrivalPanel result={stopBoard} language={language} />}
    {fallbackLiveCard}
    <div className="result-empty"><span className="empty-icon"><BusFront size={19} /></span><p>{t.noJourneys}</p></div>
    {searchStoppedForTime && <p className="result-caveat" role="status">{timeLimitMessage}</p>}
  </>
  const displayed = result.options.filter(option => {
    if (!showPartialLiveFirst || option.live_first_leg) return true
    const departure = option.legs?.[0]?.scheduled?.departure_at || option.scheduled?.departure_at
    const departureMs = departure ? Date.parse(departure) : Number.NaN
    return !Number.isFinite(departureMs) || departureMs >= now
  }).slice(0, 8)
  const hasPassed = displayed.some((option) => {
    const dep = option.scheduled?.departure_at
    if (!dep) return false
    const ms = Date.parse(dep)
    return Number.isFinite(ms) && ms < now
  })
  const hasLiveStopData=Boolean(stopBoard?.arrivals?.length) || Boolean(stopBoard?.nearby_vehicles?.length)
  const nearestLiveOption = displayed.find(option => option.live_first_leg)
  const directOption = displayed.find(option => option.journey_type === 'direct')
  const recommendation = nearestLiveOption?.journey_type === 'direct' ? nearestLiveOption : directOption ?? nearestLiveOption ?? displayed[0]
  const optionRouteNames = (option: JourneyOption) => option.legs?.length
    ? option.legs.map(leg => leg.route_name || leg.route_id).join(' → ')
    : option.route_name || option.route_id || 'BMTC'
  const liveEtaText = (option: JourneyOption) => {
    const seconds = option.live_first_leg?.boarding_eta_seconds
    if (typeof seconds !== 'number') return 'live bus nearby'
    const minutes = Math.ceil(seconds / 60)
    return option.live_first_leg?.boarding_eta_source_unit === 'minutes'
      ? `about ${minutes} min (live feed)` : `about ${minutes} min (provisional feed ETA)`
  }
  const recommendationMessage = (() => {
    if (!recommendation) return language === 'kn' ? 'ಹೊಂದುವ ಪ್ರಯಾಣ ಆಯ್ಕೆ ಇಲ್ಲ.' : 'No matching journey option is available.'
    const routeText = optionRouteNames(recommendation)
    const departure = recommendation.legs?.[0]?.scheduled?.departure_at || recommendation.scheduled?.departure_at
    const liveText = recommendation.live_first_leg ? `Nearest bus: ${recommendation.live_first_leg.route_name || recommendation.live_first_leg.route_id || 'BMTC'} at ${result.origin}, ${liveEtaText(recommendation)}.` : ''
    const scheduledText = departure ? `Scheduled departure ${formatClock(departure)}.` : ''
    if (language === 'kn') {
      if (!nearestLiveOption && fallbackLiveArrival) {
        const path = fallbackLiveArrival.journey_check?.options?.[0]
        if (directOption && path?.journey_type === 'transfer') return `ನೇರ ವೇಳಾಪಟ್ಟಿ ಆಯ್ಕೆ: ${optionRouteNames(directOption)} (${scheduledText}). ಹತ್ತಿರದ ದಿಕ್ಕು-ಪರಿಶೀಲಿಸಿದ ಲೈವ್ ಬಸ್ ${fallbackLiveArrival.route_name || 'BMTC'} ಸುಮಾರು ${Math.ceil(fallbackLiveArrival.eta_value!)} ನಿಮಿಷಗಳಲ್ಲಿ; ${path.route_names?.join(' → ')} ಮೂಲಕ ${path.interchange || 'ಮಧ್ಯದ ನಿಲ್ದಾಣ'}ನಲ್ಲಿ ಬದಲಿಸಿ. ಮುಂದಿನ ಬಸ್ ವೇಳಾಪಟ್ಟಿಯದು; ಸಂಪರ್ಕ ಖಚಿತವಲ್ಲ.`
        const onward = path?.journey_type === 'transfer'
          ? `${path.route_names?.join(' → ')} ಮೂಲಕ ${path.interchange || 'ಮಧ್ಯದ ನಿಲ್ದಾಣ'}ನಲ್ಲಿ ಬದಲಿಸಿ; ಮುಂದಿನ ಬಸ್ ವೇಳಾಪಟ್ಟಿಯದು, ಸಂಪರ್ಕ ಖಚಿತವಲ್ಲ.`
          : path?.journey_type === 'ride_walk'
            ? `${path.alight_stop || 'ಮಧ್ಯದ ನಿಲ್ದಾಣ'}ನಲ್ಲಿ ಇಳಿದು ಸುಮಾರು ${path.walking_distance_m ?? '—'} ಮೀ ನೇರ ಅಂತರ ನಡೆದು ಹೋಗಿ.`
            : path?.journey_type === 'direct' ? 'GTFS ನಿಲ್ದಾಣ ಕ್ರಮವು ಗಮ್ಯಸ್ಥಾನಕ್ಕೆ ನೇರ ದಾರಿಯನ್ನು ದೃಢಪಡಿಸುತ್ತದೆ.' : 'ಗಮ್ಯಸ್ಥಾನದ ಮಾರ್ಗವನ್ನು ಖಚಿತಪಡಿಸಲು ಸಾಕಷ್ಟು ಮಾಹಿತಿ ಇಲ್ಲ.'
        return `${result.origin} ನಿಲ್ದಾಣದ ಹತ್ತಿರದ ದಿಕ್ಕು-ಪರಿಶೀಲಿಸಿದ ಬಸ್ ${fallbackLiveArrival.route_name || 'BMTC'} ಸುಮಾರು ${Math.ceil(fallbackLiveArrival.eta_value!)} ನಿಮಿಷಗಳಲ್ಲಿ. ${onward} ನಿಖರ ಬಸ್ ಪ್ರಯಾಣ ತಿಳಿದಿಲ್ಲ; ಹತ್ತುವ ಮೊದಲು ಫಲಕ ನೋಡಿ.`
      }
      if (recommendation.live_first_leg && recommendation.final_walk) return `${result.origin} ನಿಲ್ದಾಣದ ಹತ್ತಿರದ ದಿಕ್ಕು-ಹೊಂದಿದ ಬಸ್ ${recommendation.live_first_leg.route_name || 'BMTC'} (${liveEtaText(recommendation)}). ${recommendation.final_walk.from_stop.name}ನಲ್ಲಿ ಇಳಿದು, ಗಮ್ಯಸ್ಥಾನಕ್ಕೆ ಸುಮಾರು ${recommendation.final_walk.distance_m} ಮೀ ನೇರ ಅಂತರ (ಸುಮಾರು ${recommendation.final_walk.walk_minutes} ನಿಮಿಷ) ನಡೆದು ಹೋಗಿ. ಬಸ್ ಮತ್ತು ನಡಿಗೆಯ ಸಮಯ ಅಂದಾಜು; ನಡೆದು ಹೋಗುವ ದಾರಿ ಪರಿಶೀಲನೆಯಾಗಿಲ್ಲ. ಹತ್ತುವ ಮೊದಲು ಬಸ್ ಫಲಕ ನೋಡಿ.`
      if (recommendation.live_first_leg) {
        const pathText = recommendation.journey_type === 'direct'
          ? 'ದಿಕ್ಕು ಪರಿಶೀಲಿಸಿದ GTFS ಕ್ರಮವು ನೇರ ಪ್ರಯಾಣವನ್ನು ತೋರಿಸುತ್ತದೆ.'
          : recommendation.journey_type === 'ride_walk'
            ? `${recommendation.alight_stop || 'ಮಧ್ಯದ ನಿಲ್ದಾಣ'}ನಲ್ಲಿ ಇಳಿದು ಸುಮಾರು ${recommendation.walking_distance_m ?? '—'} ಮೀ ನೇರ ಅಂತರ ನಡೆದು ಹೋಗಿ.`
            : recommendation.journey_type === 'transfer'
              ? `${routeText} ಮೂಲಕ ${recommendation.legs?.[0]?.destination?.name || 'ಮಧ್ಯದ ನಿಲ್ದಾಣ'}ನಲ್ಲಿ ಬದಲಿಸಿ.`
              : 'ಗಮ್ಯಸ್ಥಾನದ ಮಾರ್ಗವನ್ನು ಖಚಿತಪಡಿಸಲು ಸಾಕಷ್ಟು ಮಾಹಿತಿ ಇಲ್ಲ.'
        return `${result.origin} ನಿಲ್ದಾಣದ ಹತ್ತಿರದ ದಿಕ್ಕು-ಹೊಂದಿದ ಬಸ್ ${recommendation.live_first_leg.route_name || 'BMTC'} (${liveEtaText(recommendation)}). ${pathText} ಬಸ್‌ನ ನಿಖರ ಪ್ರಯಾಣ ಗುರುತಿಸಲಾಗಿಲ್ಲ; ಹತ್ತುವ ಮೊದಲು ಗಮ್ಯಸ್ಥಾನ ಫಲಕ ನೋಡಿ. ಮುಂದಿನ ಬಸ್‌ಗಳು ವೇಳಾಪಟ್ಟಿಯವು; ಸಂಪರ್ಕ ಖಚಿತವಲ್ಲ.`
      }
      return `${recommendation.origin?.name || result.origin} → ${recommendation.destination?.name || result.destination}: ${routeText}. ${scheduledText} This is scheduled; no live bus with a verified direction and feasible path was found.`
    }
    if (!nearestLiveOption && fallbackLiveArrival) {
      const path = fallbackLiveArrival.journey_check?.options?.[0]
      const route = fallbackLiveArrival.route_name || path?.first_route_name || 'BMTC'
      if (directOption && path?.journey_type === 'transfer') return `Direct scheduled option first: ${optionRouteNames(directOption)} (${scheduledText}). The nearest direction-matched live bus is ${route}, about ${Math.ceil(fallbackLiveArrival.eta_value!)} min away; the timetable suggests changing at ${path.interchange || 'the interchange'} to ${path.routes?.join(' → ') || 'the scheduled onward bus'}. The connection is not guaranteed.`
      const onward = path?.journey_type === 'transfer'
        ? ` The timetable suggests ${path.route_names?.join(' → ')} via ${path.interchange || 'the interchange'}; the onward bus is scheduled and the connection is not guaranteed.`
        : path?.journey_type === 'ride_walk'
          ? ` Ride to ${path.alight_stop || 'the alighting stop'}, then walk about ${path.walking_distance_m ?? '—'} m straight-line.`
          : path?.journey_type === 'direct'
            ? ` Its mapped GTFS direction serves ${result.destination} directly.`
            : ' Its path to the destination is not verified.'
      return `Nearest bus: ${route} at ${result.origin}, about ${Math.ceil(fallbackLiveArrival.eta_value!)} min by the live stop feed. ${onward} The exact bus trip is unknown; check its destination board. Arrival at your destination remains a timetable estimate.`
    }
    if (recommendation.live_first_leg) {
      if (recommendation.final_walk) return `${liveText} Ride ${recommendation.live_first_leg.route_name || 'this bus'} to ${recommendation.final_walk.from_stop.name}, then walk about ${recommendation.final_walk.distance_m} m straight-line (about ${recommendation.final_walk.walk_minutes} min) to ${result.destination}. Bus running time and walking time are estimates; the pedestrian path is not verified. Check the destination board before boarding.`
      if (recommendation.journey_type === 'direct') return `${liveText} The matched ordered timetable path is direct to ${result.destination}; its destination arrival is a scheduled running-time estimate, not a live prediction. The bus trip itself is unknown, so check the destination board.`
      if (recommendation.journey_type === 'ride_walk') return `${liveText} Ride to ${recommendation.alight_stop || 'the alighting stop'}, then walk about ${recommendation.walking_distance_m ?? '—'} m straight-line. The bus trip and walking path are estimates; check the destination board.`
      const interchange = recommendation.legs?.[0]?.destination?.name || 'the interchange'
      const onward = recommendation.legs?.slice(1).map(leg => leg.route_name || leg.route_id).join(' → ') || 'the scheduled connecting bus'
      return `${liveText} This option goes ${routeText}, changing at ${interchange}; take ${onward} onward. The continuation and transfer timing are scheduled estimates, not guaranteed connections. Check the first bus’s destination board.`
    }
    if (directOption && nearestLiveOption && nearestLiveOption.journey_type === 'transfer') {
      const interchange = nearestLiveOption.legs?.[0]?.destination?.name || 'the interchange'
      return `Direct option first: ${optionRouteNames(directOption)} (${scheduledText}). The nearest direction-matched live option is ${optionRouteNames(nearestLiveOption)} (${liveEtaText(nearestLiveOption)}), changing at ${interchange}; onward service is scheduled and the connection is not guaranteed.`
    }
    return `${recommendation.origin?.name || result.origin} → ${recommendation.destination?.name || result.destination}: ${routeText}. ${scheduledText} This is a scheduled timetable option.`
  })()
  return (
    <div className="journey-results">
      <div className="results-heading">
        <div>
          <span className="eyebrow">{result.options.length} {language === 'kn' ? 'ಪ್ರಯಾಣ ಆಯ್ಕೆಗಳು' : 'JOURNEY OPTIONS'}</span>
          <h3>{result.origin || result.options[0]?.origin?.name} <ArrowRight size={16} /> {result.destination || result.options[0]?.destination?.name}</h3>
        </div>
        <div className="results-heading-meta">
          {result.retrieved_at && <span className="data-stamp">Updated {formatClockSeconds(result.retrieved_at)}</span>}
          {journeyRefreshing && <span className="data-stamp journey-refreshing">Refreshing…</span>}
          <div className={`result-classification ${(['live','route_level_live','nearby_live'].includes(result.classification || '') || hasLiveStopData) ? 'classification-live' : ''}`}>
            {result.classification === 'nearby_live' ? <><span className="status-dot" />LIVE BUSES · TIMETABLE OPTIONS</> : ['live','route_level_live'].includes(result.classification || '') ? <><span className="status-dot" />LIVE DATA</> : hasLiveStopData ? <><span className="status-dot" />LIVE AT STOP · SCHEDULED JOURNEYS</> : 'SCHEDULED OPTIONS'}
          </div>
        </div>
      </div>
      {journeyRefreshFailed && <p className="result-caveat" role="status">Journey options could not be recalculated; the previous results remain visible. Live stop data may still refresh. Tap “Find my bus” to retry.</p>}
      {result.client_fallback && <p className="result-caveat" role="status">{language === 'kn'
        ? result.client_fallback === 'checking_live' ? 'ವೇಳಾಪಟ್ಟಿ ಆಯ್ಕೆಗಳನ್ನು ತೋರಿಸಿದ್ದೇವೆ; ಲೈವ್ ಮಾರ್ಗ ಹೊಂದಾಣಿಕೆ ಪರಿಶೀಲಿಸುತ್ತಿದೆ.' : 'ಲೈವ್ ಮಾರ್ಗ ಹೊಂದಾಣಿಕೆ ಸಮಯ ಮೀರಿತು; ವೇಳಾಪಟ್ಟಿ ಆಯ್ಕೆಗಳು ತೋರಿಸಲಾಗಿದೆ. ನಿಲ್ದಾಣದ ಲೈವ್ ಆಗಮನಗಳು ಕೆಳಗಿವೆ.'
        : result.client_fallback === 'checking_live' ? 'Timetable options are ready; checking for live journey matches…' : 'Live journey matching timed out; these options use the timetable. Live arrivals at your stop are shown below.'}</p>}
      <div className="journey-results-layout">
        <div className="journey-results-main">
          {stopBoard && <div className="stop-feed-inline"><ArrivalPanel result={stopBoard} language={language} journeyMode /></div>}
          {searchStoppedForTime && <p className="result-caveat" role="status">{timeLimitMessage}</p>}
          {hasPassed && <p className="result-stale-hint">Some listed departures have now passed in Bengaluru time. Search again for updated upcoming services.</p>}
          {fallbackLiveCard}
          {displayed.map((option, index) => <div key={`${option.route_id}-${index}`}>
            <JourneyCard option={option} index={index} />
            {(option.legs?.length ?? 0)>1 && !option.live_first_leg && option.legs?.[0]?.destination?.name && <button className="location-button continue-from-stop" type="button" onClick={()=>void onContinueFromStop?.(option.legs![0].destination.name)}>
              <Navigation size={15} /> At {option.legs[0].destination.name}? Continue from this stop
            </button>}
          </div>)}
        </div>
        <aside className="journey-results-aside">
          <section className="journey-assistant-summary" aria-live="polite">
            <div className="journey-assistant-title"><span className="ai-icon"><Sparkles size={16} /></span><strong>{language === 'kn' ? 'ಹತ್ತಿರದ ಬಸ್ · ಪ್ರಯಾಣ ಯೋಜನೆ' : recommendation?.live_first_leg || fallbackLiveArrival ? 'NEAREST BUS · JOURNEY PLAN' : 'JOURNEY PLAN'}</strong></div>
            <p>{recommendationMessage}</p>
          </section>
        </aside>
      </div>
    </div>
  )
}

function FleetCard({ item, index, language, tags, note }: { item: FleetItem; index: number; language: Language; tags: Record<'ac' | 'non-ac' | 'diesel' | 'electric', string>; note: string }) {
  const reduceMotion = useReducedMotion()
  const [selectedPhoto, setSelectedPhoto] = useState(0)
  const text = (pair: readonly [string, string]) => pair[language === 'en' ? 0 : 1]
  const photo = item.photos[selectedPhoto]
  const controlsLabel = language === 'en' ? `Choose ${text(item.title)} photo` : `${text(item.title)} ಚಿತ್ರ ಆಯ್ಕೆಮಾಡಿ`
  return <motion.article className="fleet-card" initial={reduceMotion ? false : { opacity: 0, y: 18 }} whileInView={{ opacity: 1, y: 0 }} viewport={{ once: true, amount: 0.15 }} transition={{ duration: reduceMotion ? 0 : 0.42, delay: reduceMotion ? 0 : index * 0.1 }} whileHover={reduceMotion ? undefined : { y: -5 }}>
    <div className="fleet-image">
      <AnimatePresence mode="wait" initial={false}>
        <motion.img key={photo.file} src={`/images/fleet/${photo.file}`} alt={text(photo.alt)} loading={index < 2 ? 'eager' : 'lazy'} initial={reduceMotion ? false : { opacity: 0 }} animate={{ opacity: 1 }} exit={reduceMotion ? undefined : { opacity: 0 }} transition={{ duration: reduceMotion ? 0 : 0.24 }} />
      </AnimatePresence>
    </div>
    <div className="fleet-copy">
      <h3>{text(item.title)}</h3><p className="fleet-description">{text(item.description)}</p>
      <div className="fleet-tags">{item.tags.map((tag) => <span key={tag}>{tags[tag]}</span>)}</div>
      {item.photos.length > 1 && <div className="fleet-photo-switcher" role="group" aria-label={controlsLabel}>
        {item.photos.map((option, optionIndex) => <button type="button" key={option.file} aria-pressed={selectedPhoto === optionIndex} className={selectedPhoto === optionIndex ? 'selected' : ''} onClick={() => setSelectedPhoto(optionIndex)}>{text(option.label)}</button>)}
      </div>}
      <p className="fleet-caveat">{note}</p>
    </div>
  </motion.article>
}

export default App

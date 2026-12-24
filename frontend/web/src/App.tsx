import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { AnimatePresence, motion, useReducedMotion, useScroll, useTransform } from 'framer-motion'
import {
  ArrowDownUp, ArrowRight, BusFront, Clock3,
  LocateFixed, Moon, Navigation, Send, Sparkles, Sun, X,
} from 'lucide-react'
import { ArrivalPanel } from './components/ArrivalPanel'
import { ChatConversation } from './components/ChatConversation'
import { journeyTypeLabel } from './lib/journeyLabels'
import { renderChatContent } from './components/ChatContent'
import { JourneyCard } from './components/JourneyCard'
import { StopAutocomplete } from './components/StopAutocomplete'
import { api, ApiError, jsonPost } from './lib/api'
import type { AgentResponse, AgentStatus, ArrivalResult, ChatMessage, JourneyOption, JourneyResult, LiveArrival, NearbyLiveResult, StopSuggestion } from './lib/types'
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
    dataNote: 'Schedules use the imported Vonter/bmtc-gtfs feed. Live arrivals and nearby GPS positions use Reclaim City’s independent Bengaluru BMTC feed. It is not operated by BMTC, and an empty result does not mean no bus is running.',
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
    dataNote: 'ವೇಳಾಪಟ್ಟಿಗಳು Vonter/bmtc-gtfs ದತ್ತಾಂಶದಿಂದ. ನೇರ ಆಗಮನಗಳು ಮತ್ತು ಹತ್ತಿರದ GPS ಸ್ಥಳಗಳು Reclaim Cityಯ ಸ್ವತಂತ್ರ ಬೆಂಗಳೂರು BMTC ಫೀಡ್‌ನಿಂದ. ಇದನ್ನು BMTC ನಡೆಸುವುದಿಲ್ಲ. ಖಾಲಿ ಫಲಿತಾಂಶ ಎಂದರೆ ಬಸ್ ಓಡುತ್ತಿಲ್ಲ ಎಂದಲ್ಲ.',
    direct: 'ನೇರ', transfer: 'ಬದಲಾವಣೆ', transfers: 'ಬದಲಾವಣೆಗಳು',
    noMatch: 'ಹತ್ತಿರದ ನಿಲ್ದಾಣ ಸಿಗಲಿಲ್ಲ. ಮತ್ತೊಂದು ಕಾಗುಣಿತ ಪ್ರಯತ್ನಿಸಿ.',
    ambiguous: 'ಒಂದಕ್ಕಿಂತ ಹೆಚ್ಚು ನಿಲ್ದಾಣ ಹೊಂದಿಕೆಯಾಗಿವೆ. ಸರಿಯಾದುದನ್ನು ಆರಿಸಿ:',
    routeError: 'ಆಮದು ಮಾಡಿದ ಬಿಎಂಟಿಸಿ ಮಾಹಿತಿಯಲ್ಲಿ ಈ ಪ್ರಯಾಣ ಸಿಗಲಿಲ್ಲ.',
    aiFallback: 'Gemini ಲಭ್ಯವಿಲ್ಲ. ಬಿಎಂಟಿಸಿ ಪ್ರಯಾಣ ಸೇವೆಯಿಂದ ಪರಿಶೀಲಿಸಿದೆ.',
    scheduleFallback: 'ವೇಳಾಪಟ್ಟಿ ಮಾಹಿತಿ ಮಾತ್ರ; ಅದನ್ನು ನೇರ ಆಗಮನವೆಂದು ತೋರಿಸಲಾಗುವುದಿಲ್ಲ.',
    close: 'ಮುಚ್ಚಿ', stop: 'ನಿಲ್ದಾಣ', stops: 'ನಿಲ್ದಾಣಗಳು',
  },
} as const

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

async function fetchArrivalBoard(stopName: string, signal?: AbortSignal): Promise<ArrivalResult> {
  const stop = encodeURIComponent(stopName)
  const [boardResult, nearbyResult] = await Promise.allSettled([
    api<ArrivalResult>(`/live/arrivals?stop=${stop}`, { signal }, 35_000),
    api<NearbyLiveResult>(`/live/near-stop?stop=${stop}&radius_m=600`, { signal }, 20_000),
  ])
  if (boardResult.status === 'rejected' && nearbyResult.status === 'rejected') throw boardResult.reason
  const board = boardResult.status === 'fulfilled' ? boardResult.value : null
  const nearby = nearbyResult.status === 'fulfilled' ? nearbyResult.value : null
  return {
    ...board, stop: board?.stop ?? nearby?.stop ?? { id: stopName, name: stopName },
    status: board?.status ?? 'unavailable', arrivals: board?.arrivals ?? [],
    upcoming_scheduled_departures: board?.upcoming_scheduled_departures ?? [],
    nearby_vehicles: nearby?.buses ?? [], nearby_status: nearby?.status ?? 'unavailable',
    nearby_error: nearby?.error ?? nearby?.empty_message,
    nearby_retrieved_at: nearby?.retrieved_at, nearby_radius_m: nearby?.search_radius_m,
    nearby_radius_widened: nearby?.radius_widened,
  }
}

async function fetchArrivalBoardForDestination(stop: string, destination: string, maxWalk: number, signal?: AbortSignal): Promise<ArrivalResult> {
  if (!destination) return fetchArrivalBoard(stop, signal)
  const journey = await api<JourneyResult>('/journeys', {
    ...jsonPost({ origin: stop, destination, max_walk_m: maxWalk }), signal,
  }, 20_000)
  return journey.live_stop_board ?? {
    status: 'unavailable', stop: { id: stop, name: stop }, arrivals: [],
    nearby_vehicles: [], nearby_status: 'unavailable', nearby_error: 'No live stop board was returned.',
  }
}

function SkeletonList() {
  return <div className="skeleton-stack" aria-label="Loading journey results"><div className="skeleton-card" /><div className="skeleton-card" /></div>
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
  const [arrivalDestination, setArrivalDestination] = useState('')
  const [arrival, setArrival] = useState<ArrivalResult | null>(null)
  const hasArrival=Boolean(arrival)
  const [arrivalLoading, setArrivalLoading] = useState(false)
  const [arrivalError, setArrivalError] = useState('')
  const [arrivalRefreshing,setArrivalRefreshing]=useState(false)
  const [arrivalRefreshFailed,setArrivalRefreshFailed]=useState(false)
  const arrivalController=useRef<AbortController|null>(null)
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
  const heroRef = useRef<HTMLElement>(null)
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

  const { scrollYProgress } = useScroll({ target: heroRef, offset: ['start start', 'end start'] })
  const heroY = useTransform(scrollYProgress, [0, 1], [0, reduceMotion ? 0 : 64])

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
    setArrivalRefreshFailed(false)
    setArrival(null)
    if (!arrivalStop.trim()) { setArrivalError('Enter a BMTC stop name first.'); return }
    arrivalController.current?.abort()
    arrivalController.current=null
    setArrivalRefreshing(false)
    setArrivalLoading(true)
    try {
      setArrival(await fetchArrivalBoardForDestination(arrivalStop.trim(), arrivalDestination.trim(), maxWalkM))
    } catch (error) {
      setArrivalError(friendlyError(error,language))
    } finally { setArrivalLoading(false) }
  }

  const refreshArrivals=useCallback(async()=>{
    if(!arrivalStop.trim() || arrivalController.current)return
    const controller=new AbortController()
    arrivalController.current=controller
    setArrivalRefreshing(true)
    try {
      const board=await fetchArrivalBoardForDestination(arrivalStop.trim(),arrivalDestination.trim(),maxWalkM,controller.signal)
      if(!controller.signal.aborted) {
        setArrival(board)
        setArrivalError('')
        setArrivalRefreshFailed(board.status==='unavailable' && board.nearby_status==='unavailable')
      }
    } catch {
      if(!controller.signal.aborted)setArrivalRefreshFailed(true)
    } finally {
      if(arrivalController.current===controller) {
        arrivalController.current=null
        setArrivalRefreshing(false)
      }
    }
  },[arrivalStop,arrivalDestination,maxWalkM])

  const hasArrivalSearch=hasArrival || Boolean(arrivalError && arrivalStop.trim())
  useEffect(() => {
    if (tab !== 'arrivals' || !hasArrivalSearch || !arrivalStop.trim()) return
    const refresh=()=>{if(document.visibilityState==='visible')void refreshArrivals()}
    const timer=window.setInterval(refresh,20_000)
    document.addEventListener('visibilitychange',refresh)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange',refresh)
      arrivalController.current?.abort()
      arrivalController.current=null
      setArrivalRefreshing(false)
    }
  },[tab,hasArrivalSearch,arrivalStop,refreshArrivals])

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
    <>
    <nav className="planner-tabs" role="tablist" aria-label={language === 'kn' ? 'ಪ್ರಯಾಣ ಸಾಧನಗಳು' : 'Journey tools'}>
      <button id="tab-arrivals" type="button" role="tab" aria-selected={tab === 'arrivals'} aria-controls="panel-arrivals" className={tab === 'arrivals' ? 'active' : ''} onClick={() => setTab('arrivals')}>{language === 'kn' ? 'ನೇರ ಬಸ್‌ಗಳು' : 'Live buses'}</button>
      <button id="tab-plan" type="button" role="tab" aria-selected={tab === 'plan'} aria-controls="panel-plan" className={tab === 'plan' ? 'active' : ''} onClick={() => setTab('plan')}>{language === 'kn' ? 'ಪ್ರಯಾಣ ಯೋಜನೆ' : 'Journey Planner'}</button>
      <button id="tab-ask" type="button" role="tab" aria-selected={tab === 'ask'} aria-controls="panel-ask" className={tab === 'ask' ? 'active' : ''} onClick={() => setTab('ask')}>{language === 'kn' ? 'ಬಿಎಂಟಿಸಿ AI ಕೇಳಿ' : 'Ask BMTC AI'}</button>
    </nav>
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
            <StopAutocomplete label={t.destination} value={arrivalDestination} placeholder={language === 'kn' ? 'ಎಲ್ಲಿ ಹೋಗಬೇಕು?' : 'Where are you going?'} onChange={setArrivalDestination} language={language} leading={<Navigation size={17} />} />
            <button className="primary-button arrivals-submit" type="submit" disabled={arrivalLoading}>{arrivalLoading ? <span className="mini-spinner spinner-white" /> : <Clock3 size={17} />}{arrivalLoading ? t.loading : t.checkArrivals}<ArrowRight size={17} /></button>
          </form>
          {(arrivalLoading || arrival || arrivalError) && <LiveUpdateNotice language={language}
            checking={arrivalLoading || arrivalRefreshing}
            unavailable={arrivalRefreshFailed || Boolean(arrivalError) || arrival?.status === 'unavailable' || arrival?.status === 'stale' ||
              Boolean(arrival && !arrival.arrivals?.length && !arrival.nearby_vehicles?.length)}
            onRefresh={()=>void refreshArrivals()} />}
          <ResultArea error={arrivalError} loading={arrivalLoading} empty={!arrival} emptyText={language === 'kn' ? 'ಆಗಮನ ನೋಡಲು ನಿಲ್ದಾಣವನ್ನು ಆಯ್ಕೆಮಾಡಿ.' : 'Choose a stop to see arrival information.'}>
            {arrival && <ArrivalPanel result={arrival} language={language} journeyMode={Boolean(arrivalDestination.trim())} />}
          </ResultArea>
        </motion.div>
      )}
      {tab === 'ask' && (
        <motion.div key="ask" className="tab-panel chat-panel" role="tabpanel" id="panel-ask" aria-labelledby="tab-ask" initial={reduceMotion ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -5 }} transition={{ duration: 0.18 }}>
          <ChatConversation messages={chatMessages} busy={chatBusy} text={chatText} error={chatError}
            available={Boolean(agent?.available)} suggestions={t.suggestions} placeholder={t.askPlaceholder}
            sendLabel={t.send} noMessages={t.noMessages} readyText={t.aiReady} offText={t.aiOff}
            onTextChange={setChatText} onSend={(message) => { void sendChat(message) }} />
          {chatJourneys.length > 0 && <div className="chat-structured-results"><JourneyResults result={chatJourneyResult || { options: chatJourneys }} language={language} /></div>}
          {chatArrivals && <ArrivalPanel result={chatArrivals} language={language} />}
        </motion.div>
      )}
    </AnimatePresence>
    </>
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

function LiveUpdateNotice({ language, checking, unavailable, onRefresh }: {
  language: Language; checking: boolean; unavailable: boolean; onRefresh: () => void
}) {
  const isKn = language === 'kn'
  return <div className="live-update-notice">
    <span role="status">{checking
      ? (isKn ? 'ಲೈವ್ ಮಾಹಿತಿ ಪರಿಶೀಲಿಸಲಾಗುತ್ತಿದೆ. ದಯವಿಟ್ಟು ಕಾಯಿರಿ.' : 'Checking live updates. Please wait.')
      : unavailable
        ? (isKn ? 'ಲೈವ್ ಮಾಹಿತಿ ಸದ್ಯ ಲಭ್ಯವಿಲ್ಲ. ಮುಂದಿನ ನವೀಕರಣಕ್ಕಾಗಿ ಕಾಯಿರಿ ಅಥವಾ ಮತ್ತೆ ಪರಿಶೀಲಿಸಿ.' : 'No live updates to show right now. Wait for the next check or refresh.')
        : (isKn ? 'ಲೈವ್ ಮಾಹಿತಿ ಪ್ರತಿ 20 ಸೆಕೆಂಡಿಗೆ ನವೀಕರಿಸುತ್ತದೆ.' : 'Live updates refresh every 20 seconds.')}</span>
    <button type="button" className="live-refresh-button" disabled={checking} onClick={onRefresh}>
      {checking ? (isKn ? 'ಪರಿಶೀಲಿಸಲಾಗುತ್ತಿದೆ…' : 'Checking…') : (isKn ? 'ಲೈವ್ ನವೀಕರಿಸಿ' : 'Refresh live')}
    </button>
  </div>
}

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
  const refreshController=useRef<AbortController|null>(null)
  const latestResult=useRef(result)
  useEffect(()=>{latestResult.current=result},[result])
  const refreshFallbackBoard=useCallback(async(signal?:AbortSignal)=>{
    if(!result.origin)return false
    try {
      const board=await api<ArrivalResult>(`/live/arrivals?stop=${encodeURIComponent(result.origin)}`,{signal},35_000)
      setFallbackStopBoard(withFallbackJourneyChecks(board,latestResult.current))
      return true
    } catch {
      if(!signal?.aborted)setFallbackStopBoard(previous=>({...previous,stop:previous?.stop??latestResult.current.options?.[0]?.origin,
        status:'unavailable',error:'Live stop board could not be refreshed.'}))
      return false
    }
  },[result.origin])
  const refreshLiveJourney=useCallback(async()=>{
    if(!onRefreshJourney || refreshController.current || latestResult.current.client_fallback==='checking_live')return
    const controller=new AbortController()
    refreshController.current=controller
    setJourneyRefreshing(true)
    try {
      const isFallback=latestResult.current.client_fallback==='scheduled_after_live_timeout'
      const updated=isFallback
        ? (await Promise.all([onRefreshJourney(controller.signal),refreshFallbackBoard(controller.signal)]))[0]
        : await onRefreshJourney(controller.signal)
      if(!controller.signal.aborted)setJourneyRefreshFailed(!updated)
    } catch {
      if(!controller.signal.aborted)setJourneyRefreshFailed(true)
    } finally {
      if(refreshController.current===controller) {
        refreshController.current=null
        setJourneyRefreshing(false)
      }
    }
  },[onRefreshJourney,refreshFallbackBoard])
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000)
    return () => window.clearInterval(timer)
  }, [])
  useEffect(() => {
    if (!result.origin || !onRefreshJourney) return
    const scheduleTimer=window.setInterval(()=>{if(document.visibilityState==='visible')void refreshLiveJourney()},20_000)
    const onVisibility=()=>{
      if(document.visibilityState==='hidden') {
        refreshController.current?.abort()
        refreshController.current=null
        setJourneyRefreshing(false)
      } else void refreshLiveJourney()
    }
    document.addEventListener('visibilitychange',onVisibility)
    return()=>{refreshController.current?.abort();refreshController.current=null;window.clearInterval(scheduleTimer);document.removeEventListener('visibilitychange',onVisibility)}
  },[result.origin,journeySearchKey,onRefreshJourney,refreshLiveJourney])
  const searchStoppedForTime = result.candidate_limits?.time_budget_exceeded === true
  const showPartialLiveFirst = result.client_fallback === 'scheduled_after_live_timeout' || searchStoppedForTime
  const fallbackLiveArrival = (stopBoard?.arrivals ?? [])
    .filter(item => item.journey_check?.status === 'journey_found' && item.eta_unit === 'minutes' && item.eta_value != null)
    .sort((a, b) => (a.eta_value ?? Number.MAX_SAFE_INTEGER) - (b.eta_value ?? Number.MAX_SAFE_INTEGER))[0]
  const fallbackPath = fallbackLiveArrival?.journey_check?.options?.[0]
  const fallbackAlreadyShown = fallbackLiveArrival && result.options?.some(option =>
    option.live_first_leg &&
    ((fallbackLiveArrival.route_name && option.live_first_leg.route_name === fallbackLiveArrival.route_name) ||
      (fallbackLiveArrival.route_id && option.live_first_leg.route_id === fallbackLiveArrival.route_id)) &&
    option.journey_type === fallbackPath?.journey_type)
  const fallbackLiveCard = showPartialLiveFirst && fallbackLiveArrival && !fallbackAlreadyShown ? <article className="journey-card">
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
    <LiveUpdateNotice language={language} checking={journeyRefreshing || result.client_fallback === 'checking_live'}
      unavailable={!stopBoard?.arrivals?.length} onRefresh={()=>void refreshLiveJourney()} />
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
  return (
    <div className="journey-results">
      <div className="results-heading">
        <div>
          <span className="eyebrow">{result.options.length} {language === 'kn' ? 'ಪ್ರಯಾಣ ಆಯ್ಕೆಗಳು' : 'JOURNEY OPTIONS'}</span>
          <h3>{result.origin || result.options[0]?.origin?.name} <ArrowRight size={16} /> {result.destination || result.options[0]?.destination?.name}</h3>
        </div>
        <div className="results-heading-meta">
          {result.retrieved_at && <span className="data-stamp">Updated {formatClockSeconds(result.retrieved_at)}</span>}
          <div className={`result-classification ${(['live','route_level_live','nearby_live'].includes(result.classification || '') || hasLiveStopData) ? 'classification-live' : ''}`}>
            {result.classification === 'nearby_live' ? <><span className="status-dot" />LIVE BUSES · TIMETABLE OPTIONS</> : ['live','route_level_live'].includes(result.classification || '') ? <><span className="status-dot" />LIVE DATA</> : hasLiveStopData ? <><span className="status-dot" />LIVE AT STOP · SCHEDULED JOURNEYS</> : 'SCHEDULED OPTIONS'}
          </div>
        </div>
      </div>
      <LiveUpdateNotice language={language} checking={journeyRefreshing || result.client_fallback === 'checking_live'}
        unavailable={journeyRefreshFailed || result.client_fallback === 'scheduled_after_live_timeout' || !hasLiveStopData}
        onRefresh={()=>void refreshLiveJourney()} />
      {journeyRefreshFailed && <p className="result-caveat" role="status">{language === 'kn'
        ? 'ಹಿಂದಿನ ಪ್ರಯಾಣ ಆಯ್ಕೆಗಳು ಇನ್ನೂ ಲಭ್ಯವಿವೆ.'
        : 'Previous journey options remain visible.'}</p>}
      <div className="journey-results-layout">
        <div className="journey-results-main">
          <section className="journey-options-section" aria-labelledby="journey-options-title">
          <div className="journey-section-heading"><h2 id="journey-options-title">{language === 'kn' ? 'ನಿಮ್ಮ ಪ್ರಯಾಣದ ಆಯ್ಕೆಗಳು' : 'Your journey options'}</h2><p>{language === 'kn' ? 'ನಿಮ್ಮ ಆರಂಭದಿಂದ ಗಮ್ಯಸ್ಥಾನದವರೆಗೆ ನೇರ ಬಸ್‌ಗಳು ಮತ್ತು ಮಧ್ಯದ ನಿಲ್ದಾಣಗಳೊಂದಿಗೆ ಬಸ್ ಬದಲಾವಣೆಗಳು.' : 'Direct buses and transfers from your start to your destination, with the stops along the way.'}</p></div>
          {searchStoppedForTime && <p className="result-caveat" role="status">{timeLimitMessage}</p>}
          {hasPassed && <p className="result-stale-hint">Some listed departures have now passed in Bengaluru time. Search again for updated upcoming services.</p>}
          {fallbackLiveCard}
          {displayed.map((option, index) => <div key={`${option.route_id}-${index}`}>
            <JourneyCard option={option} index={index} nowMs={now} />
            {(option.legs?.length ?? 0)>1 && !option.live_first_leg && option.legs?.[0]?.destination?.name && <button className="location-button continue-from-stop" type="button" onClick={()=>void onContinueFromStop?.(option.legs![0].destination.name)}>
              <Navigation size={15} /> At {option.legs[0].destination.name}? Continue from this stop
            </button>}
          </div>)}
          </section>
        </div>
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

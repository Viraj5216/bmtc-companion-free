import { useEffect, useId, useRef, useState } from 'react'
import { ChevronRight } from 'lucide-react'
import { api } from '../lib/api'
import type { StopSuggestion } from '../lib/types'

type Props = {
  label: string
  value: string
  placeholder: string
  onChange: (value: string) => void
  onSelect?: (stop: StopSuggestion) => void
  leading?: React.ReactNode
  compact?: boolean
  language?: 'en' | 'kn'
}

export function StopAutocomplete({ label, value, placeholder, onChange, onSelect, leading, compact, language = 'en' }: Props) {
  const id = useId()
  const selectedValue = useRef<string | null>(null)
  const [suggestions, setSuggestions] = useState<StopSuggestion[]>([])
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(0)
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    const query = value.trim()
    if (query.length < 2) return
    if (selectedValue.current === query) {
      selectedValue.current = null
      return
    }
    let current = true
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      setLoading(true)
      api<{ suggestions: StopSuggestion[] }>(`/stops/suggest?q=${encodeURIComponent(query)}&limit=7`, { signal: controller.signal }, 4_000)
        .then((body) => { if (current) { setSuggestions(body.suggestions ?? []); setActive(0); setOpen(true) } })
        .catch(() => { if (current && !controller.signal.aborted) setSuggestions([]) })
        .finally(() => { if (current) setLoading(false) })
    }, 140)
    return () => { current = false; window.clearTimeout(timer); controller.abort() }
  }, [value])

  const choose = (stop: StopSuggestion) => {
    selectedValue.current = stop.name
    setSuggestions([])
    setOpen(false)
    setActive(0)
    setLoading(false)
    onChange(stop.name)
    onSelect?.(stop)
    setOpen(false)
  }

  return (
    <div className={`field-wrap autocomplete ${compact ? 'field-wrap-compact' : ''}`}>
      <label className="field-label" htmlFor={id}>{label}</label>
      <div className="input-shell">
        {leading && <span className="input-leading" aria-hidden="true">{leading}</span>}
        <input
          id={id}
          role="combobox"
          aria-autocomplete="list"
          aria-expanded={open}
          aria-controls={`${id}-list`}
          aria-activedescendant={open && suggestions[active] ? `${id}-option-${active}` : undefined}
          autoComplete="off"
          value={value}
          placeholder={placeholder}
          onChange={(event) => {
            // Hide the previous query's choices immediately. Otherwise a fast
            // selection during the debounce window can commit a stale stop.
            setOpen(false)
            setSuggestions([])
            setActive(0)
            setLoading(false)
            selectedValue.current = null
            onChange(event.target.value)
          }}
          onFocus={() => suggestions.length > 0 && setOpen(true)}
          onKeyDown={(event) => {
            if (!open || suggestions.length === 0) return
            if (event.key === 'ArrowDown') { event.preventDefault(); setActive((index) => (index + 1) % suggestions.length) }
            if (event.key === 'ArrowUp') { event.preventDefault(); setActive((index) => (index - 1 + suggestions.length) % suggestions.length) }
            if (event.key === 'Escape') setOpen(false)
            if (event.key === 'Enter') { event.preventDefault(); choose(suggestions[active]) }
          }}
        />
        {loading && <span className="input-loading" aria-label={language === 'kn' ? 'ಹುಡುಕುತ್ತಿದೆ' : 'Searching'} />}
      </div>
      {open && value.trim().length >= 2 && (
        <div className="suggestion-popover" role="listbox" id={`${id}-list`} aria-label={language === 'kn' ? 'ನಿಲ್ದಾಣ ಸಲಹೆಗಳು' : 'Stop suggestions'}>
          {suggestions.length > 0 ? suggestions.map((stop, index) => (
            <button
              type="button" role="option" aria-selected={index === active}
              id={`${id}-option-${index}`} key={stop.id}
              className={`suggestion-item ${index === active ? 'suggestion-active' : ''}`}
              onMouseEnter={() => setActive(index)}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => choose(stop)}
            >
              <span className="suggestion-name">{stop.name}</span>
              <ChevronRight size={15} aria-hidden="true" />
            </button>
          )) : (
            <div className="suggestion-empty">
              {language === 'kn' ? 'ಹತ್ತಿರದ ನಿಲ್ದಾಣ ಸಿಗಲಿಲ್ಲ. ಮತ್ತೊಂದು ಕಾಗುಣಿತ ಪ್ರಯತ್ನಿಸಿ.' : 'No close stop match yet. Try another spelling or nearby stop name.'}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

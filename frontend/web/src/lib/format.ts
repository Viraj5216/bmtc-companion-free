export const formatClock = (value?: string | null) => {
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


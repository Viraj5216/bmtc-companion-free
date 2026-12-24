import type { ReactNode } from 'react'

export function renderChatContent(content: string): ReactNode {
  const text = content.replace(/\\([*_[\]`])/g, '$1').replace(/^\s*[*-]\s+/gm, '• ')
  const parts: ReactNode[] = []
  const links = /\*\*([^*\n]+)\*\*|\[([^\]\n]+)\]\((https:\/\/[^\s)]+)\)|(https:\/\/[^\s<>]+)/g
  let end = 0
  for (const match of text.matchAll(links)) {
    const index = match.index
    parts.push(text.slice(end, index))
    if (match[1]) parts.push(<strong key={index}>{match[1]}</strong>)
    else {
      const url = (match[3] || match[4]).replace(/[.,;!?]+$/, '')
      const suffix = match[4] ? match[4].slice(url.length) : ''
      parts.push(<a key={index} href={url} target="_blank" rel="noopener noreferrer">{match[2] || url}</a>, suffix)
    }
    end = index + match[0].length
  }
  parts.push(text.slice(end))
  return parts
}


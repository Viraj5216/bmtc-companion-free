import { useEffect, useRef, useState } from 'react'
import { useReducedMotion } from 'framer-motion'
import { ArrowRight, BusFront, Send, Sparkles } from 'lucide-react'
import type { ChatMessage } from '../lib/types'
import { renderChatContent } from './ChatContent'

type Props = {
  messages: ChatMessage[]
  busy: boolean
  text: string
  error: string
  available: boolean
  suggestions: readonly string[]
  placeholder: string
  sendLabel: string
  noMessages: string
  readyText: string
  offText: string
  onTextChange: (value: string) => void
  onSend: (message?: string) => void
}

export function ChatConversation({ messages, busy, text, error, available, suggestions,
  placeholder, sendLabel, noMessages, readyText, offText, onTextChange, onSend }: Props) {
  const [scrollActive, setScrollActive] = useState(false)
  const endRef = useRef<HTMLDivElement>(null)
  const reducedMotion = useReducedMotion()

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: reducedMotion ? 'auto' : 'smooth', block: 'nearest' })
  }, [messages, busy, reducedMotion])

  return <>
    <div className="chat-header"><div><span className="ai-icon"><Sparkles size={16} /></span><div><strong>BMTC travel assistant</strong><small>Answers grounded in BMTC journey tools</small></div></div><span className={`ai-status ${available ? 'ai-status-ready' : ''}`}><i />{available ? readyText : offText}</span></div>
    <div className={`chat-history ${scrollActive ? 'chat-history-active' : ''}`} onScroll={(event) => setScrollActive(event.currentTarget.scrollTop > 4)} aria-live="polite">
      {messages.length === 0 ? <div className="chat-empty"><div className="chat-empty-icon"><Sparkles size={18} /></div><p>{noMessages}</p></div> : messages.map((message, index) => <div className={`chat-message message-${message.role}`} key={`${index}-${message.role}`}><span className="message-avatar">{message.role === 'user' ? 'Y' : <BusFront size={14} />}</span><p>{message.role === 'assistant' ? renderChatContent(message.content) : message.content}</p></div>)}
      {busy && <div className="chat-message message-assistant"><span className="message-avatar"><BusFront size={14} /></span><p className="typing-indicator"><i /><i /><i /></p></div>}
      <div ref={endRef} />
    </div>
    {messages.length === 0 && <div className="suggestion-chips">{suggestions.map((suggestion) => <button type="button" key={suggestion} onClick={() => onSend(suggestion)} disabled={busy}>{suggestion}<ArrowRight size={13} /></button>)}</div>}
    <form className="chat-input-row" onSubmit={(event) => { event.preventDefault(); onSend() }}>
      <input value={text} onChange={(event) => onTextChange(event.target.value)} placeholder={placeholder} aria-label={placeholder} maxLength={1800} disabled={busy} />
      <button className="send-button" type="submit" disabled={!text.trim() || busy} aria-label={sendLabel}>{busy ? <span className="mini-spinner" /> : <Send size={17} />}</button>
    </form>
    {error && <div className="notice notice-error" role="alert">{error}</div>}
  </>
}

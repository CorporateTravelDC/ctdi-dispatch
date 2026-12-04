import { useState, useRef, useEffect, useCallback } from 'react'

// useAsk -- the Ask bar's request and stream logic (Ask P3, 2026-12-03), moved out of DispatchDrawer so
// the drawer only renders. One POST /api/ask per question; the answer arrives as server-sent events:
//   meta / model_info  the model actually used
//   card               an answer card (kind "flight": labelled rows, each with its source and status);
//                      it carries the same data as the "flight" fact lines, which the drawer then hides
//   fact               a plain-data line, straight from the data, before the model text
//   text               the model's phrasing, streamed
//   fallback           the model was busy: the facts stand as the answer
//   notice / proposal  a note, or a watch add for the operator to confirm (P4)
//   done / error
// History is per drawer session (P1): the id is this browser's, sent only to this runner.

export const DEFAULT_MODEL = 'corporatetraveldc-pi5-chat'
export const FALLBACK_MODELS = ['corporatetraveldc-pi5-chat', 'corporatetraveldc-pi5-route-impact']
const SESSION_KEY = 'ctdc_ask_session'

function askSession() {
  try {
    let v = localStorage.getItem(SESSION_KEY)
    if (!v && window.crypto?.randomUUID) {
      v = window.crypto.randomUUID()
      localStorage.setItem(SESSION_KEY, v)
    }
    return v || ''
  } catch (_) {
    return ''
  }
}

function emptyAnswer() {
  return { role: 'assistant', content: '', facts: [], cards: [], notices: [], proposal: null,
           fallback: false, modelUsed: null }
}

// One event into the answer being built. Exported for the drawer's tests and for reuse.
export function applyEvent(ans, ev) {
  switch (ev.type) {
    case 'meta':       if (ev.model) ans.modelUsed = ev.model; break
    case 'model_info': ans.modelUsed = ev.model; break
    case 'card':       ans.cards.push(ev); break
    case 'fact':       ans.facts.push({ text: ev.text, group: ev.group || '' }); break
    case 'notice':     ans.notices.push(ev.text); break
    case 'text':       ans.content += ev.text; break
    case 'fallback':
      ans.fallback = ans.facts.length > 0 && !ans.content
      if (ev.text && !ans.content) ans.content = ev.text
      break
    case 'proposal':   ans.proposal = ev; break
    default: break
  }
  return ans
}

export default function useAsk() {
  const [history, setHistory]         = useState([])
  const [live, setLive]               = useState(null)   // the answer being received
  const [streaming, setStreaming]     = useState(false)
  const [error, setError]             = useState(null)
  const [models, setModels]           = useState(FALLBACK_MODELS)
  const [serverModel, setServerModel] = useState(DEFAULT_MODEL)
  const [capabilities, setCapabilities] = useState(null)
  const session = useRef(askSession())

  // This session's history and what Ask can do, once
  useEffect(() => {
    const q = session.current ? `?session=${encodeURIComponent(session.current)}` : ''
    fetch(`/api/chat/history${q}`)
      .then(r => r.ok ? r.json() : { messages: [] })
      .then(data => {
        if (Array.isArray(data.messages) && data.messages.length > 0) setHistory(data.messages)
      })
      .catch(() => {/* history unavailable: start fresh */})
    fetch('/api/ask/capabilities')
      .then(r => r.ok ? r.json() : null)
      .then(cap => {
        if (!cap) return
        setCapabilities(cap)
        if (Array.isArray(cap.models) && cap.models.length) setModels(cap.models)
        if (cap.default_model) setServerModel(cap.default_model)
      })
      .catch(() => {})
  }, [])

  // ask(question, model): model null = the server default
  const ask = useCallback(async (msg, model) => {
    if (!msg || streaming) return
    setError(null)
    setHistory(prev => [...prev, { role: 'user', content: msg }])
    setStreaming(true)

    const body = { message: msg }
    if (model) body.model = model
    if (session.current) body.session = session.current

    const ans = emptyAnswer()
    const show = () => setLive({ ...ans, facts: [...ans.facts], cards: [...ans.cards], notices: [...ans.notices] })
    let finished = false
    const finish = () => {
      if (finished) return
      finished = true
      if (ans.content || ans.facts.length || ans.cards.length || ans.notices.length || ans.proposal) {
        setHistory(prev => [...prev, { ...ans }])
      }
      setLive(null)
      setStreaming(false)
    }
    show()

    try {
      const res = await fetch('/api/ask', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }))
        throw new Error(err.detail || res.statusText)
      }
      // The header names the model the server actually uses (an unknown name falls back)
      ans.modelUsed = res.headers.get('X-Dispatch-Model') || model || serverModel

      const reader  = res.body.getReader()
      const decoder = new TextDecoder()
      let buf = ''
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buf += decoder.decode(value, { stream: true })
        const lines = buf.split('\n')
        buf = lines.pop()
        for (const line of lines) {
          if (!line.startsWith('data: ')) continue
          let ev
          try { ev = JSON.parse(line.slice(6)) } catch (_) { continue }
          if (ev.type === 'error') throw new Error(ev.detail || 'stream error')
          if (ev.type === 'done') { finish(); continue }
          applyEvent(ans, ev)
          if (!finished) show()
        }
      }
      finish()
    } catch (e) {
      finished = true
      setError(e.message)
      setLive(null)
      setStreaming(false)
    }
  }, [streaming, serverModel])

  const clear = useCallback(() => {
    setHistory([])
    setError(null)
    setLive(null)
    const q = session.current ? `?session=${encodeURIComponent(session.current)}` : ''
    fetch(`/api/chat/history${q}`, { method: 'DELETE' }).catch(() => {})
  }, [])

  return { history, live, streaming, error, models, serverModel, capabilities, ask, clear }
}

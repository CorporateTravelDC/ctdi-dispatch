import { useState, useRef, useEffect, useCallback } from 'react'

// Default persona model — matches OLLAMA_CHAT_MODEL's default in runner/main.py; it resolves to the
// signed "chat" persona on the one llama.cpp service (2026-11-03: the Ollama-era names are retired)
const DEFAULT_MODEL = 'corporatetraveldc-pi5-chat'

// Quick-select menu until /api/ask/capabilities answers (2026-11-29, Ask P1): Ask takes the chat
// persona or the short hot persona only. Report personas (ops-brief and the other long-lane ones)
// are refused server-side, so they are not offered here.
const FALLBACK_MODELS = ['corporatetraveldc-pi5-chat', 'corporatetraveldc-pi5-route-impact']

// 2026-11-29 (Ask P1): each drawer keeps its own history. The id is this browser's, never sent
// anywhere but /api/ask and /api/chat/history on this runner.
const SESSION_KEY = 'ctdc_ask_session'
const HEIGHT_KEY = 'ctdc_ask_height'
const TOKEN_KEY = 'ctdc_admin_token'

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

function storedHeight() {
  try {
    const v = parseInt(localStorage.getItem(HEIGHT_KEY) || '', 10)
    return Number.isFinite(v) && v >= 30 && v <= 92 ? v : null
  } catch (_) {
    return null
  }
}

// P4: a watch add the server proposed. Confirming sends it with the operator's own admin token
// (Settings); dispatch-web checks that token for watchlist.flight.add. The runner never holds one.
function ProposalConfirm({ proposal }) {
  const [state, setState] = useState('ask')   // ask | sending | added | refused | error | dismissed
  const [detail, setDetail] = useState('')
  let token = ''
  try { token = localStorage.getItem(TOKEN_KEY) || '' } catch (_) { token = '' }

  const confirm = async () => {
    setState('sending')
    const body = {
      identifier: proposal.identifier,
      origin: proposal.origin,
      destination: proposal.destination,
      added_by: 'runner-ask',
    }
    if (proposal.scheduled_departure) body.scheduled_departure = proposal.scheduled_departure
    try {
      const res = await fetch('/api/dispatch/api/v1/watchlist/flights', {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      if (res.status === 201) { setState('added'); return }
      if (res.status === 401 || res.status === 403) {
        setState('refused')
        setDetail('Dispatch refused it: the saved token cannot add watches.')
        return
      }
      setState('error')
      setDetail(`Not added (HTTP ${res.status}).`)
    } catch (e) {
      setState('error')
      setDetail('Not added: dispatch did not answer.')
    }
  }

  if (state === 'dismissed') return null
  const route = `${proposal.origin} → ${proposal.destination}`
  return (
    <div className="dd-proposal" role="group" aria-label="Proposed watch">
      <div className="dd-proposal-title">Add {proposal.identifier} ({route}) to the watchlist?</div>
      {state === 'ask' && !token && (
        <div className="dd-proposal-note">
          Adding a watch needs your admin token. Save it in Settings, then ask again.
        </div>
      )}
      {state === 'ask' && token && (
        <div className="dd-proposal-actions">
          <button className="dd-proposal-yes" onClick={confirm}>Add watch</button>
          <button className="dd-proposal-no" onClick={() => setState('dismissed')}>Not now</button>
        </div>
      )}
      {state === 'sending' && <div className="dd-proposal-note">Adding…</div>}
      {state === 'added' && <div className="dd-proposal-ok">Added. Milestones come through the usual pushes.</div>}
      {(state === 'refused' || state === 'error') && <div className="dd-proposal-bad">{detail}</div>}
    </div>
  )
}

function Message({ msg }) {
  return (
    <div className={`dd-msg dd-msg-${msg.role}`}>
      <span className="dd-msg-role">{msg.role === 'user' ? 'OPS' : 'DISP'}</span>
      <div className="dd-msg-main">
        {msg.modelUsed && (
          <span className="dd-msg-model" title={`Serviced by ${msg.modelUsed}`}>
            [{msg.modelUsed}]
          </span>
        )}
        {msg.facts?.length > 0 && (
          <div className="dd-facts" aria-label="From the data">
            {msg.facts.map((f, i) => <div key={i} className="dd-fact">{f}</div>)}
          </div>
        )}
        {msg.content && <span className="dd-msg-text">{msg.content}</span>}
        {msg.fallback && <div className="dd-fallback">Model busy: the answer above is straight from the data.</div>}
        {msg.notices?.map((n, i) => <div key={i} className="dd-notice">{n}</div>)}
        {msg.proposal && <ProposalConfirm proposal={msg.proposal} />}
      </div>
    </div>
  )
}

// open / setOpen are lifted to App so the topbar DISP button can control the drawer
export default function DispatchDrawer({ liveState, open, setOpen }) {
  const [history, setHistory]           = useState([])
  const [input, setInput]               = useState('')
  const [streaming, setStreaming]       = useState(false)
  const [live, setLive]                 = useState(null)   // the answer being received
  const [error, setError]               = useState(null)
  // modelOverride: null = use server default (OLLAMA_CHAT_MODEL)
  // string = send this model for every request until cleared
  const [modelOverride, setModelOverride] = useState(null)
  const [showModelMenu, setShowModelMenu] = useState(false)
  const [models, setModels]             = useState(FALLBACK_MODELS)
  const [serverModel, setServerModel]   = useState(DEFAULT_MODEL)
  const [height, setHeight]             = useState(storedHeight)

  const bottomRef  = useRef(null)
  const inputRef   = useRef(null)
  const menuRef    = useRef(null)
  const session    = useRef(askSession())

  const cps = liveState?.cps
  const activeModel = modelOverride || serverModel

  // Load this session's history and what Ask can do, once
  useEffect(() => {
    const q = session.current ? `?session=${encodeURIComponent(session.current)}` : ''
    fetch(`/api/chat/history${q}`)
      .then(r => r.ok ? r.json() : { messages: [] })
      .then(data => {
        if (Array.isArray(data.messages) && data.messages.length > 0) {
          setHistory(data.messages)
        }
      })
      .catch(() => {/* DB unavailable — start fresh */})
    fetch('/api/ask/capabilities')
      .then(r => r.ok ? r.json() : null)
      .then(cap => {
        if (!cap) return
        if (Array.isArray(cap.models) && cap.models.length) setModels(cap.models)
        if (cap.default_model) setServerModel(cap.default_model)
      })
      .catch(() => {})
  }, [])

  // Auto-scroll on new content
  useEffect(() => {
    if (open) bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [history, live, open])

  // Focus textarea when drawer opens
  useEffect(() => {
    if (open) setTimeout(() => inputRef.current?.focus(), 120)
  }, [open])

  // The input grows with its text, up to about six lines
  useEffect(() => {
    const el = inputRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`
  }, [input, open])

  // Close model menu on outside click
  useEffect(() => {
    if (!showModelMenu) return
    const handler = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) {
        setShowModelMenu(false)
      }
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [showModelMenu])

  // Drag the top edge to resize; the height is kept for this browser
  const startResize = useCallback((e) => {
    e.preventDefault()
    const move = (ev) => {
      const y = ev.touches ? ev.touches[0].clientY : ev.clientY
      const pct = Math.round(((window.innerHeight - y) / window.innerHeight) * 100)
      setHeight(Math.max(30, Math.min(92, pct)))
    }
    const stop = () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', stop)
      setHeight(h => { try { if (h) localStorage.setItem(HEIGHT_KEY, String(h)) } catch (_) {} return h })
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', stop)
  }, [])

  const send = useCallback(async () => {
    let msg = input.trim()
    if (!msg || streaming) return

    // Parse inline /model directive: "/model <name> <rest>"
    // This lets the operator override for a single message without locking the session.
    let inlineModel = null
    const mxInline = /^\/model\s+(\S+)\s*([\s\S]*)/.exec(msg)
    if (mxInline) {
      inlineModel = mxInline[1]
      msg = mxInline[2].trim() || msg  // keep original if no remainder
    }

    // "/model reset" or "/model clear" clears the session override
    if (inlineModel && (inlineModel === 'reset' || inlineModel === 'clear')) {
      setModelOverride(null)
      setInput('')
      return
    }

    // "/model <name>" with no query body — set session override and return
    if (inlineModel && !mxInline[2].trim()) {
      setModelOverride(inlineModel)
      setInput('')
      return
    }

    const effectiveModel = inlineModel || modelOverride || null  // null → server uses default

    setOpen(true)
    setInput('')
    setError(null)
    setHistory(prev => [...prev, { role: 'user', content: msg }])
    setStreaming(true)

    const body = { message: msg }
    if (effectiveModel) body.model = effectiveModel
    if (session.current) body.session = session.current

    const ans = { role: 'assistant', content: '', facts: [], notices: [], proposal: null,
                  fallback: false, modelUsed: null }
    const show = () => setLive({ ...ans, facts: [...ans.facts], notices: [...ans.notices] })
    const finish = () => {
      if (ans.content || ans.facts.length || ans.notices.length || ans.proposal) {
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
      ans.modelUsed = res.headers.get('X-Dispatch-Model') || effectiveModel || serverModel

      const reader  = res.body.getReader()
      const decoder = new TextDecoder()
      let buf = ''
      let finished = false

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
          if (ev.type === 'meta') {
            if (ev.model) ans.modelUsed = ev.model
          } else if (ev.type === 'model_info') {
            ans.modelUsed = ev.model
          } else if (ev.type === 'fact') {
            ans.facts.push(ev.text)
          } else if (ev.type === 'notice') {
            ans.notices.push(ev.text)
          } else if (ev.type === 'text') {
            ans.content += ev.text
          } else if (ev.type === 'fallback') {
            ans.fallback = ans.facts.length > 0 && !ans.content
            if (ev.text && !ans.content) ans.content = ev.text
          } else if (ev.type === 'proposal') {
            ans.proposal = ev
          } else if (ev.type === 'done') {
            finished = true
            finish()
          } else if (ev.type === 'error') {
            throw new Error(ev.detail || 'stream error')
          }
          if (!finished) show()
        }
      }

      if (!finished) finish()
    } catch (e) {
      setError(e.message)
      setLive(null)
      setStreaming(false)
    }

    inputRef.current?.focus()
  }, [input, streaming, modelOverride, serverModel, setOpen])

  const handleKey = useCallback((e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send() }
    if (e.key === 'Escape') setOpen(false)
  }, [send, setOpen])

  const clearHistory = () => {
    setHistory([])
    setError(null)
    setLive(null)
    inputRef.current?.focus()
    const q = session.current ? `?session=${encodeURIComponent(session.current)}` : ''
    fetch(`/api/chat/history${q}`, { method: 'DELETE' }).catch(() => {})
  }

  const cpsClass = cps?.score?.toLowerCase() || 'unknown'

  if (!open) return null

  return (
    <div className="dd-drawer dd-open" style={height ? { height: `${height}vh`, maxHeight: '92vh' } : undefined}>
      <div
        className="dd-resize"
        onPointerDown={startResize}
        role="separator"
        aria-orientation="horizontal"
        aria-label="Drag to resize the dispatch panel"
        title="Drag to resize"
      />
      {/* ── Header strip ── */}
      <div className="dd-strip">
        <button
          className="dd-toggle"
          onClick={() => setOpen(false)}
          title="Collapse dispatch panel"
          aria-label="Close dispatch panel"
        >
          ▼
        </button>

        <span className="dd-strip-label">DISP QUERY</span>

        {cps && (
          <span className={`cps-pill ${cpsClass}`} title={cps.narrative}>
            CPS: {cps.score}
          </span>
        )}

        {/* ── Model selector ── */}
        <div className="dd-model-wrap" ref={menuRef}>
          <button
            className={`dd-model-badge${modelOverride ? ' overridden' : ''}`}
            onClick={() => setShowModelMenu(v => !v)}
            title={modelOverride
              ? `Session model override: ${modelOverride} — click to change`
              : `Active model: ${serverModel} — click to override`}
          >
            {activeModel.replace('corporatetraveldc-pi5-', '')}
            {modelOverride && <span className="dd-model-lock">🔒</span>}
          </button>

          {showModelMenu && (
            <div className="dd-model-menu">
              <div className="dd-model-menu-title">Select model</div>
              {models.map(m => (
                <button
                  key={m}
                  className={`dd-model-opt${activeModel === m ? ' active' : ''}`}
                  onClick={() => { setModelOverride(m === serverModel ? null : m); setShowModelMenu(false) }}
                >
                  {m.replace('corporatetraveldc-pi5-', '')}
                  {m === serverModel && <span className="dd-model-default"> (default)</span>}
                </button>
              ))}
              {modelOverride && (
                <button
                  className="dd-model-opt dd-model-reset"
                  onClick={() => { setModelOverride(null); setShowModelMenu(false) }}
                >
                  ↩ Reset to default
                </button>
              )}
              <div className="dd-model-hint">
                Or type /model &lt;name&gt; in chat
              </div>
            </div>
          )}
        </div>

        {history.length > 0 && (
          <button className="dd-clr-btn" onClick={clearHistory} title="Clear this panel's history">CLR</button>
        )}
      </div>

      {/* ── Message log ── */}
      <div className="dd-body">
        <div className="dd-log">
          {history.length === 0 && !streaming && (
            <div className="dd-empty">
              Ask about a flight (UA 1234: plan, position, gate, baggage; ETA when you ask for it),
              weather, TFRs, NOTAMs, HEMS go/no-go (CPS), alerts, Amtrak at WAS, feed health or the
              daily brief. Say "watch UA 1234" to add a watch.
              <br />
              <span className="dd-empty-hint">
                Type /model &lt;name&gt; to choose the model for this session.
              </span>
            </div>
          )}

          {history.map((m, i) => <Message key={i} msg={m} />)}

          {live && (
            <div className="dd-msg dd-msg-assistant">
              <span className="dd-msg-role">DISP</span>
              <div className="dd-msg-main">
                {live.modelUsed && (
                  <span className="dd-msg-model dd-msg-model-live">[{live.modelUsed}]</span>
                )}
                {live.facts.length > 0 && (
                  <div className="dd-facts" aria-label="From the data">
                    {live.facts.map((f, i) => <div key={i} className="dd-fact">{f}</div>)}
                  </div>
                )}
                <span className="dd-msg-text">
                  {live.content
                    ? <>{live.content}<span className="dd-cursor">▊</span></>
                    : <span className="dd-thinking">{live.facts.length ? 'phrasing…' : 'looking it up…'}</span>
                  }
                </span>
              </div>
            </div>
          )}

          {error && <div className="dd-error">ERROR: {error}</div>}
          <div ref={bottomRef} />
        </div>

        <div className="dd-input-row">
          <textarea
            id="dd-input"
            ref={inputRef}
            className="dd-input"
            value={input}
            onChange={e => setInput(e.target.value)}
            onKeyDown={handleKey}
            placeholder="Ask dispatch — shift+enter for a new line, esc to close"
            aria-label="Ask dispatch"
            disabled={streaming}
            rows={1}
            autoComplete="off"
            spellCheck="false"
          />
          <button
            className={`dd-send-btn${streaming ? ' busy' : ''}`}
            onClick={send}
            disabled={streaming || !input.trim()}
          >
            {streaming ? '···' : 'SND'}
          </button>
        </div>
      </div>
    </div>
  )
}

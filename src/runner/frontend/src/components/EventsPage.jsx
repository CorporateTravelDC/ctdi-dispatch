import { useState, useCallback } from 'react'
import { NavLink } from 'react-router-dom'
import { useVisibilityAwareInterval } from '../hooks/useVisibilityAwareInterval.js'

// 2026-12-22: the Events page. One tile per event series, detected from every intel feed plus the operator's own
// event scopes (common/event_series.py, GET /api/v1/events). The older panel view is at /events/feed.
const POLL_MS = 5 * 60_000

export const STAGE_LABEL = {
  save_the_date: 'Save the date',
  registration_open: 'Registration open',
  agenda: 'Agenda',
  speakers: 'Speakers',
  venue: 'Venue',
  date_change: 'Date change',
  post_event: 'Post-event',
  mention: 'Mention',
}

export function eventsUrl(localOnly, q) {
  const p = new URLSearchParams({ limit: '120' })
  if (localOnly) p.set('local', 'true')
  if (q) p.set('q', q)
  return `/api/dispatch/api/v1/events?${p.toString()}`
}

function utcDate(ts) {
  if (!ts) return ''
  try { return new Date(ts * 1000).toISOString().slice(0, 10) } catch (_) { return '' }
}

// "+3" / "-2" / "0", with the two counts behind it.
export function delta(pair) {
  if (!pair) return ''
  const d = (pair.this || 0) - (pair.last || 0)
  return `${d > 0 ? '+' : ''}${d} (${pair.this || 0} vs ${pair.last || 0})`
}

function LinkList({ label, items, render }) {
  if (!items || !items.length) return null
  return (
    <div className="evt-links">
      <span className="evt-links-label">{label}</span>
      <ul>
        {items.map((it, i) => (
          <li key={i}>
            <a href={it.url} target="_blank" rel="noreferrer">{it.title}</a>
            {render ? <span className="evt-links-why"> {render(it)}</span> : null}
          </li>
        ))}
      </ul>
    </div>
  )
}

function EventTile({ t }) {
  const years = (t.editions || []).map(e => e.year).join(', ')
  return (
    <article className={`sig-card evt-tile${t.highlights && t.highlights.length ? ' evt-tile-hl' : ''}`}>
      <header className="evt-tile-head">
        <h3>{t.name}</h3>
        <span className="evt-chip">{STAGE_LABEL[t.stage] || 'No mentions yet'}</span>
        {t.origin === 'operator' && <span className="evt-chip evt-chip-op" title="Added by the operator">operator</span>}
        {t.local && <span className="evt-chip" title="DC-area">DC</span>}
      </header>
      <p className="sig-subtitle">
        Editions: {years || 'none yet'} · {t.mentions} mention{t.mentions === 1 ? '' : 's'}
        {t.last_at ? ` · last ${utcDate(t.last_at)} UTC` : ''}
      </p>
      {t.highlights && t.highlights.length > 0 && (
        <LinkList label="Highlight" items={t.highlights} render={h => `(${h.why})`} />
      )}
      {t.timeline && t.timeline.length > 0 && (
        <ol className="evt-timeline">
          {t.timeline.map((s, i) => (
            <li key={i}>
              <span className="evt-tl-date">{utcDate(s.at)}</span>{' '}
              <strong>{STAGE_LABEL[s.stage] || s.stage}</strong>{s.year ? ` (${s.year})` : ''}:{' '}
              <a href={s.url} target="_blank" rel="noreferrer">{s.title}</a>
            </li>
          ))}
        </ol>
      )}
      <p className="evt-trends" title="Mention counts by published time">
        MoM {delta(t.trends && t.trends.mom)} · QoQ {delta(t.trends && t.trends.qoq)} · YoY {delta(t.trends && t.trends.yoy)}
      </p>
      <LinkList label="RSS grabs" items={t.rss_grabs} render={g => `${g.outlet || ''} ${utcDate(g.at)}`.trim()} />
      <LinkList label="Related intel" items={t.related} render={r => r.outlet || ''} />
      <LinkList label="Our articles" items={t.articles} render={a => `(${a.why})`} />
    </article>
  )
}

export default function EventsPage() {
  const [tiles, setTiles] = useState(null)
  const [error, setError] = useState(null)
  const [localOnly, setLocalOnly] = useState(true)
  const [q, setQ] = useState('')

  const load = useCallback(async () => {
    try {
      const r = await fetch(eventsUrl(localOnly, q.trim()))
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      const d = await r.json()
      setTiles(Array.isArray(d.tiles) ? d.tiles : [])
      setError(null)
    } catch (e) {
      setTiles(prev => prev ?? [])
      setError(e && e.message ? e.message : 'unreachable')
    }
  }, [localOnly, q])

  useVisibilityAwareInterval(load, POLL_MS)

  return (
    <div className="panel-view signals-view">
      <div className="signals-header-row">
        <h2>Events</h2>
        <NavLink to="/events/feed" className="nav-link">Intel feed panels</NavLink>
        <label className="evt-filter">
          <input id="evt-local" type="checkbox" checked={localOnly} onChange={e => setLocalOnly(e.target.checked)} />
          {' '}DC-area only
        </label>
        <input id="evt-search" className="sig-search" placeholder="Filter events" value={q}
               onChange={e => setQ(e.target.value)} />
      </div>
      {error && (
        <p className="sig-subtitle" role="alert">
          The events did not load ({error}). The last good tiles stay below; the next try is in {POLL_MS / 60000} min.
        </p>
      )}
      <p className="sig-subtitle">
        One tile per event series, detected from every intel feed and the operator's event scopes. Highlights are
        first-mover or auto-promoted entities, items at the push threshold and News Desk picks.
      </p>
      {tiles === null ? <p className="sig-subtitle">Loading…</p>
        : tiles.length === 0 ? <p className="sig-subtitle">No events detected yet.</p>
        : <div className="sig-grid evt-grid">{tiles.map(t => <EventTile key={t.id} t={t} />)}</div>}
    </div>
  )
}

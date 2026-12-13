/**
 * NasInfraBox -- the collapsible NAS-wide box beside the map's nasinfra layer (spec v4 sections 7-8; 2026-12-13).
 * Top: the one plain sentence. Then the escalation banner when an event is open, one vs-normal row per kind
 * (sites now against the 28-day p50 / p95 / p99 / max at this hour, with the p99 line marked), the plain-language
 * description per kind, the national signals and the unplaced list (always listed, with its count).
 * Note: the API gives the current count and its percentiles, not a time series, so each row is a scaled strip,
 * not a sparkline.
 */
import { useState } from 'react'
import { loadBool, saveBool } from '../mapKit/format.js'
import { kindRows, openEvent, counts, fmtUtcEt } from './model.js'

export default function NasInfraBox({ data, error }) {
  const [open, setOpen] = useState(() => loadBool('nasinfra_box_open', true))
  const toggle = () => { setOpen(o => { saveBool('nasinfra_box_open', !o); return !o }) }
  const ev = openEvent(data?.national)
  const c = counts(data)
  const rows = kindRows(data?.vs_normal)
  const noBase = data?.vs_normal?.baseline === 'no_baseline'

  return (
    <section className={`nasi-box${open ? ' nasi-open' : ''}`} aria-label="NAS infrastructure">
      <button type="button" className="nasi-head" onClick={toggle} aria-expanded={open} aria-controls="nasi-body">
        <span className="nasi-title">NAS INFRA</span>
        <span className="nasi-pill">{c.places} places</span>
        {c.red > 0 && <span className="nasi-pill nasi-red">{c.red} down</span>}
        <span className="nasi-pill" title="Items no rule could place; always listed below">{c.unplaced} unplaced</span>
        <span className="nasi-caret" aria-hidden="true">{open ? '▾' : '▸'}</span>
      </button>
      {ev && (
        <div className={`nasi-banner nasi-banner-${ev.level === 'national' ? 'national' : 'watch'}`} role="status">
          {ev.level === 'national' ? 'NATIONAL' : 'WATCH'} event open since {fmtUtcEt(ev.opened_at)}
          {ev.summary ? ` — ${ev.summary}` : ''}
        </div>
      )}
      {open && (
        <div id="nasi-body" className="nasi-body">
          {error && <p className="nasi-error">{error}</p>}
          <p className="nasi-summary">{data?.summary || 'Loading NAS infrastructure…'}</p>
          {noBase && <p className="nasi-note">No baseline yet: the first 28 days build it. Nothing here pushes until then.</p>}
          <ul className="nasi-kinds">
            {rows.map(r => (
              <li key={r.kind} className={`nasi-kind nasi-level-${r.level}`}>
                <div className="nasi-kind-head">
                  <span className="nasi-kind-label">{r.label}</span>
                  <span className="nasi-kind-now">{r.sites} site{r.sites === 1 ? '' : 's'}</span>
                  <span className="nasi-kind-level">{r.levelLabel}</span>
                </div>
                <div className="nasi-strip" aria-hidden="true">
                  {r.hasBaseline && <span className="nasi-band" style={{ left: `${r.p50}%`, width: `${Math.max(0, r.p95 - r.p50)}%` }} />}
                  {r.hasBaseline && <span className="nasi-p99" style={{ left: `${r.p99}%` }} title="p99" />}
                  {r.hasBaseline && <span className="nasi-max" style={{ left: `${r.max}%` }} title="28-day max" />}
                  <span className="nasi-now" style={{ left: `${r.now}%` }} />
                </div>
                <p className="nasi-help">{r.help}</p>
                {r.siteList.length > 0 && <p className="nasi-sites">{r.siteList.join(', ')}</p>}
              </li>
            ))}
          </ul>
          <h3 className="nasi-h">National signals ({c.signals})</h3>
          {c.signals === 0 ? <p className="nasi-note">None in this window.</p> : (
            <ul className="nasi-list">
              {data.national.signals.slice(0, 20).map((s, i) => (
                <li key={`${s.trigger}-${s.key}-${i}`}>{fmtUtcEt(s.at)} · {s.trigger}{s.level ? ` · ${s.level}` : ''}</li>
              ))}
            </ul>
          )}
          <h3 className="nasi-h">Unplaced ({c.unplaced})</h3>
          {c.unplaced === 0 ? <p className="nasi-note">Every item was placed.</p> : (
            <ul className="nasi-list">
              {data.unplaced.slice(0, 30).map((u, i) => (
                <li key={`${u.source}-${u.facility}-${u.system}-${i}`}>
                  {u.facility} · {u.system} · {u.state || '—'} · {fmtUtcEt(u.first)}
                </li>
              ))}
              {c.unplaced > 30 && <li className="nasi-note">+{c.unplaced - 30} more</li>}
            </ul>
          )}
          {data?.window && <p className="nasi-foot">Window {fmtUtcEt(data.window.start)} – {fmtUtcEt(data.window.end)}
            {data.reference_cycle ? ` · NASR cycle ${data.reference_cycle}` : ' · NASR not loaded yet'}</p>}
        </div>
      )}
    </section>
  )
}

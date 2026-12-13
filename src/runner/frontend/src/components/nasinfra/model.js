/**
 * nasinfra/model.js -- pure logic for the NAS infrastructure map layer (spec v4 sections 7-8; 2026-12-13).
 *
 * No React, no Leaflet, no fetch: everything here takes the /api/v1/nas/infra-map answer (or a part of it) and
 * returns plain values, so tests/runner/test_nasinfra_layer.py runs it under node. Facility data only -- the API
 * returns no aircraft identifier and nothing here would show one.
 */

// Severity colours: down red, degraded amber, info grey (spec section 8).
export const SEVERITY_COLOR = { red: '#ff3b3b', amber: '#ffb020', grey: '#8a94a6' }

// Strength follows how unusual a place is FOR THAT PLACE, not its count: new / unusual get a halo, raised is
// drawn normally, usual is faded; "no baseline yet" (our first 28 days) is drawn neutral.
export const UNUSUAL_STYLE = {
  new:         { opacity: 1.0,  fillOpacity: 0.30, halo: true,  label: 'new for this place' },
  unusual:     { opacity: 1.0,  fillOpacity: 0.26, halo: true,  label: 'unusual for this place' },
  raised:      { opacity: 0.85, fillOpacity: 0.18, halo: false, label: 'raised for this place' },
  usual:       { opacity: 0.4,  fillOpacity: 0.06, halo: false, label: 'usual for this place' },
  no_baseline: { opacity: 0.7,  fillOpacity: 0.12, halo: false, label: 'no baseline yet' },
}

export const KIND_LABEL = {
  link: 'STDDS links', tbfm: 'TBFM interfaces', centre: 'ERAM centres', eq: 'Equipment restrictions',
  release: 'TBFM release mode',
}

// Plain-language description per kind (shown in the NAS-wide box).
export const KIND_HELP = {
  link: 'Surveillance and surface-data links from terminal facilities (radar displays, runway visual range, '
      + 'tower data, surface surveillance) reported failed or degraded.',
  tbfm: 'Time-based flow management interfaces: the links that let metering see radar, weather and traffic '
      + 'data. Down here means arrival times from that centre may be working on stale inputs.',
  centre: 'En-route centre host status changes outside their usual overnight window.',
  eq: 'Restrictions issued because equipment, frequencies or communications are out.',
  release: 'Departure release mode switched to manual: towers must call for each release.',
}

export const LEVEL_LABEL = {
  normal: 'normal', elevated: 'above p95', high: 'above p99', extreme: 'above the 28-day max',
  no_baseline: 'no baseline yet',
}

export function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]))
}

export function placeStyle(place) {
  const sev = SEVERITY_COLOR[place?.severity] ? place.severity : 'grey'
  const u = UNUSUAL_STYLE[place?.unusual] || UNUSUAL_STYLE.no_baseline
  return { color: SEVERITY_COLOR[sev], severity: sev, ...u }
}

// GeoJSON [lon, lat] -> Leaflet [lat, lon]. Returns {type: 'point', latlng} | {type: 'polygon', latlngs} | null.
export function toLeaflet(geometry) {
  if (!geometry || !Array.isArray(geometry.coordinates)) return null
  if (geometry.type === 'Point') {
    const [lon, lat] = geometry.coordinates
    return Number.isFinite(lat) && Number.isFinite(lon) ? { type: 'point', latlng: [lat, lon] } : null
  }
  if (geometry.type === 'Polygon') {
    const ring = (geometry.coordinates[0] || []).filter(p => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1]))
    return ring.length >= 3 ? { type: 'polygon', latlngs: ring.map(([lon, lat]) => [lat, lon]) } : null
  }
  return null
}

// "2026-01-01T12:00:00Z" -> "12:00Z (07:00 ET)". ET comes from the time-zone database (DST-correct), never a
// fixed offset.
export function fmtUtcEt(iso) {
  const d = new Date(iso)
  if (!iso || Number.isNaN(d.getTime())) return ''
  const opts = { hour: '2-digit', minute: '2-digit', hour12: false }
  const utc = new Intl.DateTimeFormat('en-GB', { ...opts, timeZone: 'UTC' }).format(d)
  const et = new Intl.DateTimeFormat('en-GB', { ...opts, timeZone: 'America/New_York' }).format(d)
  return `${utc}Z (${et} ET)`
}

export function placeTitle(place) {
  const kind = { airport: 'Airport', tracon: 'TRACON', centre: 'Centre' }[place?.kind] || 'Place'
  return `${kind} ${place?.id ?? ''}${place?.name ? ` · ${place.name}` : ''}`
}

// Tooltip HTML (escaped): the place, its unusual label, then each folded line with its first and last time.
export function tooltipHtml(place, maxLines = 6) {
  const st = placeStyle(place)
  const lines = (place?.lines || []).slice(0, maxLines).map(ln => {
    const t = ln.times || []
    const when = t.length ? (t.length > 1 ? `${fmtUtcEt(t[0])} – ${fmtUtcEt(t[t.length - 1])}` : fmtUtcEt(t[0])) : ''
    return `<div class="nasi-tt-line nasi-${esc(ln.severity)}">${esc(ln.title)}${ln.text ? ` · ${esc(ln.text)}` : ''}`
      + `${ln.reports > 1 ? ` ×${esc(ln.reports)}` : ''}${when ? `<br/><span class="nasi-tt-when">${esc(when)}</span>` : ''}</div>`
  }).join('')
  const more = (place?.lines || []).length > maxLines ? `<div class="nasi-tt-more">+${(place.lines.length - maxLines)} more</div>` : ''
  return `<b>${esc(placeTitle(place))}</b><div class="nasi-tt-label">${esc(st.label)}</div>${lines}${more}`
}

// One row per kind for the NAS-wide box: sites now against its 28-day percentiles, on a shared 0..scaleMax axis.
export function kindRows(vsNormal) {
  const kinds = vsNormal?.kinds || {}
  return Object.keys(KIND_LABEL).filter(k => kinds[k]).map(k => {
    const v = kinds[k]
    const b = v.baseline || null
    const scaleMax = Math.max(3, v.sites || 0, b?.max || 0, b?.p99 || 0)
    const pct = x => (x == null ? null : Math.max(0, Math.min(100, (x / scaleMax) * 100)))
    return {
      kind: k, label: KIND_LABEL[k], help: KIND_HELP[k], sites: v.sites || 0, level: v.level || 'normal',
      levelLabel: LEVEL_LABEL[v.level] || v.level || '', hasBaseline: !!b,
      now: pct(v.sites || 0), p50: pct(b?.p50), p95: pct(b?.p95), p99: pct(b?.p99), max: pct(b?.max),
      siteList: (v.site_list || []).slice(0, 12),
    }
  })
}

export function openEvent(national) {
  const ev = (national?.events || []).filter(e => !e.closed_at)
  if (!ev.length) return null
  return ev.find(e => e.level === 'national') || ev[0]
}

export function counts(data) {
  const places = data?.places || []
  const by = { airport: 0, tracon: 0, centre: 0 }
  for (const p of places) if (by[p.kind] !== undefined) by[p.kind] += 1
  return { ...by, places: places.length, unplaced: (data?.unplaced || []).length,
           signals: (data?.national?.signals || []).length, red: places.filter(p => p.severity === 'red').length }
}

// 2026-12-13: keep a dragged NAS box on screen (4 px margin). p = {x, y} or {x: null} (docked); el = the box
// (offsetWidth/offsetHeight); win = {innerWidth, innerHeight}.
export function clampPos(p, el, win) {
  if (!p || p.x === null || p.x === undefined) return p
  const w = (el && el.offsetWidth) || 300, h = (el && el.offsetHeight) || 40
  const maxX = Math.max(0, win.innerWidth - w - 4), maxY = Math.max(0, win.innerHeight - h - 4)
  return { x: Math.min(Math.max(4, p.x), maxX), y: Math.min(Math.max(4, p.y), maxY) }
}

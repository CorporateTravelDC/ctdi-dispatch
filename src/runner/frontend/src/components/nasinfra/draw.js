/**
 * nasinfra/draw.js -- draws the infra-map answer into a Leaflet layer group (spec v4 section 8; 2026-12-13).
 * Airports as dots, TRACONs as hulls, centres as boundaries; colour = severity, strength = how unusual the place is
 * for itself (halo for new / unusual, faded for usual). Tooltips open on hover or tap only (never permanent).
 */
import { placeStyle, toLeaflet, tooltipHtml } from './model.js'

const ORDER = { centre: 0, tracon: 1, airport: 2 }   // boundaries under hulls under dots

export function drawNasInfra(L, group, data) {
  group.clearLayers()
  const places = [...(data?.places || [])].sort((a, b) => (ORDER[a.kind] ?? 3) - (ORDER[b.kind] ?? 3))
  for (const p of places) {
    const geo = toLeaflet(p.geometry)
    if (!geo) continue
    const st = placeStyle(p)
    const tt = [tooltipHtml(p), { className: 'tfr-tooltip nasi-tooltip', sticky: geo.type === 'polygon' }]
    if (geo.type === 'point') {
      if (st.halo) {
        L.circleMarker(geo.latlng, { radius: 13, color: st.color, weight: 1, opacity: 0.55, fill: true,
          fillOpacity: 0.12, interactive: false }).addTo(group)
      }
      L.circleMarker(geo.latlng, { radius: 6, color: st.color, weight: 2, opacity: st.opacity, fill: true,
        fillColor: st.color, fillOpacity: Math.max(0.35, st.fillOpacity * 2) })
        .addTo(group).bindTooltip(...tt)
    } else {
      const isCentre = p.kind === 'centre'
      if (st.halo) {
        L.polygon(geo.latlngs, { color: st.color, weight: isCentre ? 6 : 8, opacity: 0.18, fill: false,
          interactive: false }).addTo(group)
      }
      L.polygon(geo.latlngs, { color: st.color, weight: isCentre ? 1.5 : 2, opacity: st.opacity, fill: true,
        fillOpacity: isCentre ? st.fillOpacity * 0.5 : st.fillOpacity, dashArray: isCentre ? '6 4' : null })
        .addTo(group).bindTooltip(...tt)
    }
  }
}

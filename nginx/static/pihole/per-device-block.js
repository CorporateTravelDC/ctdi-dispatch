// nginx/static/pihole/per-device-block.js -- 2026-12-28 (operator: "see directly from the Pi-hole dashboard the
// per-device blockage percentage, not just the overall percentage from the box").
// The vhost pihole.example.com adds this one script to the dashboard page only (nginx sub_filter), so a
// Pi-hole update never removes it. It reads the two lists the dashboard already reads (top clients, all and blocked
// only), in the same signed-in session with the page's own CSRF token, and adds a panel: each device, its queries,
// its blocked queries and its block rate, for the last 24 h that FTL keeps in memory. Read only: it changes nothing.
// 2026-12-28 (operator): a device shows only as dev-<tag>-<last octet>, from /admin/ctdc/device-labels.json (written by
// config/pihole/device-labels, served to a signed-in session only). Never its address or host name, so a screenshot
// can be shared. A device with no tag shows as dev-untagged-<last octet>.
"use strict";
(() => {
  const COUNT = 100;
  const REFRESH_MS = 60000;

  // rows(total, blocked) -> [{ip, name, total, blocked, pct}], most queries first. Pure, so the tests can run it.
  function rows(total, blocked) {
    const b = new Map();
    for (const c of (blocked && blocked.clients) || []) b.set(c.ip, c.count || 0);
    const out = [];
    for (const c of (total && total.clients) || []) {
      const t = c.count || 0;
      const k = Math.min(b.get(c.ip) || 0, t);
      out.push({ ip: c.ip, name: c.name || "", total: t, blocked: k, pct: t > 0 ? (100 * k) / t : 0 });
    }
    out.sort((x, y) => y.total - x.total || (x.ip < y.ip ? -1 : 1));
    return out;
  }
  function lastOctet(ip) {
    if (ip.includes(":")) return (ip.replace(/:+$/, "").split(":").pop() || "0").toLowerCase();
    return ip.split(".").pop();
  }
  // shown(ip, labels) -> the text for a device: its label, else dev-untagged-<last octet>. Never the address or name.
  function shown(ip, labels) {
    const l = labels && Object.prototype.hasOwnProperty.call(labels, ip) ? labels[ip] : "";
    return /^dev-[0-9a-f]{10}-[0-9a-f]{1,4}$/.test(l) ? l : "dev-untagged-" + lastOctet(ip);
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = { rows, shown };
    return;
  }

  function cell(text, cls) {
    const td = document.createElement("td");
    td.textContent = text;
    if (cls) td.className = cls;
    return td;
  }

  function box() {
    let el = document.getElementById("ctdc-device-block-rate");
    if (el) return el;
    el = document.createElement("div");
    el.className = "row";
    el.innerHTML =
      '<div class="col-md-12"><div class="box" id="ctdc-device-block-rate">' +
      '<div class="box-header with-border"><h3 class="box-title">Block rate by device (last 24 h)</h3></div>' +
      '<div class="box-body"><div class="table-responsive"><table class="table table-striped table-bordered">' +
      "<thead><tr><th>Device</th><th>Queries</th><th>Blocked</th><th>Block rate</th></tr></thead>" +
      '<tbody></tbody></table></div><p class="text-muted ctdc-note"></p></div></div></div>';
    const anchor = document.getElementById("client-frequency-blocked");
    const row = anchor && anchor.closest(".row");
    if (row && row.parentNode) row.parentNode.insertBefore(el, row.nextSibling);
    else (document.querySelector("section.content") || document.body).appendChild(el);
    return document.getElementById("ctdc-device-block-rate");
  }

  function draw(list, note, labels) {
    const b = box();
    const tbody = b.querySelector("tbody");
    tbody.textContent = "";
    if (list.length === 0) {
      const tr = document.createElement("tr");
      const td = cell("- No data -", "text-center");
      td.colSpan = 4;
      tr.appendChild(td);
      tbody.appendChild(tr);
    }
    for (const r of list) {
      const tr = document.createElement("tr");
      const a = document.createElement("a");
      a.href = "queries?client_ip=" + encodeURIComponent(r.ip);
      a.textContent = shown(r.ip, labels);
      const td = document.createElement("td");
      td.appendChild(a);
      tr.appendChild(td);
      tr.appendChild(cell(r.total.toLocaleString()));
      tr.appendChild(cell(r.blocked.toLocaleString()));
      const pc = document.createElement("td");
      const bar = document.createElement("div");
      bar.className = "progress progress-sm";
      bar.title = r.pct.toFixed(1) + "% of this device's queries were blocked";
      const fill = document.createElement("div");
      fill.className = "progress-bar queries-blocked";
      fill.style.width = Math.min(100, r.pct).toFixed(1) + "%";
      bar.appendChild(fill);
      const lbl = document.createElement("span");
      lbl.textContent = r.pct.toFixed(1) + "%";
      pc.appendChild(lbl);
      pc.appendChild(bar);
      tr.appendChild(pc);
      tbody.appendChild(tr);
    }
    b.querySelector(".ctdc-note").textContent = note;
  }

  async function get(path, absolute) {
    const base = absolute ? "" : (document.body && document.body.dataset.apiurl) || "/api";
    const meta = document.querySelector('meta[name="csrf-token"]');
    const r = await fetch(base + path, {
      credentials: "same-origin",
      headers: meta ? { "X-CSRF-TOKEN": meta.getAttribute("content") } : {},
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }

  async function refresh() {
    try {
      const [t, b] = await Promise.all([
        get("/stats/top_clients?count=" + COUNT),
        get("/stats/top_clients?blocked=true&count=" + COUNT),
      ]);
      let labels = {};
      try {
        labels = (await get("/admin/ctdc/device-labels.json", true)).labels || {};
      } catch (e) {
        labels = {};
      }
      const list = rows(t, b);
      draw(list, "Up to " + COUNT + " devices by queries. Updated " + new Date().toISOString().slice(11, 16) +
        " UTC. Block rate = blocked / all queries from that device.", labels);
    } catch (e) {
      draw([], "Could not read the client lists (" + e.message + "). Sign in again if the session ended.", {});
    }
  }

  function start() {
    if (!document.getElementById("client-frequency")) return; // not the dashboard page
    refresh();
    setInterval(refresh, REFRESH_MS);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();

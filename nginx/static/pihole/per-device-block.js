// nginx/static/pihole/per-device-block.js -- 2026-12-28 (operator: "see directly from the Pi-hole dashboard the
// per-device blockage percentage, not just the overall percentage from the box").
// The vhost pihole.example.com adds this one script to the dashboard page only (nginx sub_filter), so a
// Pi-hole update never removes it. It reads the two lists the dashboard already reads (top clients, all and blocked
// only), in the same signed-in session with the page's own CSRF token, and adds a panel: each device, its queries,
// its blocked queries and its block rate, for the last 24 h that FTL keeps in memory. Read only: it changes nothing.
// 2026-12-28 (operator): a device shows only as dev-<tag>-<last octet>, from /admin/ctdc/device-labels.json (written by
// config/pihole/device-labels, served to a signed-in session only). Never its address or host name, so a screenshot
// can be shared. A device with no tag shows as dev-untagged-<last octet>.
// 2026-12-28 (operator: "replace all 100.94. with the dev-tag-last octet label"): the vhost now adds this script to
// every admin page, and on every page each tailnet address (IPv4 100.64.0.0/10, IPv6 fd7a:115c:a1e0::/48) in the text
// and in title attributes becomes its label, also in tables Pi-hole redraws later (Top Clients, Query Log, Network).
// Text inputs keep what is typed. The panel itself still shows only on the dashboard.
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
  // 2026-12-30: an IPv6 address carries its device's IPv4 octet plus -v6 (dev-<tag>-84-v6), or -v6-<group> when
  // the device has no IPv4 address (config/pihole/device-labels).
  const LABEL_RE = /^dev-[0-9a-f]{10}-(?:[0-9]{1,3}(?:-v6)?|v6-[0-9a-f]{1,4})$/;
  // shown(ip, labels) -> the text for a device: its label, else dev-untagged-<last octet>. Never the address or name.
  function shown(ip, labels) {
    const l = labels && Object.prototype.hasOwnProperty.call(labels, ip) ? labels[ip] : "";
    return LABEL_RE.test(l) ? l : "dev-untagged-" + lastOctet(ip);
  }
  // Tailnet addresses: IPv4 100.64.0.0/10 and Tailscale's IPv6 fd7a:115c:a1e0::/48, not inside a longer token.
  const TAILNET_RE = /(?<![0-9A-Za-z:]|[0-9A-Za-z]\.)(?:100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])\.(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])|fd7a:115c:a1e0(?::[0-9a-fA-F]{0,4}){1,5})(?![0-9A-Za-z:]|\.[0-9A-Za-z])/g;
  // relabel(text, labels) -> text with every tailnet address replaced by its label. Pure.
  function relabel(text, labels) {
    return typeof text === "string" ? text.replace(TAILNET_RE, (ip) => shown(ip.toLowerCase(), labels)) : text;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = { rows, shown, relabel };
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

  // ---- every admin page: tailnet addresses become labels, now and whenever Pi-hole redraws a table ----
  let LABELS = null;
  const SKIP = new Set(["SCRIPT", "STYLE", "TEXTAREA", "INPUT", "NOSCRIPT"]);
  function fixNode(n) {
    if (LABELS === null) return;
    if (n.nodeType === 3) {
      if (n.parentNode && SKIP.has(n.parentNode.nodeName)) return;
      const v = relabel(n.nodeValue, LABELS);
      if (v !== n.nodeValue) n.nodeValue = v;
      return;
    }
    if (n.nodeType !== 1 || SKIP.has(n.nodeName)) return;
    const t = n.getAttribute && n.getAttribute("title");
    if (t) {
      const v = relabel(t, LABELS);
      if (v !== t) n.setAttribute("title", v);
    }
    const w = document.createTreeWalker(n, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
    for (let x = w.nextNode(); x; x = w.nextNode()) {
      if (x.nodeType === 3) {
        if (x.parentNode && SKIP.has(x.parentNode.nodeName)) continue;
        const v = relabel(x.nodeValue, LABELS);
        if (v !== x.nodeValue) x.nodeValue = v;
      } else if (x.getAttribute) {
        const a = x.getAttribute("title");
        if (a) {
          const v = relabel(a, LABELS);
          if (v !== a) x.setAttribute("title", v);
        }
      }
    }
  }
  async function loadLabels() {
    try {
      LABELS = (await get("/admin/ctdc/device-labels.json", true)).labels || {};
    } catch (e) {
      if (LABELS === null) LABELS = {}; // no session or no map: addresses still go, as dev-untagged-<octet>
    }
    fixNode(document.body);
  }
  function relabelPage() {
    new MutationObserver((muts) => {
      for (const m of muts) {
        if (m.type === "characterData") fixNode(m.target);
        else if (m.type === "attributes") fixNode(m.target);
        else for (const n of m.addedNodes) fixNode(n);
      }
    }).observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true,
                                attributeFilter: ["title"] });
    loadLabels();
    setInterval(loadLabels, 15 * 60000);
  }

  function start() {
    relabelPage();
    if (!document.getElementById("client-frequency")) return; // the panel is for the dashboard page only
    refresh();
    setInterval(refresh, REFRESH_MS);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();

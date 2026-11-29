// Anonymous usage metrics: which site sent people here, whether they trained a
// network or drew a digit, how long they actively used the page, and whether they
// came back. Each browser gets a random ID in localStorage (no cookie); nothing
// else about the visitor is sent, and the server stores no IP address.
//
// Off when the browser sends Global Privacy Control or Do Not Track, and when the
// page is opened with ?notrack (remembered, to leave your own visits out; ?track
// turns it back on). Off the live site, events are logged to the console instead.
(() => {
  "use strict";
  const LIVE = location.hostname === "nnplayground.dev";
  const ENDPOINT = "/api/e";
  const IDLE_MS = 30000; // active = page visible and input within the last 30 s (or training running)

  const store = (() => {
    try { localStorage.setItem("nn-probe", "1"); localStorage.removeItem("nn-probe"); return localStorage; }
    catch { return null; } // private mode / storage blocked: treat as no tracking
  })();
  const params = new URLSearchParams(location.search);
  if (store && params.has("notrack")) store.setItem("nn-notrack", "1");
  if (store && params.has("track")) store.removeItem("nn-notrack");

  const optedOut = !store || store.getItem("nn-notrack") === "1" ||
    navigator.globalPrivacyControl === true || navigator.doNotTrack === "1";

  const tag = (params.get("ref") || params.get("utm_source") || "").toLowerCase().slice(0, 40);
  // Keep shared links clean: drop the tracking-only parameters from the address bar.
  if (["ref", "utm_source", "utm_medium", "utm_campaign", "notrack", "track"].some((k) => params.has(k))) {
    for (const k of ["ref", "utm_source", "utm_medium", "utm_campaign", "notrack", "track"]) params.delete(k);
    const qs = params.toString();
    history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "") + location.hash);
  }

  const noop = { track() {}, setBusy() {} };
  if (optedOut) { window.metrics = noop; return; }

  const randomId = () => {
    const b = crypto.getRandomValues(new Uint8Array(12));
    return Array.from(b, (x) => x.toString(36).padStart(2, "0")).join("").slice(0, 20);
  };
  let vid = store.getItem("nn-vid");
  if (!vid || !/^[A-Za-z0-9]{8,32}$/.test(vid)) { vid = randomId(); store.setItem("nn-vid", vid); }
  const sid = randomId();

  function send(type, extra = {}) {
    const q = new URLSearchParams({ t: type, v: vid, s: sid, ...extra });
    if (!LIVE) { console.debug("[metrics]", Object.fromEntries(q)); return; }
    fetch(`${ENDPOINT}?${q}`, { method: "GET", keepalive: true, credentials: "omit", cache: "no-store" })
      .catch(() => {});
  }

  // Page view, with the referring site (its host only) and any ?ref= tag.
  let refHost = "";
  try {
    const r = document.referrer && new URL(document.referrer);
    if (r && r.hostname !== location.hostname) refHost = r.hostname.toLowerCase();
  } catch {}
  send("view", { ...(refHost && { r: refHost }), ...(tag && { src: tag }) });

  // Milestones: sent once per page load.
  const sent = new Set();
  function track(name) {
    if (sent.has(name)) return;
    sent.add(name);
    send(name);
  }

  // Active time.
  let busy = () => false, lastInput = performance.now(), activeMs = 0, reportedMs = 0;
  for (const ev of ["pointerdown", "pointermove", "keydown", "wheel", "scroll", "touchstart"])
    addEventListener(ev, () => { lastInput = performance.now(); }, { passive: true, capture: true });
  setInterval(() => {
    if (document.visibilityState === "visible" && (performance.now() - lastInput < IDLE_MS || busy()))
      activeMs += 1000;
  }, 1000);
  function flushTime() {
    if (activeMs - reportedMs < 1000) return;
    reportedMs = activeMs;
    send("time", { ms: String(activeMs) });
  }
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") flushTime(); });
  addEventListener("pagehide", flushTime);
  setInterval(flushTime, 60000); // in case the tab is closed without a hidden event

  window.metrics = { track, setBusy(fn) { busy = fn; } };
})();

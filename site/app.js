// "What's on near you": loads events.json and shows events within the chosen distance as poster cards.
(function () {
  const $ = (id) => document.getElementById(id);
  const status = $("status"), results = $("results"), radius = $("radius");
  let events = null, here = null;

  function km(a, b) {
    const R = 6371, r = (x) => (x * Math.PI) / 180;
    const dLat = r(b.lat - a.lat), dLng = r(b.lng - a.lng);
    const h = Math.sin(dLat / 2) ** 2 + Math.cos(r(a.lat)) * Math.cos(r(b.lat)) * Math.sin(dLng / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(h));
  }
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const parts = (iso) => {
    const d = new Date(iso + "T12:00:00");
    return [d.toLocaleDateString("en-ZA", { weekday: "short" }), d.getDate(), d.toLocaleDateString("en-ZA", { month: "short" })];
  };

  function card(e) {
    const href = `${window.BASE}/e/${e.id}/`, [wd, dd, mm] = parts(e.d);
    const media = e.img
      ? `<img src="${href}thumb.jpg" alt="Poster: ${esc(e.t)}" loading="lazy" decoding="async">`
      : `<div class="textcard" style="--bg:${e.bg};--fg:${e.fg}"><span class="tc-title">${esc(e.t)}</span><span class="tc-season">${esc(e.s)}</span></div>`;
    return `<li><a class="card" href="${href}"><div class="media">${media}` +
      `<span class="badge" style="--ring:${e.bg}"><small>${wd}</small><b>${dd}</b><small>${mm}</small></span></div>` +
      `<div class="meta"><strong>${esc(e.t)}</strong><span>${e.tm ? e.tm + ", " : ""}${esc(e.p)}</span>` +
      `<span>${e.km.toFixed(1)} km away</span></div></a></li>`;
  }

  function render() {
    if (!events || !here) return;
    const max = Number(radius.value);
    const near = events.map((e) => ({ ...e, km: km(here, e) })).filter((e) => e.km <= max);
    status.textContent = near.length ? `${near.length} coming up within ${max} km` : `Nothing within ${max} km yet. Try a wider distance.`;
    results.innerHTML = near.slice(0, 40).map(card).join("");
  }

  $("locate").addEventListener("click", () => {
    if (!navigator.geolocation) { status.textContent = "Your browser can't share its location. Pick a diocese above instead."; return; }
    status.textContent = "Finding you…";
    navigator.geolocation.getCurrentPosition(
      (pos) => { here = { lat: pos.coords.latitude, lng: pos.coords.longitude }; render(); },
      () => { status.textContent = "Location not shared. Pick a diocese above instead."; },
      { maximumAge: 600000, timeout: 10000 });
    if (!events) fetch(window.BASE + "/events.json").then((r) => r.json()).then((d) => { events = d; render(); });
  });
  radius.addEventListener("change", render);
})();

// "Events near you": loads events.json and filters by distance from the visitor.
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
  const esc = (s) => s.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const day = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("en-ZA", { weekday: "short", day: "numeric", month: "short" });

  function render() {
    if (!events || !here) return;
    const max = Number(radius.value);
    const near = events.map((e) => ({ ...e, km: km(here, e) })).filter((e) => e.km <= max);
    status.textContent = near.length ? `${near.length} upcoming within ${max} km` : `Nothing within ${max} km. Try a wider radius.`;
    results.innerHTML = '<ul class="events">' + near.slice(0, 100).map((e) =>
      `<li><a href="${window.BASE}/e/${e.id}/"><span class="time">${day(e.d)}${e.tm ? " " + e.tm : ""}</span> <strong>${esc(e.t)}</strong></a>` +
      `<span class="where">${esc(e.p)} · ${e.km.toFixed(1)} km</span></li>`).join("") + "</ul>";
  }

  $("locate").addEventListener("click", () => {
    if (!navigator.geolocation) { status.textContent = "Your browser can't share location. Browse by diocese below."; return; }
    status.textContent = "Finding you…";
    navigator.geolocation.getCurrentPosition(
      (pos) => { here = { lat: pos.coords.latitude, lng: pos.coords.longitude }; render(); },
      () => { status.textContent = "Location not shared. Browse by diocese below."; },
      { maximumAge: 600000, timeout: 10000 });
    if (!events) fetch(window.BASE + "/events.json").then((r) => r.json()).then((d) => { events = d; render(); });
  });
  radius.addEventListener("change", render);
})();

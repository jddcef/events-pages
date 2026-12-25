"""Build the static site into _site/.

Pages:
  /                      diocese "stories", events near you, and everything coming up
  /d/<diocese>/          upcoming events in a diocese, as a poster grid
  /d/<diocese>/past/     past events archive
  /e/<event-id>/         one event: poster, details, calendar file, share buttons
  /events.json           upcoming events for the near-me search

Posters are stored as sent (photo, PNG, PDF). Here each one becomes
poster.jpg (sharp, for the event page), thumb.jpg (small, for the grid) and
original.<ext> (the file as sent). Events without a poster get a card in
the colour of the liturgical season.

Events that fail validation are skipped with a warning rather than
breaking the build, so one bad file never takes the site down.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sys
from html import escape
from itertools import groupby
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(__file__))
from common import ROOT, TZ, load_dioceses, load_events, load_parishes, validate_event  # noqa: E402
from liturgy import COLOURS, season  # noqa: E402

OUT = ROOT / "_site"
SITE_NAME = os.environ.get("SITE_NAME", "Parish Events")
BASE = os.environ.get("BASE_PATH", "").rstrip("/")   # e.g. "/events-pages" on a github.io project URL
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
SUBMIT_EMAIL = os.environ.get("SUBMIT_EMAIL", "").strip()   # where parishes send events; shown on every page
FONTS = ("https://fonts.googleapis.com/css2?family=Alegreya:wght@500;700;800"
         "&family=Alegreya+Sans:wght@400;500;700&display=swap")


# ---------------------------------------------------------------- images
def poster_images(e: dict, outdir: Path) -> bool:
    """Make poster.jpg + thumb.jpg (+ original.<ext>) for an event. False if it has no usable poster."""
    if not e.get("poster"):
        return False
    src = ROOT / Path(e["_file"]).parent / e["poster"]
    if not src.is_file():
        return False
    try:
        from PIL import Image, ImageOps
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        if src.suffix.lower() == ".pdf":
            import pypdfium2 as pdfium
            img = pdfium.PdfDocument(src.read_bytes())[0].render(scale=2).to_pil()
        else:
            img = ImageOps.exif_transpose(Image.open(src))
        img = img.convert("RGB")
        outdir.mkdir(parents=True, exist_ok=True)
        big = img.copy()
        big.thumbnail((1600, 1600), Image.LANCZOS)
        big.save(outdir / "poster.jpg", "JPEG", quality=84, optimize=True, progressive=True)
        small = img.copy()
        small.thumbnail((720, 1200), Image.LANCZOS)
        small.save(outdir / "thumb.jpg", "JPEG", quality=78, optimize=True, progressive=True)
        shutil.copy(src, outdir / f"original{src.suffix.lower()}")
        return True
    except Exception as exc:  # a broken poster shouldn't break the build
        print(f"::warning file={e['_file']}::poster skipped: {exc}")
        return False


# ---------------------------------------------------------------- pieces
def inbox() -> str:
    """'events@example.org' as a link, or plain words until the address is set."""
    if not SUBMIT_EMAIL:
        return "the events inbox"
    return f'<a href="mailto:{escape(quote(SUBMIT_EMAIL, safe="@+"))}">{escape(SUBMIT_EMAIL)}</a>'


def page(title: str, body: str, *, description: str = "", image: str = "", body_class: str = "") -> str:
    full = SITE_NAME if title == SITE_NAME else f"{title} | {SITE_NAME}"
    og = ""
    if description:
        og += f'<meta name="description" content="{escape(description)}">\n<meta property="og:description" content="{escape(description)}">\n'
    if image:
        og += f'<meta property="og:image" content="{escape(image)}">\n'
    return f"""<!doctype html>
<html lang="en-ZA"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(full)}</title>
<meta property="og:title" content="{escape(title)}">
{og}<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{FONTS}">
<link rel="stylesheet" href="{BASE}/style.css">
</head><body class="{body_class}">
<header class="top"><a class="brand" href="{BASE}/">{escape(SITE_NAME)}</a></header>
<main>{body}</main>
<footer class="foot">To list an event, email the details or a poster to {inbox()}.<br>
Updated {dt.datetime.now(TZ):%d %B %Y, %H:%M}</footer>
</body></html>"""


def day_label(iso: str) -> tuple[str, str, str]:
    d = dt.date.fromisoformat(iso)
    return d.strftime("%a"), str(d.day), d.strftime("%b")


def nice_date(iso: str) -> str:
    return dt.date.fromisoformat(iso).strftime("%A %d %B %Y").replace(" 0", " ")


def when(e: dict) -> str:
    s = nice_date(e["date"])
    if e.get("end_date") and e["end_date"] != e["date"]:
        s += f" to {nice_date(e['end_date'])}"
    if e.get("time"):
        s += f", {e['time']}" + (f" to {e['end_time']}" if e.get("end_time") else "")
    return s


def colour(iso: str, time: str | None = None) -> tuple[str, str, str]:
    name, key = season(dt.date.fromisoformat(iso), time)
    bg, fg = COLOURS[key]
    return name, bg, fg


def card(e: dict, parishes: dict, has_poster: bool, eager: bool = False) -> str:
    p = parishes[e["parish"]]
    wd, dd, mm = day_label(e["date"])
    sname, bg, fg = colour(e["date"], e.get("time"))
    href = f"{BASE}/e/{e['id']}/"
    if has_poster:
        media = (f'<img src="{href}thumb.jpg" alt="Poster: {escape(e["title"])}" loading="{"eager" if eager else "lazy"}" decoding="async">')
    else:
        media = (f'<div class="textcard" style="--bg:{bg};--fg:{fg}" title="{sname}">'
                 f'<span class="tc-title">{escape(e["title"])}</span>'
                 f'<span class="tc-season">{sname}</span></div>')
    time = f"{e['time']}, " if e.get("time") else ""
    return (f'<li><a class="card" href="{href}">'
            f'<div class="media">{media}'
            f'<span class="badge" style="--ring:{bg}"><small>{wd}</small><b>{dd}</b><small>{mm}</small></span></div>'
            f'<div class="meta"><strong>{escape(e["title"])}</strong>'
            f'<span>{time}{escape(p["name"])}, {escape(p.get("place", ""))}</span></div></a></li>')


def grid(events: list[dict], parishes: dict, posters: set, months=True) -> str:
    if not events:
        return f'<p class="empty">Nothing listed yet. Parishes can email their events and posters to {inbox()}.</p>'
    out, n = [], 0
    for month, in_month in groupby(events, key=lambda e: e["date"][:7]):
        if months:
            out.append(f'<h2 class="month">{dt.date.fromisoformat(month + "-01"):%B %Y}</h2>')
        cards = []
        for e in in_month:
            cards.append(card(e, parishes, e["id"] in posters, eager=n < 6))  # first screenful loads at once
            n += 1
        out.append('<ul class="grid">' + "".join(cards) + "</ul>")
    return "\n".join(out)


def ics(e: dict, p: dict) -> str:
    def stamp(d, t):
        return f"{d.replace('-', '')}T{t.replace(':', '')}00" if t else d.replace("-", "")
    end_d = e.get("end_date") or e["date"]
    if e.get("time"):
        start = f"DTSTART;TZID=Africa/Johannesburg:{stamp(e['date'], e['time'])}"
        end = f"DTEND;TZID=Africa/Johannesburg:{stamp(end_d, e.get('end_time') or e['time'])}"
    else:  # all-day: DTEND is exclusive
        nxt = (dt.date.fromisoformat(end_d) + dt.timedelta(days=1)).isoformat()
        start, end = f"DTSTART;VALUE=DATE:{stamp(e['date'], None)}", f"DTEND;VALUE=DATE:{stamp(nxt, None)}"

    def esc(s):
        return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    loc = e.get("venue") or f"{p['name']}, {p.get('place', '')}"
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//parish-events//EN", "BEGIN:VEVENT",
        f"UID:{e['id']}@parish-events", f"DTSTAMP:{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}",
        start, end, f"SUMMARY:{esc(e['title'])}", f"LOCATION:{esc(loc)}",
        f"DESCRIPTION:{esc(e.get('description', ''))}", "END:VEVENT", "END:VCALENDAR", ""])


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def initials(name: str) -> str:
    words = [w for w in name.replace("-", " ").split() if w[0].isalpha()]
    return "".join(w[0] for w in words[:2]).upper() if len(words) > 1 else name[:3]


def has_place(p: dict) -> bool:
    return all(isinstance(p.get(k), (int, float)) for k in ("lat", "lng"))


# ---------------------------------------------------------------- build
def main():
    dioceses, parishes = load_dioceses(), load_parishes()
    today = dt.datetime.now(TZ).date()
    tiso = today.isoformat()

    bad: list = []
    events, loaded = [], load_events(bad)
    for file, why in bad:
        print(f"::warning file={file}::skipped: {why}")
    for p in parishes.values():
        if not has_place(p):
            print(f"::warning file=data/parishes.yml::{p['id']} has no usable lat/lng: listed, but not in the near-me search")
    skipped = len(bad)
    for e in loaded:
        errs = validate_event(e, parishes)
        if not errs and e["diocese"] not in dioceses:
            errs = [f"unknown diocese id '{e['diocese']}'"]
        if errs:
            skipped += 1
            print(f"::warning file={e['_file']}::skipped: {'; '.join(errs)}")
        else:
            events.append(e)
    events.sort(key=lambda e: (e["date"], e.get("time") or "", e["title"]))
    upcoming = [e for e in events if (e.get("end_date") or e["date"]) >= tiso]
    past = [e for e in events if (e.get("end_date") or e["date"]) < tiso]

    if OUT.exists():
        shutil.rmtree(OUT)
    shutil.copytree(ROOT / "site", OUT)

    posters = {e["id"] for e in events if poster_images(e, OUT / "e" / e["id"])}

    # Home
    sname, ring, _ = colour(tiso)
    counts = {d: sum(e["diocese"] == d for e in upcoming) for d in dioceses}
    stories = "".join(
        f'<li><a class="story" href="{BASE}/d/{d}/"><span class="ring" style="--ring:{ring}">'
        f'<span class="dot">{escape(x.get("short") or initials(x["name"]))}</span></span>'
        f'<span class="story-name">{escape(x["name"])}</span>'
        f'<span class="story-count">{counts[d]} coming up</span></a></li>'
        for d, x in sorted(dioceses.items(), key=lambda kv: (-counts[kv[0]], kv[1]["name"])))
    home = f"""
<nav class="stories" aria-label="Dioceses"><ul>{stories}</ul></nav>
<section class="near" aria-labelledby="near-h">
  <h1 id="near-h">What's on near you</h1>
  <div class="controls">
    <button id="locate" type="button">Use my location</button>
    <label>within <select id="radius"><option>5</option><option selected>15</option><option>30</option><option>60</option></select> km</label>
  </div>
  <p id="status" class="status" aria-live="polite"></p>
  <ul id="results" class="grid"></ul>
</section>
<section aria-labelledby="all-h">
  <h2 id="all-h" class="section-title">Coming up everywhere</h2>
  {grid(upcoming[:60], parishes, posters)}
</section>
<script>window.BASE = {json.dumps(BASE)};</script>
<script src="{BASE}/app.js" defer></script>"""
    write(OUT / "index.html", page(SITE_NAME, home, description=f"Parish events across {len(dioceses)} dioceses."))

    # Diocese pages
    for d, x in dioceses.items():
        up = [e for e in upcoming if e["diocese"] == d]
        old = sorted((e for e in past if e["diocese"] == d), key=lambda e: e["date"], reverse=True)
        head = (f'<header class="profile"><span class="ring big" style="--ring:{ring}"><span class="dot">'
                f'{escape(x.get("short") or initials(x["name"]))}</span></span><div><h1>{escape(x["name"])}</h1>'
                f'<p>{len(up)} coming up, {len(old)} past</p></div></header>')
        write(OUT / "d" / d / "index.html", page(x["name"], head + grid(up, parishes, posters)
              + (f'<p class="more"><a href="past/">See past events</a></p>' if old else "")))
        write(OUT / "d" / d / "past" / "index.html", page(f"Past events in {x['name']}",
              f'<header class="profile"><div><h1>Past events</h1><p><a href="../">{escape(x["name"])}</a></p></div></header>'
              + grid(old, parishes, posters)))

    # Event pages
    for e in events:
        p, x = parishes[e["parish"]], dioceses[e["diocese"]]
        out = OUT / "e" / e["id"]
        sname, bg, fg = colour(e["date"], e.get("time"))
        url = f"{SITE_URL}/e/{e['id']}/" if SITE_URL else ""
        if e["id"] in posters:
            orig = next(out.glob("original.*")).name
            hero = (f'<figure class="hero"><a href="{orig}"><img src="poster.jpg" alt="Poster: {escape(e["title"])}"></a>'
                    f'<figcaption><a href="{orig}">Open the original poster</a></figcaption></figure>')
        else:
            hero = (f'<figure class="hero"><div class="textcard big" style="--bg:{bg};--fg:{fg}">'
                    f'<span class="tc-title">{escape(e["title"])}</span><span class="tc-season">{sname}</span></div></figure>')
        rows = [("When", when(e)), ("Parish", f"{p['name']}, {p.get('place', '')}"),
                ("Where", e.get("venue")), ("Contact", e.get("contact"))]
        dl = "".join(f"<dt>{k}</dt><dd>{escape(v)}</dd>" for k, v in rows if v)
        desc = "".join(f"<p>{escape(para)}</p>" for para in e.get("description", "").split("\n\n") if para.strip())
        spot = f"{p['lat']},{p['lng']}" if has_place(p) else quote(f"{p['name']} Catholic Church {p.get('place', '')}")
        maps = f"https://www.google.com/maps/search/?api=1&amp;query={spot}"
        share_text = f"{e['title']}, {when(e)}, {p['name']} {p.get('place', '')}" + (f" {url}" if url else "")
        body = (f'<article class="event">{hero}<div class="details">'
                f'<p class="crumb"><a href="{BASE}/d/{e["diocese"]}/">{escape(x["name"])}</a></p>'
                f"<h1>{escape(e['title'])}</h1><dl>{dl}</dl>{desc}"
                f'<div class="actions"><a class="btn" href="event.ics">Add to calendar</a>'
                f'<a class="btn" href="{maps}">Map</a>'
                f'<a class="btn wa" href="https://wa.me/?text={quote(share_text)}">Share on WhatsApp</a></div>'
                f"</div></article>")
        image = f"{url}poster.jpg" if url and e["id"] in posters else ""
        write(out / "index.html", page(e["title"], body, description=f"{when(e)}, {p['name']} {p.get('place', '')}",
                                       image=image))
        write(out / "event.ics", ics(e, p))

    # Data for the near-me search: only what a card needs.
    data = []
    for e in upcoming:
        p = parishes[e["parish"]]
        if not has_place(p):
            continue
        sname, bg, fg = colour(e["date"], e.get("time"))
        data.append({"id": e["id"], "t": e["title"], "d": e["date"], "tm": e.get("time", ""),
                     "p": f"{p['name']}, {p.get('place', '')}", "lat": p["lat"], "lng": p["lng"],
                     "img": e["id"] in posters, "s": sname, "bg": bg, "fg": fg})
    write(OUT / "events.json", json.dumps(data, separators=(",", ":"), ensure_ascii=False))
    (OUT / ".nojekyll").touch()

    print(f"Built {len(upcoming)} upcoming, {len(past)} past, {len(posters)} posters, {skipped} skipped → {OUT}")


if __name__ == "__main__":
    main()

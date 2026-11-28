"""Build the static site into _site/.

Pages:
  /                      all dioceses + "near me" search (uses events.json)
  /d/<diocese>/          upcoming events in a diocese
  /d/<diocese>/past/     past events archive
  /e/<event-id>/         one event, with an .ics calendar file
  /events.json           upcoming events for the near-me search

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

sys.path.insert(0, os.path.dirname(__file__))
from common import ROOT, TZ, load_dioceses, load_events, load_parishes, validate_event  # noqa: E402

OUT = ROOT / "_site"
SITE_NAME = os.environ.get("SITE_NAME", "Parish Events")
BASE = os.environ.get("BASE_PATH", "").rstrip("/")  # e.g. "/parish-events" on a github.io project URL


def page(title: str, body: str, depth_title: str = "") -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}{' · ' + escape(SITE_NAME) if title != SITE_NAME else ''}</title>
<link rel="stylesheet" href="{BASE}/style.css">
</head><body>
<header><a class="brand" href="{BASE}/">{escape(SITE_NAME)}</a></header>
<main>{body}</main>
<footer>Updated {dt.datetime.now(TZ):%d %b %Y, %H:%M}. To list an event, email the details to the events inbox.</footer>
</body></html>"""


def nice_date(iso: str) -> str:
    return dt.date.fromisoformat(iso).strftime("%a %d %b %Y").replace(" 0", " ")


def when(e: dict) -> str:
    s = nice_date(e["date"])
    if e.get("end_date") and e["end_date"] != e["date"]:
        s += f" – {nice_date(e['end_date'])}"
    if e.get("time"):
        s += f", {e['time']}" + (f"–{e['end_time']}" if e.get("end_time") else "")
    return s


def event_li(e: dict, parishes: dict) -> str:
    p = parishes[e["parish"]]
    t = f'<span class="time">{e["time"]}</span> ' if e.get("time") else ""
    return (f'<li><a href="{BASE}/e/{e["id"]}/">{t}<strong>{escape(e["title"])}</strong></a>'
            f'<span class="where">{escape(p["name"])}, {escape(p.get("place", ""))}</span></li>')


def event_list(events: list[dict], parishes: dict, newest_first=False) -> str:
    if not events:
        return '<p class="empty">No events listed.</p>'
    out = []
    for month, in_month in groupby(events, key=lambda e: e["date"][:7]):
        out.append(f"<h2>{dt.date.fromisoformat(month + '-01'):%B %Y}</h2>")
        for day, on_day in groupby(in_month, key=lambda e: e["date"]):
            out.append(f'<h3>{nice_date(day)}</h3><ul class="events">'
                       + "".join(event_li(e, parishes) for e in on_day) + "</ul>")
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


def main():
    dioceses, parishes = load_dioceses(), load_parishes()
    today = dt.datetime.now(TZ).date().isoformat()

    events, skipped = [], 0
    for e in load_events():
        errs = validate_event(e, parishes)
        if errs:
            skipped += 1
            print(f"::warning file={e['_file']}::skipped: {'; '.join(errs)}")
        else:
            events.append(e)
    events.sort(key=lambda e: (e["date"], e.get("time") or "", e["title"]))
    upcoming = [e for e in events if (e.get("end_date") or e["date"]) >= today]
    past = [e for e in events if (e.get("end_date") or e["date"]) < today]

    if OUT.exists():
        shutil.rmtree(OUT)
    shutil.copytree(ROOT / "site", OUT)

    # Home
    counts = {d: sum(e["diocese"] == d for e in upcoming) for d in dioceses}
    links = "".join(f'<li><a href="{BASE}/d/{d}/">{escape(x["name"])}</a> <span class="count">{counts[d]}</span></li>'
                    for d, x in sorted(dioceses.items(), key=lambda kv: kv[1]["name"]))
    home = f"""
<section class="near">
  <h1>Events near you</h1>
  <div class="controls">
    <button id="locate" type="button">Use my location</button>
    <label>within <select id="radius"><option>5</option><option selected>15</option><option>30</option><option>60</option></select> km</label>
  </div>
  <p id="status" class="status" aria-live="polite"></p>
  <div id="results"></div>
</section>
<section><h2>Browse by diocese</h2><ul class="dioceses">{links}</ul></section>
<script>window.BASE = {json.dumps(BASE)};</script>
<script src="{BASE}/app.js" defer></script>"""
    write(OUT / "index.html", page(SITE_NAME, home))

    # Diocese pages
    for d, x in dioceses.items():
        up = [e for e in upcoming if e["diocese"] == d]
        old = sorted((e for e in past if e["diocese"] == d), key=lambda e: e["date"], reverse=True)
        write(OUT / "d" / d / "index.html", page(x["name"], f"<h1>{escape(x['name'])}</h1>"
              + event_list(up, parishes) + f'<p class="more"><a href="past/">Past events ({len(old)})</a></p>'))
        write(OUT / "d" / d / "past" / "index.html", page(f"Past events · {x['name']}",
              f"<h1>Past events · {escape(x['name'])}</h1>" + event_list(old, parishes)))

    # Event pages
    for e in events:
        p, x = parishes[e["parish"]], dioceses[e["diocese"]]
        rows = [("When", when(e)), ("Parish", f"{p['name']}, {p.get('place', '')}"),
                ("Venue", e.get("venue")), ("Contact", e.get("contact"))]
        dl = "".join(f"<dt>{k}</dt><dd>{escape(v)}</dd>" for k, v in rows if v)
        desc = "".join(f"<p>{escape(para)}</p>" for para in e.get("description", "").split("\n\n") if para.strip())
        maps = f"https://www.google.com/maps/search/?api=1&query={p['lat']},{p['lng']}"
        body = (f'<p class="crumb"><a href="{BASE}/d/{e["diocese"]}/">{escape(x["name"])}</a></p>'
                f"<h1>{escape(e['title'])}</h1><dl>{dl}</dl>{desc}"
                f'<p class="actions"><a href="event.ics">Add to calendar</a> · <a href="{maps}">Map</a></p>')
        poster = ROOT / Path(e["_file"]).parent / str(e.get("poster", ""))
        if e.get("poster") and poster.is_file():
            (OUT / "e" / e["id"]).mkdir(parents=True, exist_ok=True)
            shutil.copy(poster, OUT / "e" / e["id"] / "poster.jpg")
            body += f'<p><img class="poster" src="poster.jpg" alt="Poster for {escape(e["title"])}"></p>'
        write(OUT / "e" / e["id"] / "index.html", page(e["title"], body))
        write(OUT / "e" / e["id"] / "event.ics", ics(e, p))

    # Data for the near-me search: only what the list needs.
    data = [{"id": e["id"], "t": e["title"], "d": e["date"], "tm": e.get("time", ""),
             "p": f"{parishes[e['parish']]['name']}, {parishes[e['parish']].get('place', '')}",
             "lat": parishes[e["parish"]]["lat"], "lng": parishes[e["parish"]]["lng"]} for e in upcoming]
    write(OUT / "events.json", json.dumps(data, separators=(",", ":"), ensure_ascii=False))
    (OUT / ".nojekyll").touch()

    print(f"Built {len(upcoming)} upcoming, {len(past)} past, {skipped} skipped → {OUT}")


if __name__ == "__main__":
    main()

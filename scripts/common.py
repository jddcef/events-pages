"""Shared helpers: data loading, submission parsing and event validation.

Only the standard library and PyYAML are used, so this runs unchanged on a
GitHub Actions runner after `pip install pyyaml`.
"""
from __future__ import annotations

import datetime as dt
import re
import string
import unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
EVENTS = ROOT / "events"
TZ = ZoneInfo("Africa/Johannesburg")

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

# Email field names people are likely to use, mapped to our keys.
FIELD_ALIASES = {
    "title": "title", "event": "title", "event name": "title", "name": "title",
    "parish": "parish", "church": "parish",
    "diocese": "diocese",
    "date": "date", "start date": "date",
    "time": "time", "start": "time", "start time": "time",
    "end": "end_time", "end time": "end_time", "finish": "end_time", "until": "end_time",
    "end date": "end_date",
    "venue": "venue", "location": "venue", "where": "venue",
    "contact": "contact", "enquiries": "contact", "inquiries": "contact",
    "description": "description", "details": "description", "info": "description",
}
REQUIRED = ["title", "parish", "date"]


# ---------------------------------------------------------------- data
def load_yaml(path: Path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or []


def load_dioceses() -> dict:
    return {d["id"]: d for d in load_yaml(DATA / "dioceses.yml")}


def load_parishes() -> dict:
    return {p["id"]: p for p in load_yaml(DATA / "parishes.yml")}


def norm(s: str) -> str:
    """Loose form of a name for matching: 'St. Mary's, Rondebosch' -> 'st marys rondebosch'."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"\s+", " ", s.lower()).replace("saint ", "st ")
    s = re.sub(r"[^a-z0-9 ]+", "", s.replace(",", " ").replace("-", " "))
    return re.sub(r"\s+", " ", s).strip()


def slugify(s: str, maxlen: int = 50) -> str:
    return norm(s).replace(" ", "-")[:maxlen].strip("-") or "event"


def match_parish(text: str, parishes: dict):
    """Return the parish dict whose name (+ place) best matches the text, or None."""
    t = norm(text)
    if not t:
        return None
    best, best_score = None, 0
    for p in parishes.values():
        name, place = norm(p["name"]), norm(p.get("place", ""))
        candidates = {norm(p["id"].replace("-", " ")), f"{name} {place}".strip(), f"{place} {name}".strip()}
        candidates |= {norm(a) for a in p.get("aliases", [])}
        if t in candidates:
            return p
        # Partial: name and place both mentioned, in any order.
        score = (name in t) * 2 + (bool(place) and place in t)
        if score > best_score:
            best, best_score = p, score
    return best if best_score >= 3 else None


# ---------------------------------------------------------------- parsing
def parse_date(s: str, today: dt.date | None = None) -> dt.date | None:
    today = today or dt.datetime.now(TZ).date()
    s = s.strip().lower()
    s = re.sub(r"^(mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+", "", s)  # drop weekday
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", s)
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        pass
    m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", s)  # day-first, as used in SA
    if m:
        d, mo, y = map(int, m.groups())
        y = y + 2000 if y < 100 else y
        try:
            return dt.date(y, mo, d)
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})\s+([a-z]+)\.?,?(?:\s+(\d{4}))?", s) or \
        re.fullmatch(r"([a-z]+)\.?\s+(\d{1,2}),?(?:\s+(\d{4}))?", s)
    if m:
        a, b, y = m.groups()
        day, mon = (a, b) if a.isdigit() else (b, a)
        mo = MONTHS.get(mon[:3])
        if not mo:
            return None
        try:
            if y:
                return dt.date(int(y), mo, int(day))
            d = dt.date(today.year, mo, int(day))  # no year: next occurrence
            return d if d >= today else dt.date(today.year + 1, mo, int(day))
        except ValueError:
            return None
    return None


_TO = r"\s*(?:-|–|—|\bto\b|\buntil\b|\btill\b)\s*"
_AND = r"\s*(?:&|\+|\band\b)\s*"


def parse_when(s: str) -> dict:
    """Read a typed date that may be a range or carry a time.

    '13-15 December 2026' -> date + end_date; '13 December 2026 at 18h30' -> date + time.
    Returns ISO 'date' (and 'end_date', 'time', 'end_time'), or {} if unclear.
    """
    s = re.sub(r"\s+", " ", s).strip(" .,")
    d = parse_date(s)
    if d:
        return {"date": d.isoformat()}
    # A time after the date: split it off and read both halves.
    m = re.fullmatch(rf"(.+?)(?:\s*,\s*|\s+at\s+|\s*@\s*|\s+from\s+|\s+)({_T}(?:{_TO}(?:{_T}))?)", s, re.I)
    if m:
        first, times = parse_when(m.group(1)), parse_times(m.group(2))
        if first and times and "time" not in first:
            return first | times
    # A range. '13 & 20 December' means two separate dates, so '&' only counts for neighbouring days.
    for sep, joined in ((_TO, True), (_AND, False)):
        for m in re.finditer(sep, s, re.I):
            a, b = s[:m.start()].strip(" ,"), s[m.end():].strip(" ,")
            end = parse_date(b)
            if not end:
                continue
            a = re.sub(r"^from\s+", "", a, flags=re.I)
            a = re.sub(r"^(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+(?=\d)", "", a, flags=re.I)
            try:
                if re.fullmatch(r"\d{1,2}(?:st|nd|rd|th)?", a, re.I):  # '13' of '13-15 December'
                    start = end.replace(day=int(re.match(r"\d+", a).group()))
                elif re.search(r"\b\d{4}\b|\d[/.-]\d+[/.-]\d", a):
                    start = parse_date(a)
                else:  # '30 January' of '30 January - 2 February 2027': same year as the end
                    start = parse_date(f"{a} {end.year}")
                    if start and start > end:
                        start = parse_date(f"{a} {end.year - 1}")
            except ValueError:
                continue
            if not start or start >= end or (not joined and (end - start).days != 1):
                continue
            return {"date": start.isoformat(), "end_date": end.isoformat()}
    return {}


def parse_times(s: str) -> dict:
    """'18h30', '18h30 - 20h00', '6-8pm', '18h30 for 19h00' -> {'time', 'end_time'}; {} if unclear."""
    s = re.sub(r"^(?:from|at)\s+", "", s.strip(), flags=re.I).strip(" .,")
    t = parse_time(s)
    if t:
        return {"time": t}
    m = re.fullmatch(r"(.+?)\s+for\s+(.+)", s, re.I)  # arrive 18h30 for a 19h00 start
    if m and parse_time(m.group(1)) and parse_time(m.group(2)):
        return {"time": parse_time(m.group(1))}
    m = re.fullmatch(rf"(.+?){_TO}(.+)", s, re.I)
    if m:
        a, b = m.group(1), m.group(2)
        end, start = parse_time(b), parse_time(a)
        ap = re.search(r"([ap])\.?\s?m\.?$", b.strip(), re.I)
        if end and not start and ap and re.fullmatch(r"\d{1,2}([:.h]\d{2})?", a.strip()):  # '6-8pm', '11-1pm'
            half = ap.group(1).lower()
            start = parse_time(a + half + "m")
            if start and start >= end:
                start = parse_time(a + ("a" if half == "p" else "p") + "m")
        if start and end and start != end:
            return {"time": start, "end_time": end}
    return {}


def parse_time(s: str) -> str | None:
    s = re.sub(r"([ap])\.?\s?m\.?$", r"\1m", s.strip().lower())  # 'p.m.' -> 'pm'
    s = s.replace(" ", "").replace(".", ":")
    if s in ("noon", "midday", "12noon"):
        return "12:00"
    if re.fullmatch(r"\d{1,2}h", s):  # 18h
        s += "00"
    m = re.fullmatch(r"(\d{1,2})(?:[:h](\d{2}))?(am|pm)?", s)  # 18:00, 18h00, 6pm, 6:30pm
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if not ap and m.group(2) is None:
        return None  # a bare "6" is too ambiguous
    return f"{h:02d}:{mi:02d}" if h < 24 and mi < 60 else None


def strip_reply(text: str) -> str:
    """Drop quoted replies and signatures from an email body."""
    out = []
    for line in text.splitlines():
        if line.strip() == "--" or line.startswith("-- ") or re.match(r"^On .+wrote:\s*$", line):
            break
        if line.lstrip().startswith(">"):
            continue
        out.append(line)
    return "\n".join(out)


_FWD = re.compile(r"^[\s>*_-]*(?:begin forwarded message|-*\s*forwarded message|-*\s*original message)\b.*$", re.I)
_HDR = re.compile(r"^[\s>*]*(from|sent|date|subject|to|cc|bcc|reply-to|van|datum|onderwerp|aan)\s*\*?\s*:", re.I)
FORWARD_LINE = "---------- forwarded ----------"


def drop_forward_headers(text: str) -> str:
    """Remove the 'From / Date / Subject / To' lines mail apps add above a forwarded email.

    Its 'Date:' is when that email was sent, not when the event is. The
    forwarded text itself is kept, under a plain divider line.
    """
    lines, out, i = text.splitlines(), [], 0
    while i < len(lines):
        if _FWD.match(lines[i]):
            out.append(FORWARD_LINE)
            i += 1
            continue
        m = _HDR.match(lines[i])
        if m and m.group(1).lower() in ("from", "van"):
            j, names = i, set()
            while j < len(lines) and j < i + 14:  # headers may wrap or have a blank line between them
                h = _HDR.match(lines[j])
                if h:
                    names.add(h.group(1).lower())
                elif not lines[j].strip() and not any(_HDR.match(x) for x in lines[j:j + 2]):
                    break
                j += 1
            if len(names) >= 3 and names & {"sent", "subject", "onderwerp"}:
                if out[-1:] != [FORWARD_LINE]:
                    out.append(FORWARD_LINE)
                i = j
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


_MON = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DAY = r"(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+)?"
DATE_RE = re.compile(
    rf"\b{_DAY}(?:\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MON}(?:,?\s+\d{{4}})?"
    rf"|{_MON}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?"
    r"|\d{4}-\d{2}-\d{2}|\d{1,2}[/.]\d{1,2}[/.]\d{2,4})\b", re.I)
RANGE_RE = re.compile(
    rf"\b{_DAY}\d{{1,2}}(?:st|nd|rd|th)?(?:\s+{_MON}(?:,?\s+\d{{4}})?)?\s*(?:-|–|—|to|until|till|&|and)\s*"
    rf"{_DAY}\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MON}(?:,?\s+\d{{4}})?\b", re.I)
_T = r"(?:\d{1,2}(?:[:h.]\d{2})?\s*(?:am|pm)|\d{1,2}[:h]\d{2})"
TIME_RE = re.compile(rf"\b({_T})(?:\s*(?:-|–|—|to|until|till)\s*({_T}))?", re.I)
GENERIC_SUBJECTS = re.compile(r"^(event|events|submission|event submission|new event|poster|flyer|"
                              r"see attached|attached|fwd?|for the website|please list|listing)\W*$", re.I)


def find_parish_in_text(text: str, parishes: dict):
    """A parish named anywhere in free text (e.g. a poster), or None."""
    t, hits = norm(text), []
    for p in parishes.values():
        name, place = norm(p["name"]), norm(p.get("place", ""))
        if re.search(rf"\b{re.escape(name)}\b", t):
            hits.append((2 + (bool(place) and bool(re.search(rf"\b{re.escape(place)}\b", t))), p))
    if not hits:
        return None
    hits.sort(key=lambda h: -h[0])
    if len(hits) > 1 and hits[0][0] == hits[1][0]:
        return None  # two parishes fit equally: don't guess
    return hits[0][1]


def extract_free_text(text: str, lines: list[tuple[str, float]], parishes: dict) -> dict:
    """Best-effort fields from unlabelled text such as an OCR'd poster."""
    found = {}
    flat = re.sub(r"\s+", " ", text)
    for m in [*RANGE_RE.finditer(flat), *DATE_RE.finditer(flat)]:  # '13-15 December' before '15 December'
        w = parse_when(m.group(0))
        if w:
            found.update(w)
            break
    no_dates = DATE_RE.sub(" ", RANGE_RE.sub(" ", flat))
    m = TIME_RE.search(no_dates)
    if m:
        found["time"] = m.group(1)
        if m.group(2):
            found["end_time"] = m.group(2)
    p = find_parish_in_text(text, parishes)
    if p:
        found["_parish_id"] = p["id"]

    def is_title_like(s: str) -> bool:
        if len(s) < 3 or not re.search(r"[A-Za-z]{3}", s):
            return False
        if DATE_RE.search(s) or TIME_RE.search(s) or re.search(r"https?://|www\.|@|\d{3}\s?\d{3}\s?\d{4}", s):
            return False
        return not (p and norm(p["name"]) in norm(s))

    cands = [(s, h) for s, h in lines if is_title_like(s)]
    if cands:
        big = max(h for _, h in cands)
        i = next(i for i, (_, h) in enumerate(cands) if h == big) if big else 0
        title = cands[i][0]
        if i + 1 < len(cands) and big and cands[i + 1][1] >= 0.8 * big and len(title) + len(cands[i + 1][0]) < 70:
            title += " " + cands[i + 1][0]  # a title split over two big lines
        if title.isupper():
            title = string.capwords(title.lower())
        found["title"] = title.strip(" -–:")
    return found


def parse_submission(body: str, parishes: dict, subject: str = "", extracts=(), default_parish: str | None = None,
                     ai_fields: dict | None = None):
    """Parse a submission into (event, problems).

    Labelled fields in the email ('Title: …') win; then an AI reading
    (`ai_fields`, raw strings); then simple rules over text read from posters
    or PDFs (`extracts`: objects with .text and .lines); a known sender's own
    parish is the last fallback for the parish.
    `problems` lists human-readable issues; empty means it looks complete.
    """
    fields, current = {}, None
    for line in drop_forward_headers(strip_reply(body)).splitlines():
        if line == FORWARD_LINE:
            current = None
            continue
        m = re.match(r"^\s*\*{0,2}([A-Za-z ]{2,20}?)\*{0,2}\s*:\s*(.*)$", line)
        key = FIELD_ALIASES.get(m.group(1).strip().lower()) if m else None
        if key and fields.get(key):
            current = None  # already given: the first mention wins (e.g. over a forwarded copy below it)
        elif key:
            current = key
            fields[key] = m.group(2).strip()
        elif current == "description":
            fields["description"] += "\n" + line  # description may run over several lines
    if "description" in fields:
        fields["description"] = fields["description"].strip()
    # A typed date or time may be a range ('13-15 December', '18h30 - 20h00'): split it up.
    for k, read in (("date", parse_when), ("time", parse_times)):
        for k2, v in (read(fields[k]) if fields.get(k) else {}).items():
            if k2 == k or not fields.get(k2):
                fields[k2] = v
    typed_date, typed_time = fields.get("date"), fields.get("time")
    for k, v in (ai_fields or {}).items():
        if (k == "end_date" and typed_date) or (k == "end_time" and typed_time):
            continue  # don't mix a guessed end with a typed start
        if k == "parish" and not match_parish(v, parishes):
            continue  # an unrecognised parish from the AI: let the rules or the sender decide
        if k == "title" and v.isupper():
            v = string.capwords(v.lower())
        fields.setdefault(k, v)
    for ex in extracts:  # posters / PDFs fill the gaps
        had = {k for k in ("date", "time") if fields.get(k)}
        for k, v in extract_free_text(ex.text, ex.lines, parishes).items():
            if not (k.startswith("end_") and k[4:] in had):  # an end only counts with its own start
                fields.setdefault(k, v)
    if not fields.get("title") and subject:
        t = re.sub(r"^((re|fwd?|fw)\s*:\s*)+", "", subject, flags=re.I)
        t = re.sub(r"^(event( submission)?|new event)\s*[:\-]\s*", "", t, flags=re.I).strip()
        if t and not GENERIC_SUBJECTS.match(t):
            fields["title"] = t
    if not fields.get("parish") and not fields.get("_parish_id") and default_parish:
        fields["_parish_id"] = default_parish

    problems, event = [], {}
    for k in REQUIRED:
        if not fields.get(k) and not (k == "parish" and fields.get("_parish_id")):
            problems.append(f"Missing **{k}**")

    event["title"] = fields.get("title", "").strip()[:120]

    if not fields.get("parish") and fields.get("_parish_id") in parishes:
        p = parishes[fields["_parish_id"]]
        event["parish"], event["diocese"] = p["id"], p["diocese"]
    elif fields.get("parish"):
        p = match_parish(fields["parish"], parishes)
        if p:
            event["parish"], event["diocese"] = p["id"], p["diocese"]
        else:
            event["parish"] = ""
            problems.append(f"Parish not recognised: '{fields['parish']}' (add it to data/parishes.yml or fix the name)")

    if fields.get("date"):
        d = parse_date(fields["date"])
        if d:
            event["date"] = d.isoformat()
        else:
            problems.append(f"Could not read the date: '{fields['date']}'")
    if fields.get("end_date"):
        d = parse_date(fields["end_date"])
        if d:
            event["end_date"] = d.isoformat()
        else:
            problems.append(f"Could not read the end date: '{fields['end_date']}'")

    for k in ("time", "end_time"):
        if fields.get(k):
            t = parse_time(fields[k])
            if t:
                event[k] = t
            else:
                problems.append(f"Could not read {k.replace('_', ' ')}: '{fields[k]}'")

    for k in ("venue", "contact", "description"):
        if fields.get(k):
            event[k] = fields[k][:2000]

    problems += [p for p in validate_event(event, parishes, new=True) if p not in problems and "required" not in p]
    return event, problems


# ---------------------------------------------------------------- validation
def validate_event(e: dict, parishes: dict, new: bool = False) -> list[str]:
    """Check an event. `new=True` also rejects dates already past (for submissions)."""
    errs = []
    for k in REQUIRED:
        if not e.get(k):
            errs.append(f"{k} is required")
    if e.get("parish") and e["parish"] not in parishes:
        errs.append(f"unknown parish id '{e['parish']}'")
    elif e.get("parish") and not e.get("diocese"):
        errs.append("diocese is required")
    elif e.get("parish") and e["diocese"] != parishes[e["parish"]]["diocese"]:
        errs.append("diocese does not match the parish")
    for k in ("date", "end_date"):
        if e.get(k):
            try:
                dt.date.fromisoformat(str(e[k]))
            except ValueError:
                errs.append(f"{k} must be YYYY-MM-DD")
    for k in ("time", "end_time"):
        if e.get(k) and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(e[k])):
            errs.append(f"{k} must be HH:MM")
    if e.get("end_date") and e.get("date") and str(e["end_date"]) < str(e["date"]):
        errs.append("end date is before the start date")
    if new and e.get("date"):
        try:
            if dt.date.fromisoformat(str(e.get("end_date") or e["date"])) < dt.datetime.now(TZ).date():
                errs.append("the date is in the past")
        except ValueError:
            pass
    return errs


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper, s):
    style = "|" if "\n" in s else None  # multi-line text as an easy-to-edit block
    return dumper.represent_scalar("tag:yaml.org,2002:str", s, style=style)


_Dumper.add_representer(str, _str)


def dump_event(e: dict) -> str:
    return yaml.dump(e, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)


def event_path(e: dict, key: str = "") -> Path:
    """Where an event's file goes. `key` (from the email) keeps two events with the same name and date apart."""
    name = f"{e.get('date') or 'undated'}-{slugify(e.get('parish') or 'unknown', 30)}-{slugify(e.get('title') or 'event')}"
    return EVENTS / (e.get("diocese") or "_unsorted") / (name + (f"-{key[:6]}" if key else "") + ".yml")


def load_event(f: Path) -> dict:
    """Read one event file. Raises ValueError (or a YAML error) if it isn't usable."""
    e = load_yaml(f)
    if not isinstance(e, dict):
        raise ValueError("empty, or not a list of 'name: value' lines")
    for k in ("date", "end_date"):  # YAML turns bare dates into date objects
        if isinstance(e.get(k), dt.datetime):
            e[k] = e[k].date()
        if isinstance(e.get(k), dt.date):
            e[k] = e[k].isoformat()
    for k in ("time", "end_time"):  # an unquoted 10:00 is read by YAML as 600 minutes
        if isinstance(e.get(k), int):
            e[k] = f"{e[k] // 60:02d}:{e[k] % 60:02d}"
    for k, v in list(e.items()):  # a title such as 2027 is a number to YAML
        if v is None:
            del e[k]
        elif not isinstance(v, str):
            e[k] = str(v)
    e["_file"] = f.relative_to(ROOT).as_posix()
    e["id"] = f.stem
    return e


def load_events(bad: list | None = None) -> list[dict]:
    """All events. Files that can't be read are left out and added to `bad` as (file, reason)."""
    events = []
    for f in sorted(EVENTS.rglob("*.yml")):
        try:
            events.append(load_event(f))
        except Exception as exc:  # one broken file must not stop the site
            if bad is not None:
                bad.append((f.relative_to(ROOT).as_posix(), " ".join(str(exc).split())[:200]))
    return events

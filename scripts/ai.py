"""Ask an AI model (via OpenRouter) to pick the event details out of a submission.

Used when the email doesn't use the 'Title: …' template, or has a poster/PDF.
Labelled fields in the email still win; this fills the gaps; the simple
rules in common.py fill whatever is still missing. Any failure (no key,
rate limit, bad answer) just means the rules do all the work.

  OPENROUTER_API_KEY   required to use it
  AI_MODELS            comma-separated, tried in order
                       (default: nvidia/nemotron-nano-12b-v2-vl:free, then openrouter/free twice)

The instructions live in prompts/extract-event.md so that another version of
this pipeline (PHP, WordPress) can use the same prompt.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import urllib.request
from pathlib import Path

URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODELS = "nvidia/nemotron-nano-12b-v2-vl:free,openrouter/free,openrouter/free"  # the free router picks a different model each try
PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "extract-event.md"
KEYS = ("title", "date", "end_date", "time", "end_time", "parish", "venue", "contact", "description")


def enabled() -> bool:
    return bool(os.environ.get("OPENROUTER_API_KEY") or os.environ.get("AI_STUB"))


def _first_json(text: str) -> dict | None:
    text = re.sub(r"(?s)<think>.*?</think>", "", text)
    for m in re.finditer(r"\{", text):
        depth = 0
        for j in range(m.start(), len(text)):
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            if depth == 0:
                try:
                    obj = json.loads(text[m.start():j + 1])
                    return obj if isinstance(obj, dict) else None
                except json.JSONDecodeError:
                    break
    return None


PLACEHOLDER = re.compile(r"YYYY|HH:MM|else null|exactly as in|short event name|one or two plain", re.I)


def clean(obj: dict, today: dt.date) -> dict:
    """Keep only answers that look real: no copied instructions, dates and times that parse."""
    from common import parse_date, parse_time
    out = {}
    for k in KEYS:
        v = obj.get(k)
        if v in (None, "", "null") or PLACEHOLDER.search(str(v)):
            continue
        v = str(v).strip()
        if k in ("date", "end_date"):
            d = parse_date(v, today)
            if not d:
                continue
            v = d.isoformat()
        if k in ("time", "end_time"):
            v = parse_time(v) or ""
            if not v:
                continue
        out[k] = v
    return out


def extract(subject: str, body: str, extracts, parishes: dict, today: dt.date) -> tuple[dict, str]:
    """Returns (fields as raw strings, note for the PR)."""
    from common import drop_forward_headers
    body = drop_forward_headers(body)
    if os.environ.get("AI_STUB"):  # tests: canned answers, keyed by email subject
        canned = json.load(open(os.environ["AI_STUB"])).get(subject, {})
        return clean(canned, today), "AI: stub"
    if not os.environ.get("OPENROUTER_API_KEY"):
        return {}, ""
    plist = "\n".join(f"- {p['name']}, {p.get('place', '')}" for p in parishes.values())
    parts = [f"Email subject: {subject}", f"Email text:\n{body.strip()[:4000] or '(empty)'}"]
    for i, ex in enumerate(extracts, 1):
        if ex.text:
            parts.append(f"Text read from attachment {i}:\n{ex.text[:4000]}")
    prompt = (PROMPT.read_text(encoding="utf-8").replace("{today}", today.strftime("%A %d %B %Y"))
              .replace("{parishes}", plist).replace("{submission}", "\n\n".join(parts)))
    content = [{"type": "text", "text": prompt}]
    poster = next((ex.poster_jpeg for ex in extracts if ex.poster_jpeg), None)
    if poster:
        content.append({"type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(poster).decode()}})

    errors = []
    for model in [m.strip() for m in os.environ.get("AI_MODELS", DEFAULT_MODELS).split(",") if m.strip()]:
        req = urllib.request.Request(URL, data=json.dumps({
            "model": model, "temperature": 0, "max_tokens": 4000,
            "messages": [{"role": "user", "content": content}],
        }).encode(), headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}",
                              "Content-Type": "application/json",
                              "X-Title": "Parish Events"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.load(r)
            msg = data["choices"][0]["message"]
            obj = _first_json(msg.get("content") or "") or _first_json(msg.get("reasoning") or "")
            if obj is None:
                errors.append(f"{model}: no JSON in answer")
                continue
            fields = clean(obj, today)
            if not (fields.get("title") or fields.get("date")):
                errors.append(f"{data.get('model', model)}: unusable answer")
                continue
            note = f"AI: read by `{data.get('model', model)}`"
            return fields, note + (f" (after: {'; '.join(errors)})" if errors else "")
        except Exception as exc:  # try the next model
            errors.append(f"{model}: {str(exc)[:120]}")
    return {}, "AI: no answer (" + "; ".join(errors) + ")"

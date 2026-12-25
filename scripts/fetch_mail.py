"""Read the submissions mailbox and move each email along.

New submission (body text, poster image or PDF):
  - listed parish address + passes the sender check + nothing missing
        → pull request + preview emailed to the sender: "reply YES to publish"
  - anyone else                → pull request + preview emailed to that diocese's admins
  - details missing / unclear  → pull request marked needs-fixing (+ email to a verified sender)
  - not an event at all        → an issue, no email (never auto-reply to strangers)

Replies (matched by the [ref:…] code in the subject, sender check required):
  YES             from the submitter      → publish
  APPROVE         from a diocese admin    → publish
  APPROVE TRUST   from a diocese admin    → publish + let that sender self-publish from now on
  REJECT          from a diocese admin    → close it
  CANCEL          submitter or admin      → close it, or take it off the site if published

This repository may be public, so nothing written to it (pull requests, issues,
comments) or to the run log says who sent an email or quotes it. A submission's pull
request holds the event details read from it, plus a fingerprint used to find the
email again in the mailbox when somebody replies.

Every email is marked read only once it has been dealt with, so a failed run
retries next time. Settings are environment variables (repository secrets):
see README.md, mailer.py and ocr.py.
"""
from __future__ import annotations

import email
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from email import policy
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import ai  # noqa: E402
import mailer  # noqa: E402
import ocr  # noqa: E402
from common import (DATE_RE, ROOT, TIME_RE, dump_event, event_path, load_dioceses, load_event,  # noqa: E402
                    load_parishes, parse_submission, strip_reply)

GH = os.environ.get("GH_BIN", "gh")
DRY = os.environ.get("DRY_RUN") == "1"
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
ADDRESS_RE = re.compile(r"[^\s@<>()\[\]{}'\"`,;:]+@[^\s@<>()\[\]{}'\"`,;:]+")
REF_RE = re.compile(r"\[ref:([0-9a-f]{10})\]")
CMD_RE = re.compile(r"^(YES|CANCEL|REJECT|APPROVE(?:\s*(?:\+|AND)?\s*TRUST)?)\b")
LABELS = {"submission": "0e8a16", "awaiting-confirmation": "fbca04", "awaiting-approval": "1d76db",
          "needs-fixing": "d93f0b", "needs-attention": "b60205", "removal": "5319e7"}
MARK = "<!-- events-bot:"

# A reply publishes only if it says nothing but yes. These words don't change that.
POLITE = set("yes approve approved and trust please pls thanks thank you u so very much many kindly publish post it its "
             "it's that that's this the event is looks look good great perfect fine lovely wonderful all ok okay go "
             "ahead confirm confirmed i we amen again sir father fr".split())
GREETING = re.compile(r"^(hi|hello|hey|dear|good (morning|afternoon|evening|day)|morning|greetings)\b[^.?!:]{0,40}$", re.I)
SIGN_OFF = re.compile(r"^(--|__|sent from|get outlook|(kind |warm |best |many )*(regards|wishes|thanks)|thank you|"
                      r"yours|sincerely|blessings|god bless|in christ|peace|cheers)", re.I)
QUOTE_START = re.compile(r"^\W*(on\b.*\d.*|op\b.*\d.*|from:.*|van:.*|sent:.*|-+ ?original message.*|"
                         r"thanks for sending your event.*|a new event was submitted.*)$", re.I)
CHANGES = re.compile(r"\b(but|chang\w+|wrong|incorrect|correct\w*|should|instead|however|except|mistake|error|"
                     r"update|rather|not|actually|typo|fix|replace|remove|add|move[d]?|delete|wait|don'?t|isn'?t)\b", re.I)


# ---------------------------------------------------------------- helpers
def sh(*cmd, check=True) -> str:
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed:\n{r.stdout}\n{r.stderr}")
    return r.stdout.strip()


def gh_file(*args, body: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(body)
    return sh(GH, *args, "--body-file", f.name)


def body_text(msg, prefer=("plain", "html")) -> str:
    import html
    part = msg.get_body(preferencelist=prefer)
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, ValueError):  # unknown or wrongly labelled text encoding
        raw = part.get_payload(decode=True) or b""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", "replace")
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return text.replace("\r\n", "\n")


def command(msg) -> tuple[str | None, bool]:
    """(command, clear?) from a reply. YES / APPROVE are clear only if nothing else is asked for.

    'Yes please, thanks' is clear. 'Yes, but the time is wrong' is not, and must not publish.
    """
    lines = []
    for line in strip_reply(body_text(msg)).splitlines():
        line = line.strip().strip("*_").replace("\u2019", "'")
        if QUOTE_START.match(line):
            break
        if line and (lines or not GREETING.match(line)):
            lines.append(line)
    if not lines:
        return None, False
    m = CMD_RE.match(re.sub(r"[^A-Z+ ]", " ", lines[0].upper()).strip())
    if not m:
        return None, False
    words = re.findall(r"[A-Z]+", m.group(1))
    cmd = "APPROVE TRUST" if "TRUST" in words else words[0]
    if cmd in ("CANCEL", "REJECT"):
        return cmd, True  # anything after these is just the reason
    if "?" in lines[0] or any(w not in POLITE for w in re.findall(r"[^\s,.;:!+&()\"-]+", lines[0].lower())):
        return cmd, False
    for line in lines[1:]:
        if SIGN_OFF.match(line) and not CHANGES.search(line):
            break  # the rest is a signature
        if CHANGES.search(line) or "?" in line or DATE_RE.search(line) or TIME_RE.search(line):
            return cmd, False
    return cmd, True


def find_pr(key: str) -> dict | None:
    """This submission's pull request. Only ones made from a branch in this repository count:
    anybody can open one from their own copy of a public repo and give the branch the same name."""
    out = sh(GH, "pr", "list", "--head", f"submission/{key}", "--state", "all",
             "--json", "number,state,body,title,url,headRefName,isCrossRepository")
    prs = [p for p in json.loads(out or "[]")
           if p.get("isCrossRepository") is False and p.get("headRefName") == f"submission/{key}"]
    return prs[0] if prs else None


def pack_meta(meta: dict) -> str:
    """The bot's own notes, hidden at the very end of the pull request text."""
    return f"{MARK}{json.dumps(meta).replace('<', chr(92) + 'u003c').replace('>', chr(92) + 'u003e')} -->"


def defuse(text: str) -> str:
    """Text from an email, made unable to pass for the bot's hidden notes."""
    return text.replace("<!--", "<! --")


def public(text: str) -> str:
    """Text for a pull request, issue or run log, which anyone may be able to read: no email addresses."""
    return ADDRESS_RE.sub("[address hidden]", text)


def mail_id(msg, raw: bytes) -> str:
    """What identifies an email: its Message-ID, or all of it if it has none."""
    return str(msg.get("Message-ID") or "") or raw.decode("latin-1")


def fingerprint(ident: str) -> str:
    return hashlib.sha256(ident.encode()).hexdigest()


def received(msg) -> str:
    """When an email was sent, so a person can find it in the mailbox."""
    try:
        return msg["Date"].datetime.strftime("%d %B %Y, %H:%M %z").strip()
    except (AttributeError, TypeError, ValueError):
        return "date unknown"


class Originals:
    """Finds a submission in the mailbox again from its fingerprint, to see who sent it."""

    def __init__(self, imap):
        self.imap, self.uids = imap, None

    def _index(self) -> dict:
        found = {}
        _, data = self.imap.uid("search", None, "ALL")
        uids = data[0].split()
        for i in range(0, len(uids), 200):
            _, parts = self.imap.uid("fetch", b",".join(uids[i:i + 200]).decode(),
                                     "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            for n, part in enumerate(parts):
                if not isinstance(part, tuple):
                    continue
                after = parts[n + 1] if n + 1 < len(parts) and isinstance(parts[n + 1], bytes) else b""
                uid = re.search(rb"\bUID (\d+)", part[0] + b" " + after)
                if not uid:
                    continue
                uid = uid.group(1).decode()
                msg = email.message_from_bytes(part[1], policy=policy.default)
                raw = b"" if msg.get("Message-ID") else self._raw(uid)
                # The first one wins: a later email that copies a Message-ID can't take over its event.
                mark = fingerprint(mail_id(msg, raw))
                if mark not in found or int(uid) < int(found[mark]):
                    found[mark] = uid
        return found

    def _raw(self, uid: str) -> bytes:
        _, parts = self.imap.uid("fetch", uid, "(BODY.PEEK[])")
        return next((p[1] for p in parts if isinstance(p, tuple)), b"")

    def sender(self, meta: dict) -> str:
        """The address that sent this submission, or "" if the email is no longer in the mailbox."""
        if self.uids is None:
            self.uids = self._index()
        uid = self.uids.get(meta.get("mail", ""))
        return mailer.sender(email.message_from_bytes(self._raw(uid), policy=policy.default)) if uid else ""


def meta_of(pr: dict, key: str) -> dict:
    """Read the bot's notes back. Only the marker that ends the text is ours; anything earlier came from the email."""
    body = (pr.get("body") or "").rstrip()
    start = body.rfind(MARK)
    if start < 0 or not body.endswith(" -->"):
        return {}
    try:
        meta = json.loads(body[start + len(MARK):-4])
    except json.JSONDecodeError:
        return {}
    ok = (isinstance(meta, dict) and meta.get("key") == key
          and re.fullmatch(r"events/[\w-]+/[\w-]+\.yml", meta.get("file") or "")
          and re.fullmatch(r"(events/[\w-]+/[\w-]+\.\w+)?", meta.get("poster") or ""))
    return meta if ok else {}


def known_parish_of(addr: str, parishes: dict) -> str | None:
    for p in parishes.values():
        if addr in [e.lower() for e in p.get("emails", [])]:
            return p["id"]
    return None


def nice(iso: str | None) -> str:
    import datetime as dt
    try:
        return dt.date.fromisoformat(iso).strftime("%a %d %b %Y").replace(" 0", " ")
    except (TypeError, ValueError):
        return "date not read"


def describe(e: dict, parishes: dict) -> str:
    p = parishes.get(e.get("parish", ""), {})
    when = nice(e.get("date")) + (f" – {nice(e['end_date'])}" if e.get("end_date") else "")
    if e.get("time"):
        when += f", {e['time']}" + (f"–{e['end_time']}" if e.get("end_time") else "")
    lines = [f"  {e.get('title') or '(no title)'}", f"  {when}",
             f"  {p.get('name', '?')}, {p.get('place', '')}" + (f" · {e['venue']}" if e.get("venue") else "")]
    if e.get("contact"):
        lines.append(f"  Contact: {e['contact']}")
    if e.get("poster"):
        lines.append("  (the poster will be shown on the event page)")
    if e.get("description"):
        lines.append("\n  " + e["description"][:500].replace("\n", "\n  "))
    return "\n".join(lines)


def on_main():
    sh("git", "fetch", "-q", "origin", "main")
    sh("git", "checkout", "-q", "-B", "main", "origin/main")


def tell(to: list[str], subject: str, body: str, **kw):
    """Send an email about something already done. A mail problem is reported but doesn't undo or repeat it."""
    try:
        mailer.send(to, subject, body, **kw)
    except Exception as exc:
        print(f"::warning::couldn't send an email about something already done: {public(str(exc))[:200]}")


# ---------------------------------------------------------------- new submissions
def read_submission(msg, parishes: dict):
    """Work out the event from an email. Changes nothing, so it's safe to give up here."""
    addr = mailer.sender(msg)
    subject = str(msg.get("Subject", ""))
    extracts = ocr.from_attachments(msg)
    known = known_parish_of(addr, parishes)

    body = body_text(msg)
    event, problems = parse_submission(body, parishes, subject, extracts, default_parish=known)
    if sum(p.startswith("Missing") for p in problems) >= 2 and msg.get_body(("html",)):
        body = body_text(msg, ("html",))
        event, problems = parse_submission(body, parishes, subject, extracts, known)
    ai_note = ""
    if ai.enabled() and (extracts or problems or not event.get("time")):
        import datetime as dt
        fields, ai_note = ai.extract(subject, strip_reply(body), extracts, parishes,
                                     dt.datetime.now(dt.timezone(dt.timedelta(hours=2))).date())
        if fields:
            event, problems = parse_submission(body, parishes, subject, extracts, known, ai_fields=fields)
    event["title"] = " ".join((event.get("title") or "").split())  # one line: it's used in email subjects
    return event, problems, extracts, known, ai_note


def unreadable(msg, key: str, exc: Exception, report: list):
    """An email that breaks the reader would break it every time: hand it to a person instead of retrying forever."""
    report.append(f"{key}: could not be processed ({type(exc).__name__}) → issue")
    if not DRY:
        gh_file("issue", "create", "--title", f"Email could not be processed ({key})", "--label", "needs-attention",
                body="An email in the submissions inbox couldn't be opened, so it was skipped. "
                     f"Please look at it in the mailbox (sent {received(msg)}).\n\nError: `{type(exc).__name__}`\n")


def handle_submission(msg, key: str, mark: str, parishes: dict, dioceses: dict, report: list):
    pr = find_pr(key)
    if pr:  # an earlier run got this far but the emails failed: send them now
        if pr["state"] == "OPEN" and meta_of(pr, key):
            notify(pr["url"], meta_of(pr, key), event_on_branch(key, meta_of(pr, key)["file"]), parishes, dioceses, msg)
            report.append(f"{key}: already has a pull request, emails sent again")
        else:
            report.append(f"{key}: already has a pull request, skipping")
        return
    addr = mailer.sender(msg)
    ok, why = mailer.verified(msg)
    subject = " ".join(str(msg.get("Subject", "")).split())
    try:
        event, problems, extracts, known, ai_note = read_submission(msg, parishes)
    except (ImportError, OSError):
        raise  # our side (setup, network, disk), not this email: try again next run
    except Exception as exc:
        return unreadable(msg, key, exc, report)

    if sum(p.startswith("Missing") for p in problems) >= 2:
        report.append(f"{key}: not readable as an event → issue")
        if not DRY:
            missing = "\n".join(f"- {p}" for p in problems if p.startswith("Missing"))
            gh_file("issue", "create", "--title", f"Email could not be read as an event ({key})",
                    "--label", "needs-attention",
                    body="An email to the submissions inbox couldn't be read as an event. It isn't copied here, because "
                         f"it may be private: please look at it in the mailbox (sent {received(msg)}).\n\n"
                         f"Sender check: {why}\n\n{missing}\n")
        return

    if problems:
        mode = "fix"
    elif known and ok and known == event.get("parish"):
        mode = "self"
    else:
        mode = "admin"

    path = event_path(event, key)  # always a new file: a second event never replaces an earlier one
    # Keep the poster exactly as sent (photo, PNG or PDF); the build makes display copies.
    poster_ex = next((x for x in extracts if x.original and x.poster_jpeg), None)
    poster, poster_path = None, None
    if poster_ex:
        big = len(poster_ex.original) > 10_000_000  # keep the repo lean: huge files are stored shrunk
        poster = poster_ex.poster_jpeg if big else poster_ex.original
        poster_path = path.with_suffix(".jpg" if big else "." + poster_ex.ext)
        event["poster"] = poster_path.name
    rel = path.relative_to(ROOT).as_posix()
    admins = dioceses.get(event.get("diocese", ""), {}).get("admins", [])
    meta = {"key": key, "mail": mark, "verified": ok, "mode": mode, "parish": event.get("parish", ""),
            "diocese": event.get("diocese", ""), "file": rel,
            "known": known or "", "problems": [public(p)[:300] for p in problems],
            "poster": poster_path.relative_to(ROOT).as_posix() if poster_path else ""}

    status = {"self": "Waiting for the sender to reply **YES** to the preview email.",
              "admin": f"Waiting for a diocese admin to reply **APPROVE**{'' if admins else ' (no admins listed for this diocese)'}. "
                       "Merging here also publishes it.",
              "fix": "Something needs fixing before this can go live. Edit the file in **Files changed**, then merge."}[mode]
    checklist = "\n".join(f"- [ ] {public(p)[:300]}" for p in problems) or "- No problems found."
    # An attachment's file name is the sender's own text too, so leave it out.
    notes = "\n".join([f"- {re.sub(r'(?s)^`.*`: ', f'Attachment {i}: ', x.note)}" for i, x in enumerate(extracts, 1)]
                      + ([f"- {ai_note}"] if ai_note else [])) or "- none"
    pr_body = (f"**{event.get('title') or '(no title)'}**: {event.get('date', '?')} {event.get('time', '')}\n\n"
               f"{status}\n\nSender: {'✅' if ok else '⚠️'} {why}, "
               f"{'listed' if known and known == event.get('parish') else 'not listed'} for this parish. "
               f"The email itself is in the submissions mailbox (sent {received(msg)}).\n\n"
               f"### Checks\n{checklist}\n\n### Attachments\n{notes}\n\n")
    pr_body = defuse(public(pr_body)) + pack_meta(meta) + "\n"
    title = {"self": "", "admin": "", "fix": "⚠️ "}[mode] + f"Event: {event.get('title') or '(no title)'}"[:100]
    labels = ["submission", {"self": "awaiting-confirmation", "admin": "awaiting-approval", "fix": "needs-fixing"}[mode]]

    if DRY:
        report.append(f"{key}: [dry-run] {mode} → {rel}\n{dump_event(event)}")
        return
    branch = f"submission/{key}"
    sh("git", "checkout", "-q", "-f", "-B", branch, "origin/main")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dump_event(event), encoding="utf-8")
        files = [rel]
        if poster:
            poster_path.write_bytes(poster)
            files.append(poster_path.relative_to(ROOT).as_posix())
        sh("git", "add", *files)
        sh("git", "commit", "-q", "-m", f"Add event: {event.get('title', 'untitled')}")
        sh("git", "push", "-q", "--force", "-u", "origin", branch)
        url = gh_file("pr", "create", "--base", "main", "--head", branch, "--title", title,
                      *sum((["--label", lb] for lb in labels), []), body=pr_body)
    finally:
        sh("git", "checkout", "-q", "-f", "main", check=False)

    # If this fails, the email stays unread and the next run comes back to send it.
    notify(url, meta, event, parishes, dioceses, msg)
    report.append(f"{key}: {mode} → {url}")


def event_on_branch(key: str, file: str) -> dict:
    """The event as it now stands in its pull request (someone may have edited it there)."""
    sh("git", "fetch", "-q", "origin", f"submission/{key}")
    with tempfile.NamedTemporaryFile("w", suffix=".yml", dir=ROOT, encoding="utf-8") as f:
        f.write(sh("git", "show", f"FETCH_HEAD:{file}") + "\n")
        f.flush()
        return load_event(Path(f.name))


def already_listed(meta: dict) -> str:
    """A note for the preview if an event with the same name, parish and date is on the site already."""
    stem = Path(meta["file"]).stem.removesuffix("-" + meta["key"][:6])
    twins = [f for f in (ROOT / meta["file"]).parent.glob(f"{stem}*.yml")
             if f.name != Path(meta["file"]).name and re.fullmatch(re.escape(stem) + r"(-[0-9a-f]{6})?", f.stem)]
    if not twins:
        return ""
    return ("PLEASE NOTE: an event with this name and date is already on the site. Publishing this one adds a "
            "second listing. If this is a correction, also reply CANCEL to the email about the earlier one.\n\n")


def notify(url: str, meta: dict, event: dict, parishes: dict, dioceses: dict, msg):
    """Email the preview, approval request or 'please resend' that fits this submission."""
    key, mode, ok = (meta.get(k, "") for k in ("key", "mode", "verified"))
    addr, why = mailer.sender(msg), mailer.verified(msg)[1]
    msgid, subject = ("".join(str(msg.get("Message-ID", "")).split()), " ".join(str(msg.get("Subject", "")).split())[:150])
    admins = dioceses.get(meta["diocese"], {}).get("admins", [])
    known, problems = meta.get("known"), meta.get("problems", [])
    preview, twin = describe(event, parishes), already_listed(meta)
    if mode == "self":
        mailer.send([addr], f"Confirm your event: {event['title']} [ref:{key}]",
                    f"Thanks for sending your event. This is how it will appear:\n\n{preview}\n\n{twin}"
                    "Reply YES to publish it.\n"
                    "If something is wrong, don't reply: send a new email with the corrections instead.\n"
                    "Once it's published, you can reply CANCEL at any time to remove it.\n",
                    in_reply_to=msgid)
    elif mode == "admin":
        mailer.send(admins, f"Approve event: {event['title']} [ref:{key}]",
                    f"A new event was submitted for your diocese:\n\n{preview}\n\n{twin}"
                    f"From: {addr} ({why})\n"
                    f"{'This address is not listed for that parish.' if known != event.get('parish') else ''}\n\n"
                    "Reply APPROVE to publish it.\n"
                    "Reply APPROVE TRUST to publish it and let this sender publish their own events from now on.\n"
                    "Reply REJECT to turn it down.\n\n"
                    f"Details: {url}\n")
        if ok:  # only acknowledge senders we know are genuine (no replies to forged addresses)
            mailer.send([addr], f"Received: {event['title']} [ref:{key}]",
                        f"Thanks, we've received your event:\n\n{preview}\n\n"
                        "It's with the diocese for approval. You'll get an email when it's published.\n",
                        in_reply_to=msgid)
    elif ok:
        mailer.send([addr], f"We couldn't read all of your event: {event.get('title') or subject} [ref:{key}]",
                    "Thanks for sending your event. Some details are missing or unclear:\n\n"
                    + "\n".join(f"  - {re.sub(r'[*]', '', p)}" for p in problems)
                    + f"\n\nWhat we read:\n\n{preview}\n\nPlease send a new email with the details, for example:\n\n"
                      "  Title: Advent Carol Service\n  Parish: St Joseph's, Observatory\n"
                      "  Date: 13 December 2026\n  Time: 18h30\n",
                    in_reply_to=msgid)


# ---------------------------------------------------------------- replies
def publish(pr: dict, meta: dict, submitter: str, report: list, note: str):
    sh(GH, "pr", "merge", str(pr["number"]), "--squash", "--delete-branch")
    report.append(f"{meta['key']}: published ({note})")
    eid = os.path.splitext(os.path.basename(meta["file"]))[0]
    link = f"{SITE_URL}/e/{eid}/" if SITE_URL else "the events site"
    if meta.get("verified") and submitter:
        tell([submitter], f"Published: {pr['title'].removeprefix('Event: ')} [ref:{meta['key']}]",
             f"Your event is now listed (it can take a few minutes to appear):\n\n  {link}\n\n"
             "Reply CANCEL at any time to remove it.\n")


def remove_published(meta: dict, report: list):
    on_main()
    files = [f for f in (meta["file"], meta.get("poster")) if f and (ROOT / f).exists()]
    if not files:
        report.append(f"{meta['key']}: CANCEL, but the event is no longer on the site")
        return False
    branch = f"removal/{meta['key']}"
    sh("git", "checkout", "-q", "-B", branch, "origin/main")
    try:
        sh("git", "rm", "-q", *files)
        sh("git", "commit", "-q", "-m", f"Remove event {meta['key']} (cancelled by email)")
        sh("git", "push", "-q", "--force", "-u", "origin", branch)
        url = gh_file("pr", "create", "--base", "main", "--head", branch, "--label", "removal",
                      "--title", f"Remove cancelled event ({meta['key']})",
                      body="Cancelled by an email reply from the submitter or a diocese admin.")
        sh(GH, "pr", "merge", url.rstrip("/").rsplit("/", 1)[-1], "--squash", "--delete-branch")
    finally:
        sh("git", "checkout", "-q", "main", check=False)
    report.append(f"{meta['key']}: removed from the site")
    return True


def trust_sender(addr: str, parish_id: str, report: list):
    """Add `addr` to the parish's emails in data/parishes.yml (text edit, keeps comments)."""
    on_main()
    path = ROOT / "data" / "parishes.yml"
    text = path.read_text(encoding="utf-8")
    m = re.search(rf"(?ms)^- id: {re.escape(parish_id)}\s*$.*?(?=^- id: |\Z)", text)
    if not m:
        report.append(f"could not find parish {parish_id} to trust its sender")
        return
    block = m.group(0)
    if not re.fullmatch(r"[\w.+'-]+@[\w-]+(\.[\w-]+)+", addr):  # it's about to be written into a data file
        report.append(f"not trusting the sender for {parish_id}: unusual address, add it to data/parishes.yml by hand")
        return
    if addr in re.findall(r"[\w.+'-]+@[\w.-]+", block.lower()):
        return
    em = re.search(r"(?m)^(\s+emails:\s*\[)(.*?)\]", block)
    if em:
        new = block[:em.start()] + f"{em.group(1)}{em.group(2)}{', ' if em.group(2).strip() else ''}{addr}]" + block[em.end():]
    else:
        new = re.sub(r"(?m)^(\s+diocese:.*)$", rf"\1\n  emails: [{addr}]", block, count=1)
    path.write_text(text[:m.start()] + new + text[m.end():], encoding="utf-8")
    sh("git", "add", "data/parishes.yml")
    sh("git", "commit", "-q", "-m", f"Trust a sender for {parish_id} (approved by admin)")
    sh("git", "push", "-q", "origin", "main")
    report.append(f"trusted the sender for {parish_id}")


def handle_reply(msg, key: str, cmd: str | None, clear: bool, parishes: dict, dioceses: dict, report: list,
                 originals) -> bool:
    """Returns True if the site needs rebuilding."""
    pr = find_pr(key)
    if not pr:
        report.append(f"reply {cmd} for unknown ref {key}: ignored")
        return False
    meta = meta_of(pr, key)
    if not meta:
        report.append(f"reply {cmd} for {key}: its pull request has no valid bot notes, ignored")
        return False
    addr = mailer.sender(msg)
    ok, why = mailer.verified(msg)
    admins = [a.lower() for a in dioceses.get(meta.get("diocese", ""), {}).get("admins", [])]
    if not ok:
        report.append(f"reply {cmd} for {key}: ignored, {why}")
        return False
    submitter = originals.sender(meta)
    is_submitter, is_admin = bool(submitter) and addr == submitter, addr in admins
    who = "a diocese admin" if is_admin else "the submitter" if is_submitter else "somebody else"
    if not submitter:
        report.append(f"{key}: the original email is no longer in the mailbox, so only a diocese admin can act on it")
    state = pr["state"]
    may_publish = (is_submitter and meta.get("mode") == "self") or is_admin
    if (cmd is None or not clear) and state == "OPEN" and may_publish:
        options = "APPROVE, APPROVE TRUST or REJECT" if is_admin and meta.get("mode") != "self" else "YES or CANCEL"
        tell([addr], f"Not published yet: {pr['title'].removeprefix('Event: ')} [ref:{key}]",
             "Your reply had more in it than a plain yes, so nothing has been published.\n\n"
             f"If the event is right as it is, reply with just one of these: {options}.\n\n"
             "If something needs changing, send a new email (not a reply) with all the details corrected, "
             "and reply CANCEL to this one.\n")
        report.append(f"{key}: unclear reply from {who}, asked again")
        return False
    if cmd is None or not clear:
        report.append(f"reply to {key} from {who} with no clear command: ignored")
        return False
    if cmd == "YES" and state == "OPEN" and may_publish:
        publish(pr, meta, submitter, report, f"YES from {who}")
        return True
    if cmd.startswith("APPROVE") and state == "OPEN" and is_admin:
        trust = cmd == "APPROVE TRUST" and meta.get("parish")
        if trust and submitter:
            trust_sender(submitter, meta["parish"], report)  # first, so that a failure here is retried
        publish(pr, meta, submitter, report, f"{cmd} from {who}")
        if trust and not submitter:
            tell([addr], f"Published, but sender not trusted [ref:{key}]",
                 "The event is published. The sender couldn't be added to the parish's list, because their "
                 "email is no longer in the mailbox. You can add their address to data/parishes.yml by hand.\n")
        return True
    if cmd == "REJECT" and state == "OPEN" and is_admin:
        sh(GH, "pr", "close", str(pr["number"]), "--delete-branch", "--comment", "Rejected by a diocese admin by email.")
        report.append(f"{key}: rejected by {who}")
        return False
    if cmd == "CANCEL" and (is_submitter or is_admin):
        if state == "OPEN":
            sh(GH, "pr", "close", str(pr["number"]), "--delete-branch", "--comment", f"Cancelled by {who} by email.")
            report.append(f"{key}: cancelled before publishing")
            tell([addr], f"Cancelled [ref:{key}]", "Done: the event won't be published.\n")
            return False
        if state == "MERGED" and remove_published(meta, report):
            tell([addr], f"Removed [ref:{key}]", "Done: the event has been taken off the site. "
                 "It can take a few minutes to disappear.\n")
            return True
        return False
    report.append(f"reply {cmd} for {key} from {who}: not allowed or nothing to do (state {state})")
    return False


# ---------------------------------------------------------------- main
def main() -> int:
    import imaplib
    needed = ("IMAP_HOST", "IMAP_USER", "IMAP_PASSWORD")
    missing = [k for k in needed if not os.environ.get(k)]
    if len(missing) == len(needed):
        print("::warning::No mailbox is set up yet, so there is nothing to check. Add the IMAP_* secrets (see README.md).")
        return 0
    if missing:
        print(f"::error::Mailbox settings are incomplete: {', '.join(missing)} not set.")
        return 1
    parishes, dioceses = load_parishes(), load_dioceses()
    imap = (imaplib.IMAP4_SSL if os.environ.get("IMAP_SSL", "1") == "1" else imaplib.IMAP4)(
        os.environ["IMAP_HOST"], int(os.environ.get("IMAP_PORT", 993)))
    imap.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
    imap.select(os.environ.get("IMAP_FOLDER", "INBOX"))
    if not mailer.enabled():
        print("::warning::SMTP_HOST not set: no emails will be sent; approval happens in pull requests only.")

    if not DRY:
        sh("git", "fetch", "-q", "origin", "main")
        for name, colour in LABELS.items():
            sh(GH, "label", "create", name, "--color", colour, "--force", check=False)

    _, data = imap.uid("search", None, "UNSEEN")
    uids = data[0].split()
    print(f"{len(uids)} new email(s)")
    failures, rebuild, report, originals = 0, False, [], Originals(imap)
    me = mailer.from_address().lower()
    for uid in uids:
        try:
            _, parts = imap.uid("fetch", uid, "(BODY.PEEK[])")  # PEEK: don't mark read yet
            raw = parts[0][1]
            msg = email.message_from_bytes(raw, policy=policy.default)
            addr = mailer.sender(msg)
            auto = (msg.get("Auto-Submitted", "no").lower() != "no" or msg.get(mailer.BOT_HEADER)
                    or msg.get("Precedence", "").lower() in ("bulk", "junk", "auto_reply"))
            ref = REF_RE.search(msg.get("Subject", ""))
            if addr == me or auto:
                report.append("skipped an automatic email")
            elif ref:
                cmd, clear = command(msg)
                rebuild |= handle_reply(msg, ref.group(1), cmd, clear, parishes, dioceses, report, originals)
            else:
                ident = mail_id(msg, raw)
                key = hashlib.sha1(ident.encode()).hexdigest()[:10]
                handle_submission(msg, key, fingerprint(ident), parishes, dioceses, report)
            if not DRY:
                imap.uid("store", uid, "+FLAGS", "(\\Seen)")
        except Exception as exc:  # keep going; the run is marked failed at the end
            failures += 1
            print(f"::error::email uid {uid.decode()}: {public(str(exc))[:500]}")
    imap.logout()
    for line in report:
        print("- " + public(line))
    if rebuild and not DRY:
        # Merges made with the workflow's own token don't trigger other workflows; start the build directly.
        sh(GH, "workflow", "run", "build.yml", "--ref", "main", check=False)
        print("started the site build")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

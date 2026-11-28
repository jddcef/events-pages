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

sys.path.insert(0, os.path.dirname(__file__))
import ai  # noqa: E402
import mailer  # noqa: E402
import ocr  # noqa: E402
from common import (ROOT, EVENTS, dump_event, event_path, load_dioceses, load_parishes,  # noqa: E402
                    parse_submission, slugify, strip_reply)

GH = os.environ.get("GH_BIN", "gh")
DRY = os.environ.get("DRY_RUN") == "1"
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
REF_RE = re.compile(r"\[ref:([0-9a-f]{10})\]")
CMD_RE = re.compile(r"^(YES|CANCEL|REJECT|APPROVE(?:\s*(?:\+|AND)?\s*TRUST)?)\b")
LABELS = {"submission": "0e8a16", "awaiting-confirmation": "fbca04", "awaiting-approval": "1d76db",
          "needs-fixing": "d93f0b", "needs-attention": "b60205", "removal": "5319e7"}
MARK = "<!-- events-bot:"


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
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return text.replace("\r\n", "\n")


def command(msg) -> str | None:
    for line in strip_reply(body_text(msg)).splitlines():
        line = line.strip().upper()
        if line:
            m = CMD_RE.match(re.sub(r"[^A-Z+ ]", " ", line).strip())
            return re.sub(r"\s+", " ", m.group(1)).replace("AND ", "").replace("+ ", "").replace("+", "") if m else None
    return None


def find_pr(key: str) -> dict | None:
    out = sh(GH, "pr", "list", "--head", f"submission/{key}", "--state", "all",
             "--json", "number,state,body,title,url")
    prs = json.loads(out or "[]")
    return prs[0] if prs else None


def meta_of(pr: dict) -> dict:
    m = re.search(re.escape(MARK) + r"(\{.*?\}) -->", pr.get("body", ""))
    return json.loads(m.group(1)) if m else {}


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


# ---------------------------------------------------------------- new submissions
def handle_submission(msg, key: str, parishes: dict, dioceses: dict, report: list):
    if find_pr(key):
        report.append(f"{key}: already has a pull request, skipping")
        return
    addr = mailer.sender(msg)
    ok, why = mailer.verified(msg)
    subject = msg.get("Subject", "")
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

    if sum(p.startswith("Missing") for p in problems) >= 2:
        report.append(f"{key}: not readable as an event → issue")
        if not DRY:
            notes = "\n".join(f"- {x.note}" for x in extracts)
            gh_file("issue", "create", "--title", f"Unreadable submission: {subject}"[:100],
                    "--label", "needs-attention",
                    body=f"An email to the submissions inbox couldn't be read as an event.\n\nFrom: `{addr}` "
                         f"({why})\n\n" + "\n".join(f"- {p}" for p in problems) + (f"\n\nAttachments:\n{notes}" if notes else "")
                         + f"\n\n```\nSubject: {subject}\n\n{body_text(msg)[:3000].replace('```', chr(39) * 3)}\n```\n")
        return

    if problems:
        mode = "fix"
    elif known and ok and known == event.get("parish"):
        mode = "self"
    else:
        mode = "admin"

    if event.get("diocese"):
        path = event_path(event)
    else:
        path = EVENTS / "_unsorted" / f"{event.get('date', 'undated')}-{slugify(event.get('title') or 'event')}.yml"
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
    meta = {"key": key, "sender": addr, "verified": ok, "mode": mode, "parish": event.get("parish", ""),
            "diocese": event.get("diocese", ""), "file": rel, "msgid": msg.get("Message-ID", ""),
            "poster": poster_path.relative_to(ROOT).as_posix() if poster_path else ""}

    status = {"self": "Waiting for the sender to reply **YES** to the preview email.",
              "admin": f"Waiting for a diocese admin to reply **APPROVE** ({', '.join(admins) or 'no admins listed for this diocese'}). "
                       "Merging here also publishes it.",
              "fix": "Something needs fixing before this can go live. Edit the file in **Files changed**, then merge."}[mode]
    checklist = "\n".join(f"- [ ] {p}" for p in problems) or "- No problems found."
    notes = "\n".join([f"- {x.note}" for x in extracts] + ([f"- {ai_note}"] if ai_note else [])) or "- none"
    original = body_text(msg)[:4000].replace("```", "'''")
    pr_body = (f"**{event.get('title') or '(no title)'}**: {event.get('date', '?')} {event.get('time', '')}\n\n"
               f"{status}\n\nFrom: `{addr}`, {'✅' if ok else '⚠️'} {why}"
               f"{', listed for this parish' if known and known == event.get('parish') else ''}\n\n"
               f"### Checks\n{checklist}\n\n### Attachments\n{notes}\n\n"
               f"<details><summary>Original email</summary>\n\n```\nSubject: {subject}\n\n{original}\n```\n</details>\n\n"
               f"{MARK}{json.dumps(meta)} -->\n")
    title = {"self": "", "admin": "", "fix": "⚠️ "}[mode] + f"Event: {event.get('title') or subject}"[:100]
    labels = ["submission", {"self": "awaiting-confirmation", "admin": "awaiting-approval", "fix": "needs-fixing"}[mode]]

    if DRY:
        report.append(f"{key}: [dry-run] {mode} → {rel}\n{dump_event(event)}")
        return
    branch = f"submission/{key}"
    sh("git", "checkout", "-q", "-B", branch, "origin/main")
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
        sh("git", "checkout", "-q", "main", check=False)

    preview = describe(event, parishes)
    if mode == "self":
        mailer.send([addr], f"Confirm your event: {event['title']} [ref:{key}]",
                    f"Thanks for sending your event. This is how it will appear:\n\n{preview}\n\n"
                    "Reply YES to publish it.\n"
                    "If something is wrong, don't reply: send a new email with the corrections instead.\n"
                    "Once it's published, you can reply CANCEL at any time to remove it.\n",
                    in_reply_to=meta["msgid"])
    elif mode == "admin":
        mailer.send(admins, f"Approve event: {event['title']} [ref:{key}]",
                    f"A new event was submitted for your diocese:\n\n{preview}\n\n"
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
                        in_reply_to=meta["msgid"])
    elif ok:
        mailer.send([addr], f"We couldn't read all of your event: {event.get('title') or subject} [ref:{key}]",
                    "Thanks for sending your event. Some details are missing or unclear:\n\n"
                    + "\n".join(f"  - {re.sub(r'[*]', '', p)}" for p in problems)
                    + f"\n\nWhat we read:\n\n{preview}\n\nPlease send a new email with the details, for example:\n\n"
                      "  Title: Advent Carol Service\n  Parish: St Joseph's, Observatory\n"
                      "  Date: 13 December 2026\n  Time: 18h30\n",
                    in_reply_to=meta["msgid"])
    report.append(f"{key}: {mode} → {url}")


# ---------------------------------------------------------------- replies
def publish(pr: dict, meta: dict, parishes: dict, report: list, note: str):
    sh(GH, "pr", "merge", str(pr["number"]), "--squash", "--delete-branch")
    report.append(f"{meta['key']}: published ({note})")
    eid = os.path.splitext(os.path.basename(meta["file"]))[0]
    link = f"{SITE_URL}/e/{eid}/" if SITE_URL else "the events site"
    if meta.get("verified"):
        mailer.send([meta["sender"]], f"Published: {pr['title'].removeprefix('Event: ')} [ref:{meta['key']}]",
                    f"Your event is now listed (it can take a few minutes to appear):\n\n  {link}\n\n"
                    "Reply CANCEL at any time to remove it.\n")


def remove_published(meta: dict, report: list):
    on_main()
    files = [f for f in (meta["file"], meta.get("poster") or meta["file"][:-4] + ".jpg") if (ROOT / f).exists()]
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
                      body=f"Cancelled by email reply from `{meta['sender']}` or a diocese admin.")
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
        report.append(f"could not find parish {parish_id} to trust {addr}")
        return
    block = m.group(0)
    if addr in block.lower():
        return
    em = re.search(r"(?m)^(\s+emails:\s*\[)(.*?)\]", block)
    if em:
        new = block[:em.start()] + f"{em.group(1)}{em.group(2)}{', ' if em.group(2).strip() else ''}{addr}]" + block[em.end():]
    else:
        new = re.sub(r"(?m)^(\s+diocese:.*)$", rf"\1\n  emails: [{addr}]", block, count=1)
    path.write_text(text[:m.start()] + new + text[m.end():], encoding="utf-8")
    sh("git", "add", "data/parishes.yml")
    sh("git", "commit", "-q", "-m", f"Trust {addr} for {parish_id} (approved by admin)")
    sh("git", "push", "-q", "origin", "main")
    report.append(f"trusted {addr} for {parish_id}")


def handle_reply(msg, key: str, cmd: str, parishes: dict, dioceses: dict, report: list) -> bool:
    """Returns True if the site needs rebuilding."""
    pr = find_pr(key)
    if not pr:
        report.append(f"reply {cmd} for unknown ref {key}: ignored")
        return False
    meta = meta_of(pr)
    addr = mailer.sender(msg)
    ok, why = mailer.verified(msg)
    admins = [a.lower() for a in dioceses.get(meta.get("diocese", ""), {}).get("admins", [])]
    is_submitter, is_admin = addr == meta.get("sender"), addr in admins
    if not ok:
        report.append(f"reply {cmd} for {key} from {addr}: ignored, {why}")
        return False
    state = pr["state"]
    if cmd == "YES" and state == "OPEN" and ((is_submitter and meta.get("mode") == "self") or is_admin):
        publish(pr, meta, parishes, report, f"YES from {addr}")
        return True
    if cmd.startswith("APPROVE") and state == "OPEN" and is_admin:
        publish(pr, meta, parishes, report, f"{cmd} from {addr}")
        if cmd == "APPROVE TRUST" and meta.get("parish"):
            trust_sender(meta["sender"], meta["parish"], report)
        return True
    if cmd == "REJECT" and state == "OPEN" and is_admin:
        sh(GH, "pr", "close", str(pr["number"]), "--delete-branch", "--comment", f"Rejected by {addr} by email.")
        report.append(f"{key}: rejected by {addr}")
        return False
    if cmd == "CANCEL" and (is_submitter or is_admin):
        if state == "OPEN":
            sh(GH, "pr", "close", str(pr["number"]), "--delete-branch", "--comment", f"Cancelled by {addr} by email.")
            report.append(f"{key}: cancelled before publishing")
            mailer.send([addr], f"Cancelled [ref:{key}]", "Done: the event won't be published.\n")
            return False
        if state == "MERGED" and remove_published(meta, report):
            mailer.send([addr], f"Removed [ref:{key}]", "Done: the event has been taken off the site. "
                        "It can take a few minutes to disappear.\n")
            return True
        return False
    report.append(f"reply {cmd} for {key} from {addr}: not allowed or nothing to do (state {state})")
    return False


# ---------------------------------------------------------------- main
def main() -> int:
    import imaplib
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
    failures, rebuild, report = 0, False, []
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
                report.append(f"skipped automatic email from {addr}")
            elif ref:
                cmd = command(msg)
                if cmd:
                    rebuild |= handle_reply(msg, ref.group(1), cmd, parishes, dioceses, report)
                else:
                    report.append(f"reply to {ref.group(1)} from {addr} with no command: ignored")
            else:
                key = hashlib.sha1((msg.get("Message-ID") or raw.decode("latin-1")).encode()).hexdigest()[:10]
                handle_submission(msg, key, parishes, dioceses, report)
            if not DRY:
                imap.uid("store", uid, "+FLAGS", "(\\Seen)")
        except Exception as exc:  # keep going; the run is marked failed at the end
            failures += 1
            print(f"::error::email uid {uid.decode()}: {str(exc)[:500]}")
    imap.logout()
    for line in report:
        print("- " + line)
    if rebuild and not DRY:
        # Merges made with the workflow's own token don't trigger other workflows; start the build directly.
        sh(GH, "workflow", "run", "build.yml", "--ref", "main", check=False)
        print("started the site build")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

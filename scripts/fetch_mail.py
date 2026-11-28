"""Read new event submissions from a mailbox and open one pull request each.

Run by .github/workflows/ingest.yml on a schedule. Settings come from
environment variables (stored as repository secrets in GitHub):

  IMAP_HOST, IMAP_USER, IMAP_PASSWORD   required
  IMAP_PORT      default 993
  IMAP_SSL       default 1 (set 0 only for local testing)
  IMAP_FOLDER    default INBOX
  DRY_RUN        1 = parse and print, but change nothing

An email is marked as read only after its pull request (or issue) exists,
so a failed run simply retries the same emails next time.
"""
from __future__ import annotations

import email
import hashlib
import html
import imaplib
import os
import re
import subprocess
import sys
import tempfile
from email import policy


sys.path.insert(0, os.path.dirname(__file__))
from common import ROOT, EVENTS, dump_event, event_path, load_parishes, parse_submission, slugify  # noqa: E402

GH = os.environ.get("GH_BIN", "gh")
DRY = os.environ.get("DRY_RUN") == "1"


def sh(*cmd, check=True) -> str:
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed:\n{r.stdout}\n{r.stderr}")
    return r.stdout.strip()


def body_text(msg, prefer=("plain", "html")) -> str:
    part = msg.get_body(preferencelist=prefer)
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return text.replace("\r\n", "\n")


def sender_note(addr: str, parish_id: str | None, parishes: dict) -> str:
    known = parish_id and addr.lower() in [e.lower() for e in parishes[parish_id].get("emails", [])]
    return "✅ Sent from this parish's known address." if known else \
        "⚠️ Sender is not a known address for this parish. Check it's genuine before approving."


def open_pr(event: dict, problems: list[str], msg, key: str, parishes: dict) -> str:
    sender = email.utils.parseaddr(msg.get("From", ""))[1]
    if event.get("diocese"):
        path = event_path(event)
    else:  # parish unknown: park it so the approver can fix and move it
        path = EVENTS / "_unsorted" / f"{event.get('date', 'undated')}-{slugify(event.get('title', 'event'))}.yml"
    rel = path.relative_to(ROOT).as_posix()
    branch = f"submission/{key}"

    original = body_text(msg)[:4000].replace("```", "'''")
    checklist = "\n".join(f"- [ ] {p}" for p in problems) or "- No problems found."
    body = (
        f"**{event.get('title') or '(no title)'}**: {event.get('date', '?')} {event.get('time', '')}\n\n"
        f"From: `{sender}`  \n{sender_note(sender, event.get('parish'), parishes)}\n\n"
        f"### Checks\n{checklist}\n\n"
        f"To fix something, open **Files changed** → `{rel}` → edit. Merge to publish; close to reject.\n\n"
        f"<details><summary>Original email</summary>\n\n```\nSubject: {msg.get('Subject', '')}\n\n"
        f"{original}\n```\n</details>\n"
    )
    title = ("⚠️ " if problems else "") + f"Event: {event.get('title') or msg.get('Subject', 'untitled')}"[:100]

    if DRY:
        print(f"[dry-run] would create {rel} on {branch}\n{dump_event(event)}")
        return "dry-run"

    sh("git", "checkout", "-q", "-B", branch, "origin/main")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dump_event(event), encoding="utf-8")
        sh("git", "add", rel)
        sh("git", "commit", "-q", "-m", f"Add event: {event.get('title', 'untitled')}")
        sh("git", "push", "-q", "--force", "-u", "origin", branch)  # replaces a half-finished earlier attempt
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(body)
        labels = ["submission"] + (["needs-fixing"] if problems else [])
        url = sh(GH, "pr", "create", "--base", "main", "--head", branch,
                 "--title", title, "--body-file", f.name, *sum((["--label", l] for l in labels), []))
        return url
    finally:
        sh("git", "checkout", "-q", "main", check=False)


def open_issue(msg, problems: list[str]) -> str:
    """For emails that don't look like an event at all: let a human look."""
    sender = email.utils.parseaddr(msg.get("From", ""))[1]
    body = (f"An email to the submissions inbox couldn't be read as an event.\n\nFrom: `{sender}`\n\n"
            + "\n".join(f"- {p}" for p in problems)
            + f"\n\n```\nSubject: {msg.get('Subject', '')}\n\n{body_text(msg)[:3000].replace('```', chr(39)*3)}\n```\n"
            "Reply to the sender if it's genuine, then close this issue.")
    if DRY:
        print(f"[dry-run] would open issue for '{msg.get('Subject')}'")
        return "dry-run"
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(body)
    return sh(GH, "issue", "create", "--title", f"Unreadable submission: {msg.get('Subject', '')}"[:100],
              "--body-file", f.name, "--label", "needs-attention")


def main() -> int:
    parishes = load_parishes()
    host = os.environ["IMAP_HOST"]
    port = int(os.environ.get("IMAP_PORT", 993))
    ssl = os.environ.get("IMAP_SSL", "1") == "1"
    imap = (imaplib.IMAP4_SSL if ssl else imaplib.IMAP4)(host, port)
    imap.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
    imap.select(os.environ.get("IMAP_FOLDER", "INBOX"))

    if not DRY:
        sh("git", "fetch", "-q", "origin", "main")
        for name, colour in (("submission", "0e8a16"), ("needs-fixing", "d93f0b"), ("needs-attention", "b60205")):
            sh(GH, "label", "create", name, "--color", colour, "--force", check=False)

    def already_done(key: str) -> bool:
        # Check for a pull request, not just a branch: a run can die between push and PR.
        n = sh(GH, "pr", "list", "--head", f"submission/{key}", "--state", "all", "--json", "number", "--jq", "length")
        return int((n.split() or ["0"])[0]) > 0

    _, data = imap.uid("search", None, "UNSEEN")
    uids = data[0].split()
    print(f"{len(uids)} new email(s)")
    failures = 0
    for uid in uids:
        try:
            _, parts = imap.uid("fetch", uid, "(BODY.PEEK[])")  # PEEK: don't mark read yet
            raw = parts[0][1]
            msg = email.message_from_bytes(raw, policy=policy.default)
            key = hashlib.sha1((msg.get("Message-ID") or raw.decode("latin-1")).encode()).hexdigest()[:10]
            event, problems = parse_submission(body_text(msg), parishes, msg.get("Subject", ""))
            if sum(p.startswith("Missing") for p in problems) >= 2 and msg.get_body(("html",)):
                # Some mail apps send a useless plain-text copy; try the HTML version.
                event, problems = parse_submission(body_text(msg, ("html",)), parishes, msg.get("Subject", ""))

            if not DRY and already_done(key):
                print(f"- {key}: already has a pull request, skipping")
            elif sum(p.startswith("Missing") for p in problems) >= 2:
                print(f"- {key}: not readable as an event → issue {open_issue(msg, problems)}")
            else:
                print(f"- {key}: {event.get('title')!r} → {open_pr(event, problems, msg, key, parishes)}")
            if not DRY:
                imap.uid("store", uid, "+FLAGS", "(\\Seen)")
        except Exception as exc:  # keep going; the run is marked failed at the end
            failures += 1
            print(f"! email uid {uid.decode()}: {exc}", file=sys.stderr)
    imap.logout()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

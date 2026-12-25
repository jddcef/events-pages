"""End-to-end test of the whole email flow, against a throwaway mail server.

Needs: an IMAP server (pymap) and an SMTP sink writing to SENT_MAILDIR
(aiosmtpd), both started by the workflow. Runs scripts/fetch_mail.py three
times with emails and replies in between, and checks what happened.
Everything it publishes it also cancels at the end, so the live site is
left as it was.

Rounds:
 1. submissions: self-publish (text), poster (unknown sender), PDF (listed sender),
    forged sender, missing details, junk
 2. replies: YES, forged YES (ignored), APPROVE TRUST, REJECT, YES
 3. CANCEL every published test event
"""
from __future__ import annotations

import datetime as dt
import email
import imaplib
import io
import json
import mailbox
import os
import subprocess
import sys
import time
from email import policy
from email.message import EmailMessage
from hashlib import sha1

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.environ.get("E2E_RUN_ID", str(int(time.time())))
AUTHSERV = os.environ.get("TRUSTED_AUTHSERV_ID", "mx.test")
SENT = os.environ.get("SENT_MAILDIR", "/tmp/sent")
GH = os.environ.get("GH_BIN", "gh")
failures: list[str] = []

# Dates are always ahead of today, so the test doesn't go stale.
SOON = dt.date.today() + dt.timedelta(days=45)
SAT = SOON + dt.timedelta(days=(5 - SOON.weekday()) % 7)
SUN, NEXT_SUN, LATER = (SAT + dt.timedelta(days=n) for n in (1, 8, 20))


def day(d: dt.date) -> str:
    return f"{d.day} {d:%B %Y}"


def soft(cond: bool, what: str):
    """For results that depend on a free AI model: warn, don't fail."""
    print(("ok   " if cond else "WARN ") + what)
    if not cond:
        print(f"::warning::{what}")


def check(cond: bool, what: str):
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        failures.append(what)
        print(f"::error::{what}")


# ---------------------------------------------------------------- building emails
def auth(domain: str, ok: bool = True) -> str:
    r = "pass" if ok else "fail"
    return f"{AUTHSERV}; dkim={r} header.d={domain}; spf={r}; dmarc={r} header.from={domain}"


def mail(frm, subject, body, *, ok=True, mid, attach=None):
    m = EmailMessage()
    m["Authentication-Results"] = auth(frm.split("@")[-1].rstrip(">"), ok)
    m["From"], m["To"], m["Subject"] = frm, "events@example.org", subject
    m["Message-ID"] = f"<{mid}-{RUN}@test>"
    m.set_content(body)
    for name, ctype, data in attach or []:
        maintype, subtype = ctype.split("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m


def key_of(m) -> str:
    return sha1(m["Message-ID"].encode()).hexdigest()[:10]


def poster_png() -> bytes:
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (1200, 1600), (250, 245, 235))
    d = ImageDraw.Draw(img)
    def f(size):
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()
    d.text((100, 200), "CHRISTMAS CAROLS", fill=(120, 20, 50), font=f(110))
    d.text((100, 340), "BY CANDLELIGHT", fill=(120, 20, 50), font=f(100))
    d.text((100, 700), "St Joseph's Church, Observatory", fill=(30, 30, 30), font=f(56))
    d.text((100, 820), f"Sunday {day(SUN)}", fill=(30, 30, 30), font=f(56))
    d.text((100, 920), "19h00 - 20h30", fill=(30, 30, 30), font=f(56))
    d.text((100, 1300), "All welcome", fill=(80, 80, 80), font=f(44))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def text_pdf(lines: list[tuple[int, str]]) -> bytes:
    """A tiny digital PDF with real text (no OCR needed)."""
    ops, y = ["BT"], 780
    for size, line in lines:
        esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"/F1 {size} Tf 1 0 0 1 72 {y} Tm ({esc}) Tj")
        y -= size + 18
    ops.append("ET")
    stream = "\n".join(ops).encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


# ---------------------------------------------------------------- plumbing
def deliver(*msgs):
    m = imaplib.IMAP4(os.environ["IMAP_HOST"], int(os.environ["IMAP_PORT"]))
    m.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
    for msg in msgs:
        m.append("INBOX", "", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
    m.logout()


def ingest(label: str):
    print(f"\n=== ingest: {label}")
    r = subprocess.run([sys.executable, "scripts/fetch_mail.py"], cwd=ROOT, text=True, capture_output=True)
    print(r.stdout[-6000:], r.stderr[-3000:])
    check(r.returncode == 0, f"ingest ({label}) exits cleanly")


def sent() -> list:
    if not os.path.isdir(SENT):
        return []
    return [email.message_from_bytes(bytes(m), policy=policy.default) for m in mailbox.Maildir(SENT, create=False)]


def sent_to(addr: str, contains: str):
    return [m for m in sent() if addr in m.get("To", "") and contains in m.get("Subject", "")]


def pr(key: str) -> dict:
    out = subprocess.run([GH, "pr", "list", "--head", f"submission/{key}", "--state", "all",
                          "--json", "number,state,title,body"], cwd=ROOT, text=True, capture_output=True).stdout
    prs = json.loads(out or "[]")
    return prs[0] if prs else {}


def reply(to_msg, frm: str, text: str, ok=True, mid=""):
    """Reply to an email the bot sent, as a mail app would."""
    return mail(frm, "Re: " + to_msg["Subject"], f"{text}\n\nOn Sunday, Events wrote:\n> {to_msg['Subject']}",
                ok=ok, mid=mid)


def tidy(keys: list[str]):
    """Close whatever this run left open on GitHub, also when it stopped half-way."""
    for key in keys:
        p = pr(key)
        if p.get("state") == "OPEN":
            subprocess.run([GH, "pr", "close", str(p["number"]), "--delete-branch"], cwd=ROOT)
    out = subprocess.run([GH, "issue", "list", "--label", "needs-attention", "--state", "open", "--limit", "200",
                          "--json", "number,title"], cwd=ROOT, text=True, capture_output=True).stdout
    for issue in json.loads(out or "[]"):
        if any(f"({key})" in issue["title"] for key in keys):
            subprocess.run([GH, "issue", "close", str(issue["number"])], cwd=ROOT)


def untrust(addr: str):
    """Take a test sender back off the parish list on main (APPROVE TRUST adds it)."""
    import re
    subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT, check=True)
    subprocess.run(["git", "checkout", "-q", "-B", "main", "origin/main"], cwd=ROOT, check=True)
    path = os.path.join(ROOT, "data", "parishes.yml")
    text = open(path, encoding="utf-8").read()
    new = re.sub(rf",\s*{re.escape(addr)}(?=[,\]])|{re.escape(addr)},\s*", "", text)
    new = re.sub(rf"(?m)^\s+emails:\s*\[{re.escape(addr)}\]\n", "", new)
    if new != text:
        open(path, "w", encoding="utf-8").write(new)
        subprocess.run(["git", "commit", "-q", "-am", f"Remove test sender {addr} [skip ci]"], cwd=ROOT, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=ROOT, check=True)
        print(f"removed test sender {addr} from the parish list")


# ---------------------------------------------------------------- the test
MARY, PAT = "office@stmarys-rondebosch.example", "secretary@stpatricks-melville.example"
NEWS, CT_ADMIN = "newsletter@stjosephs-obs.example", "admin@capetown-diocese.example"


def main() -> int:
    a = mail(f"St Mary's Office <{MARY}>", "Event submission",
             f"Title: Christmas Market\nParish: St Mary's, Rondebosch\nDate: Sat {day(SAT)}\n"
             "Time: 10h00 - 14h00\nVenue: Parish hall\nDescription: Crafts, food stalls and carols.\n", mid="self")
    b = mail(f"St Joseph's Newsletter <{NEWS}>", "Poster for the website", "Hi, please list the attached. Thanks!",
             mid="poster", attach=[("carols-poster.png", "image/png", poster_png())])
    c = mail(PAT, "Retreat flyer", "See attached flyer.", mid="pdf",
             attach=[("retreat.pdf", "application/pdf", text_pdf(
                 [(30, "Parish Retreat Day"), (18, "St Patrick's, Melville"),
                  (18, f"Sunday {day(NEXT_SUN)}, 8.30am to 3pm"), (14, "Bring a packed lunch.")]))])
    d = mail(f"St Mary's Office <{MARY}>", "Event", "Title: Free iPhone giveaway\nParish: St Mary's Rondebosch\n"
             f"Date: {day(LATER)}\nTime: 12:00\n", ok=False, mid="forged")
    e = mail(PAT, "Event", "Title: Choir practice\nParish: St Patrick's Melville\nTime: 19:00\n", mid="nodate")
    f = mail("promo@spam.example", "Cheap printer ink!!!", "Best prices on toner.", mid="junk")
    g = mail(f"St Mary's Office <{MARY}>", "Carol service",
             f"Hi there!\n\nOur carol service is on Sunday the {NEXT_SUN.day}th of {NEXT_SUN:%B} at half past six in the evening, "
             "in the church hall. Mince pies afterwards, all welcome.\n\nThanks, Mary", mid="freeform")
    try:
        flow(a, b, c, d, e, f, g)
    finally:
        tidy([key_of(m) for m in (a, b, c, d, e, f, g)])
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


def flow(a, b, c, d, e, f, g):
    ka, kb, kc, kd, ke, kg = map(key_of, (a, b, c, d, e, g))
    untrust(NEWS)  # in case an earlier run stopped half-way

    # Round 1: submissions
    deliver(a, b, c, d, e, f, g)
    ingest("round 1: submissions")
    check(pr(ka).get("state") == "OPEN", "self-publish submission opens a PR")
    check(bool(sent_to(MARY, f"Confirm your event: Christmas Market [ref:{ka}]")), "preview emailed to St Mary's")
    pb = pr(kb)
    check(pb.get("state") == "OPEN", "poster submission opens a PR")
    check("carols" in pb.get("title", "").lower(), f"poster title read by OCR (got {pb.get('title')!r})")
    check(bool(sent_to(CT_ADMIN, f"[ref:{kb}]")), "Cape Town admin asked to approve the poster event")
    check(bool(sent_to(NEWS, f"Received: ")), "verified unknown sender gets a 'received' note")
    check(bool(sent_to(PAT, f"Confirm your event: Parish Retreat Day [ref:{kc}]")), "PDF read, preview emailed to St Patrick's")
    check(bool(sent_to(CT_ADMIN, f"[ref:{kd}]")), "forged St Mary's email goes to the admin, not self-publish")
    check(not sent_to(MARY, f"[ref:{kd}]"), "nothing is emailed to the forged address")
    shown = pr(ka).get("body", "") + pb.get("body", "") + pr(kd).get("body", "")
    check(bool(shown) and not any(x in shown for x in (MARY, NEWS, "please list the attached")),
          "pull requests don't show who sent the email or what it said")
    check(bool(sent_to(PAT, f"We couldn't read all of your event")), "missing date: sender asked to resend")
    check("⚠️" in pr(ke).get("title", ""), "missing date: PR marked needs-fixing")
    free = sent_to(MARY, f"[ref:{kg}]")
    check(bool(free), "free-form email gets a preview")
    free_text = free[0].get_content() if free else ""
    soft(f"{NEXT_SUN.day} {NEXT_SUN:%b %Y}" in free_text and "18:30" in free_text,
         "AI read the free-form email (18:30): " + " / ".join(free_text.splitlines()[2:4]))

    # Round 2: replies
    confirm_a = sent_to(MARY, f"[ref:{ka}]")[0]
    confirm_c = sent_to(PAT, f"Confirm your event: Parish Retreat Day")[0]
    approve_b = sent_to(CT_ADMIN, f"[ref:{kb}]")[0]
    approve_d = sent_to(CT_ADMIN, f"[ref:{kd}]")[0]
    deliver(reply(confirm_a, MARY, "Yes, but the time is wrong, it starts at 11h00", mid="r-but-a"),
            reply(confirm_a, "promo@spam.example", "YES", mid="r-stranger-a"))
    ingest("round 2a: unclear and stranger replies")
    check(pr(ka).get("state") == "OPEN", "'Yes, but…' and a stranger's YES publish nothing")
    check(bool(sent_to(MARY, f"Not published yet: Christmas Market [ref:{ka}]")), "sender told it isn't published yet")
    deliver(reply(confirm_a, MARY, "Yes please!", mid="r-yes-a"),
            reply(confirm_c, PAT, "YES", ok=False, mid="r-forged-yes-c"),
            reply(approve_b, CT_ADMIN, "APPROVE TRUST", mid="r-approve-b"),
            reply(approve_d, CT_ADMIN, "Reject", mid="r-reject-d"))
    ingest("round 2: replies")
    check(pr(ka).get("state") == "MERGED", "YES from the submitter publishes")
    check(pr(kc).get("state") == "OPEN", "forged YES is ignored")
    check(pr(kb).get("state") == "MERGED", "APPROVE TRUST publishes")
    check(pr(kd).get("state") == "CLOSED", "REJECT closes")
    check(bool(sent_to(MARY, f"Published: ")), "submitter told it's published")
    subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT)
    parishes = subprocess.run(["git", "show", "origin/main:data/parishes.yml"], cwd=ROOT, text=True,
                              capture_output=True).stdout
    check(NEWS in parishes, "APPROVE TRUST adds the sender to the parish list")

    deliver(reply(confirm_c, PAT, "YES", mid="r-yes-c"))
    ingest("round 2b: genuine YES")
    check(pr(kc).get("state") == "MERGED", "genuine YES publishes the PDF event")

    # Round 3: cancel everything this test published, leaving the site as it was
    published_b = sent_to(NEWS, f"Published: ")
    deliver(reply(confirm_a, MARY, "CANCEL", mid="r-cancel-a"),
            reply(confirm_c, PAT, "cancel", mid="r-cancel-c"),
            reply(published_b[0] if published_b else approve_b, CT_ADMIN, "CANCEL", mid="r-cancel-b"),
            reply(sent_to(PAT, "couldn't read")[0], PAT, "CANCEL", mid="r-cancel-e"),
            *([reply(free[0], MARY, "CANCEL", mid="r-cancel-g")] if free else []))
    ingest("round 3: cancellations")
    check(bool(sent_to(MARY, f"Removed [ref:{ka}]")), "CANCEL after publishing removes it")
    subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT)
    tree = subprocess.run(["git", "ls-tree", "-r", "--name-only", "origin/main", "events/"], cwd=ROOT, text=True,
                          capture_output=True).stdout
    check("christmas-market" not in tree and "parish-retreat-day" not in tree and "carols" not in tree,
          "cancelled events are gone from main")
    check(pr(ke).get("state") == "CLOSED", "CANCEL before publishing closes the PR")
    check(pr(kg).get("state") in ("CLOSED", ""), "free-form test event cancelled")

    untrust(NEWS)


if __name__ == "__main__":
    sys.exit(main())

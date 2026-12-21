"""Sending email, and checking that a received email really came from its sender.

Sending (SMTP) settings, as repository secrets:
  SMTP_HOST            no SMTP_HOST = no emails sent (pull requests only)
  SMTP_PORT            default 465
  SMTP_SECURITY        ssl (default) | starttls | none
  SMTP_USER / SMTP_PASSWORD   default to IMAP_USER / IMAP_PASSWORD
  MAIL_FROM            default IMAP_USER
  SMTP_AUTH            0 = don't log in (local testing only)

Authenticity: your mail host stamps every incoming email with an
`Authentication-Results` header saying whether DKIM/DMARC passed. Senders can
add fake ones, so only the header stamped by YOUR host counts:
  TRUSTED_AUTHSERV_ID  e.g. mx.google.com (look at the first
                       Authentication-Results header of any received email)
Without it, no sender counts as verified and everything goes to admins.
"""
from __future__ import annotations

import email.utils
import os
import re
import smtplib
from email.message import EmailMessage

BOT_HEADER = "X-Parish-Events-Bot"


def enabled() -> bool:
    return bool(os.environ.get("SMTP_HOST"))


def from_address() -> str:
    return os.environ.get("MAIL_FROM") or os.environ.get("IMAP_USER", "events@localhost")


def send(to: list[str], subject: str, body: str, in_reply_to: str | None = None) -> bool:
    """Send a plain-text email. Returns False (and sends nothing) if SMTP isn't set up."""
    to = sorted({t for t in to if t})
    if not enabled() or not to:
        return False
    msg = EmailMessage()
    msg["From"] = from_address()
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=from_address().split("@")[-1])
    msg["Auto-Submitted"] = "auto-generated"   # tells mail servers not to auto-reply
    msg[BOT_HEADER] = "1"
    if in_reply_to:
        msg["In-Reply-To"] = msg["References"] = in_reply_to
    msg.set_content(body)

    host, port = os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 465))
    security = os.environ.get("SMTP_SECURITY", "ssl")
    cls = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    with cls(host, port, timeout=60) as s:
        if security == "starttls":
            s.starttls()
        if os.environ.get("SMTP_AUTH", "1") == "1":
            s.login(os.environ.get("SMTP_USER") or os.environ["IMAP_USER"],
                    os.environ.get("SMTP_PASSWORD") or os.environ["IMAP_PASSWORD"])
        s.send_message(msg)
    return True


def sender(msg) -> str:
    return email.utils.parseaddr(str(msg.get("From", "")))[1].lower()


def _aligned(domain: str, from_domain: str) -> bool:
    domain, from_domain = domain.lower().lstrip("@"), from_domain.lower()
    return domain == from_domain or from_domain.endswith("." + domain) or domain.endswith("." + from_domain)


def _split_results(header: str) -> list[str] | None:
    """Split an Authentication-Results header at its real semicolons, without comments or quoted text.

    Parts of this header (such as the envelope sender) are chosen by whoever
    sent the email, and may be written to look like a passing result. A
    semicolon inside a comment or quotes, a quote inside a comment, or
    anything left unclosed is suspicious: returns None (= don't trust it).
    """
    out, depth, quoted, skip = [""], 0, False, False
    for c in header:
        if skip:
            skip = False
        elif c == "\\" and (depth or quoted):
            skip = True
        elif quoted:
            if c == ";":
                return None
            quoted = c != '"'
        elif depth:
            if c in ';"':
                return None
            depth += {"(": 1, ")": -1}.get(c, 0)
        elif c == '"':
            quoted = True
            out[-1] += "_"  # keep a stand-in, so quoted text can never join up with its neighbours
        elif c == "(":
            depth = 1
            out[-1] += " "
        elif c == ")":
            return None
        elif c == ";":
            out.append("")
        else:
            out[-1] += c
    return None if quoted or depth else [re.sub(r"\s+", " ", p).strip() for p in out]


def verified(msg) -> tuple[bool, str]:
    """(True, why) if the receiving mail host says this email passed DMARC or aligned DKIM."""
    trusted = [t.strip().lower() for t in os.environ.get("TRUSTED_AUTHSERV_ID", "").split(",") if t.strip()]
    if not trusted:
        return False, "sender checks not configured (TRUSTED_AUTHSERV_ID)"
    froms = msg.get_all("From") or []
    if len(froms) != 1 or len(email.utils.getaddresses([str(froms[0])])) != 1:
        return False, "failed the sender check (needs exactly one From address)"
    from_domain = sender(msg).rpartition("@")[2]
    if not from_domain:
        return False, "failed the sender check (no From address)"
    for header in msg.get_all("Authentication-Results") or []:  # topmost first = stamped last = ours
        header = re.sub(r"\s+", " ", str(header)).strip()
        if (re.split(r"[\s;(]", header, maxsplit=1)[0]).lower() not in trusted:
            continue
        parts = _split_results(header)
        if parts is None:
            return False, "failed the sender check (unclear Authentication-Results)"
        # Only a result at the START of its own section counts, e.g. "dmarc=pass header.from=x".
        dmarc = [p for p in parts[1:] if re.match(r"dmarc\s?=", p, re.I)]
        if dmarc:
            m = re.fullmatch(r"dmarc\s?=\s?pass\b.*?\sheader\.from=([\w.-]+)(?:\s.*)?", dmarc[0], re.I)
            if len(dmarc) == 1 and m and _aligned(m.group(1), from_domain):
                return True, "DMARC passed"
            if len(dmarc) > 1 or re.match(r"dmarc\s?=\s?fail\b", dmarc[0], re.I):
                return False, "failed the sender check (DMARC)"
        for p in parts[1:]:
            if re.match(r"dkim\s?=\s?pass\b", p, re.I):
                for m in re.finditer(r"\sheader\.(?:d=|i=[^\s@]*@)([\w.-]+)(?=\s|$)", p, re.I):
                    if _aligned(m.group(1), from_domain):
                        return True, "DKIM passed"
        return False, "failed the sender check (DKIM/DMARC)"
    return False, "no sender check result from our mail host"

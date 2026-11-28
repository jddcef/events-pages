"""Deliver test submissions into the local IMAP inbox (via IMAP APPEND)."""
import hashlib
import imaplib
import os
import sys
import time
from email.message import EmailMessage

def msg(frm, subject, body, html=None, mid=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, "events@example.org", subject
    m["Message-ID"] = mid or f"<{hashlib.sha1((subject + body).encode()).hexdigest()[:12]}@test>"  # stable across runs
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")
    return m

TESTS = {
 "good": msg("St Mary's Office <office@stmarys-rondebosch.example>", "Event submission",
   """Title: Christmas Market
Parish: St Mary's, Rondebosch
Date: Sat 12 December
Time: 10h00
End: 14h00
Venue: Parish hall
Contact: Mary, 082 000 0000
Description: Crafts, food stalls and carols.
All proceeds to the soup kitchen.

--
St Mary's Parish Office
""", mid="<good-1@test>"),

 "html_unknown_sender": msg("someone@gmail.example", "New event: Confirmation retreat",
   "(html only client)", mid="<html-2@test>",
   html="""<div><b>Parish:</b> Christ the King Soweto</div><div><b>Date:</b> 2027-02-20</div>
<div><b>Time:</b> 8:30 am</div><div><b>Details:</b> Day retreat for confirmation candidates &amp; sponsors.</div>"""),

 "unknown_parish": msg("office@example.org", "Event", """Title: Family Braai
Parish: St Bartholomew's, Atlantis
Date: 31/01/2027
Time: 1pm
"""),

 "junk": msg("promo@spam.example", "Cheap printer ink!!!", "Best prices on toner, click here."),

 "reply_quoted": msg("secretary@stpatricks-melville.example", "Re: event listing", """Title: New Year's Day Mass
Parish: St Patrick's Melville
Date: 1 January 2027
Time: 09:00

On Mon, 23 Nov 2026, Events wrote:
> Please send your event in this format:
> Title: ...
"""),
}

if __name__ == "__main__":
    names = sys.argv[1:] or list(TESTS)
    m = imaplib.IMAP4(os.environ.get("IMAP_HOST", "127.0.0.1"), int(os.environ.get("IMAP_PORT", 1143)))
    m.login(os.environ.get("IMAP_USER", "events"), os.environ.get("IMAP_PASSWORD", "secret"))
    for n in names:
        m.append("INBOX", "", imaplib.Time2Internaldate(time.time()), TESTS[n].as_bytes())
        print("delivered", n)
    m.logout()

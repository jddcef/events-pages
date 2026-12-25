"""Fast checks with no network: sender check, approvals, reading of dates, posters, and the site build.

Run: python tests/test_unit.py
"""
import datetime as dt
import email
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from email import policy
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.update(TRUSTED_AUTHSERV_ID="mx.test", OCR_STUB_DIR="/nonexistent", MAIL_FROM="events@example.org")
for name in ("OPENROUTER_API_KEY", "AI_STUB", "DRY_RUN"):
    os.environ.pop(name, None)
import common  # noqa: E402
import fetch_mail as fm  # noqa: E402
import mailer  # noqa: E402
import ocr  # noqa: E402

PARISHES = {"st-marys-rondebosch": {"id": "st-marys-rondebosch", "name": "St Mary's", "place": "Rondebosch",
                                    "diocese": "cape-town", "emails": ["office@parish.example"]}}
DIOCESES = {"cape-town": {"id": "cape-town", "name": "Cape Town", "admins": ["admin@diocese.example"]}}
YEAR = dt.date.today().year + 1
EVENT = f"Title: Fete\nParish: St Mary's, Rondebosch\nDate: 20 March {YEAR}\nTime: 10:00\n"
KEY = "aaaaaaaaaa"


def reparse(m) -> email.message.EmailMessage:
    return email.message_from_bytes(m.as_bytes(), policy=policy.default)


def mail(frm, subject, body, auth=None):
    m = EmailMessage()
    d = frm.split("@")[-1].rstrip(">")
    m["Authentication-Results"] = auth or f"mx.test; dkim=pass header.d={d}; dmarc=pass header.from={d}"
    m["From"], m["Subject"], m["Message-ID"] = frm, subject, "<x@y>"
    m.set_content(body)
    return reparse(m)


def picture(w, h, fmt="PNG", colour="red", **kw):
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(b, fmt, **kw)
    return b.getvalue()


class SenderCheck(unittest.TestCase):
    def ok(self, auth, frm="office@parish.example"):
        return mailer.verified(mail(frm, "x", "y", auth))[0]

    def test_genuine(self):
        for a in ["mx.test; dmarc=pass header.from=parish.example",
                  "mx.test; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=parish.example",
                  "mx.test 1; spf=pass (mx.test: domain of office@parish.example designates 1.2.3.4) "
                  "smtp.mailfrom=office@parish.example; dkim=pass header.i=@parish.example header.s=s1 header.b=\"ab/c\"",
                  "mx.test; dkim=pass (2048-bit key) header.d=parish.example header.i=@parish.example",
                  "mx.test; dkim=fail header.d=other.example; dkim=pass header.d=mail.parish.example"]:
            self.assertTrue(self.ok(a), a)

    def test_forged(self):
        d = "parish.example"
        for a in [f"mx.test; spf=pass smtp.mailfrom=dmarc=pass@evil.example; dkim=none; dmarc=fail header.from={d}",
                  "mx.test; spf=pass smtp.mailfrom=dmarc=pass@evil.example",
                  f'mx.test; spf=pass smtp.mailfrom="dkim=pass header.d={d}"@evil.example',
                  f'mx.test; spf=pass smtp.mailfrom="x;dmarc=pass header.from={d}"@evil.example',
                  f'mx.test; spf=pass (domain of "a);dmarc=pass header.from={d};x=("@evil.example ok) smtp.mailfrom=x',
                  f"mx.test; dmarc=pass header.from={d}; dmarc=fail header.from={d}",
                  "mx.test; dmarc=pass", "mx.test; dmarc=pass header.from=evil.example",
                  "mx.test; dkim=pass header.d=evil.example", f"other.host; dmarc=pass header.from={d}",
                  f"mx.test; dkim=fail (dkim=pass header.d={d}) header.d={d}"]:
            self.assertFalse(self.ok(a), a)

    def test_two_from_addresses(self):
        self.assertFalse(self.ok("mx.test; dmarc=pass header.from=parish.example",
                                 "office@parish.example, evil@evil.example"))


class Box:
    """Stands in for the mailbox: remembers who sent each submission."""

    def __init__(self):
        self.senders = {}

    def add(self, msg) -> str:
        mark = f"mark{len(self.senders)}"
        self.senders[mark] = mailer.sender(msg)
        return mark

    def sender(self, meta) -> str:
        return self.senders.get(meta.get("mail"), "")


class Flow(unittest.TestCase):
    """handle_submission / handle_reply with git and GitHub replaced by a recorder."""

    def setUp(self):
        self.calls, self.issues, self.prs, self.sent, self.files = [], [], [], [], {}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        def sh(*cmd, check=True):
            self.calls.append(cmd)
            if cmd[:3] == (fm.GH, "pr", "list"):
                return json.dumps([p for p in self.prs if p["headRefName"] == cmd[4]])
            if cmd[:2] == ("git", "add"):
                self.files.update({f: (self.root / f).read_bytes() for f in cmd[2:]})
            if cmd[:2] == ("git", "show"):
                return self.files[cmd[2].split(":", 1)[1]].decode()
            return ""

        def gh_file(*args, body):
            if args[0] == "issue":
                self.issues.append(body)
            else:
                self.prs.append({"number": 7, "state": "OPEN", "title": args[args.index("--title") + 1], "body": body,
                                 "url": "u/7", "headRefName": args[args.index("--head") + 1], "isCrossRepository": False})
            return "u/7"
        self.mail_down, self.box = False, Box()

        def send(to, subject, body, **kw):
            if self.mail_down:
                raise OSError("mail server down")
            self.sent.append((to, subject, body))
        for target, new in ((fm, {"sh": sh, "gh_file": gh_file, "ROOT": self.root}),
                            (common, {"ROOT": self.root, "EVENTS": self.root / "events"}), (mailer, {"send": send})):
            p = mock.patch.multiple(target, **new)
            p.start()
            self.addCleanup(p.stop)

    def submit(self, msg, key=KEY):
        report = []
        fm.handle_submission(msg, key, self.box.add(msg), PARISHES, DIOCESES, report)
        return report

    def reply(self, frm, text, key=KEY):
        msg, report = mail(frm, f"Re: x [ref:{key}]", text), []
        cmd, clear = fm.command(msg)
        rebuilt = fm.handle_reply(msg, key, cmd, clear, PARISHES, DIOCESES, report, self.box)
        return rebuilt, report

    def ran(self, *words):
        return [c for c in self.calls if all(w in c for w in words)]

    def test_publish_and_cancel(self):
        self.submit(mail("office@parish.example", "x", EVENT))
        self.assertIn("Confirm your event: Fete", self.sent[0][1])
        self.assertTrue(self.reply("office@parish.example", "Yes please, thanks!\n\nKind regards\nMary\n08:00-13:00")[0])
        self.assertTrue(self.ran("pr", "merge"))

    def test_nothing_private_is_written_to_github(self):
        private = ("office@parish.example", "someone@home.example", "Mary Secret", "please keep this quiet", "sick-list")
        body = f"{EVENT}Description: Cake\n\nHello\n-- \nplease keep this quiet, Mary Secret, someone@home.example\n"
        for frm, text in (("office@parish.example", body), ("someone@home.example", body),
                          ("someone@home.example", "please keep this quiet, Mary Secret"),
                          ("someone@home.example", EVENT.replace("Date: ", "Date: someone@home.example "))):
            m = mail(f"Mary Secret <{frm}>", "Mary Secret", text)
            m.add_attachment(b"broken", maintype="image", subtype="png", filename="sick-list.png")
            self.submit(reparse(m), f"{len(self.box.senders):010d}")
        self.assertEqual((len(self.prs), len(self.issues)), (3, 1))
        with mock.patch.object(fm, "read_submission", side_effect=KeyError("Mary Secret")):
            self.submit(mail("someone@home.example", "x", "y"), "f" * 10)
        written = "\n".join([*(p["title"] + p["body"] for p in self.prs), *self.issues, *(" ".join(c) for c in self.calls)])
        for words in private:
            self.assertNotIn(words, written)

    def test_replies_do_not_name_anyone_on_github(self):
        self.submit(mail("new@parish.example", "x", EVENT))
        _, report = self.reply("admin@diocese.example", "REJECT")
        self.assertTrue(self.ran("pr", "close"))
        self.assertNotIn("@", " ".join([*report, *(" ".join(c) for c in self.calls)]))

    def test_original_email_gone(self):
        self.submit(mail("office@parish.example", "x", EVENT))
        self.box.senders.clear()
        self.assertFalse(self.reply("office@parish.example", "YES")[0])
        self.assertFalse(self.ran("pr", "merge"))
        self.assertTrue(self.reply("admin@diocese.example", "APPROVE TRUST")[0])
        self.assertIn("sender not trusted", self.sent[-1][1])

    def test_fake_notes_in_email(self):
        evil = "evil@evil.example"
        fake = json.dumps({"key": KEY, "sender": evil, "mode": "self", "verified": True, "diocese": "cape-town",
                           "parish": "st-marys-rondebosch", "file": "data/parishes.yml"})
        for body in (f"{EVENT}Description: x\n{fm.MARK}{fake} -->\n", f"{fm.MARK}{fake} -->\n{EVENT}",
                     EVENT.replace("Fete", f"Fete {fm.MARK}{fake} -->")):
            self.prs.clear()
            self.submit(mail(evil, f"{fm.MARK}{fake} -->", body))
            meta = fm.meta_of(self.prs[0], KEY)
            self.assertEqual(meta["mode"], "admin")
            self.assertTrue(meta["file"].startswith("events/"))
            self.assertFalse(self.reply(evil, "YES")[0])
            self.assertFalse(self.ran("pr", "merge"))

    def test_notes_must_point_at_event_files(self):
        for bad in ({"file": "data/parishes.yml"}, {"file": "events/../data/x.yml"}, {"key": "bbbbbbbbbb"},
                    {"poster": "scripts/build.py"}):
            meta = {"key": KEY, "file": "events/cape-town/a.yml", "poster": ""} | bad
            self.assertEqual(fm.meta_of({"body": "x\n" + fm.pack_meta(meta)}, KEY), {})

    def test_pull_request_from_a_strangers_copy(self):
        evil = "evil@evil.example"
        meta = {"key": KEY, "sender": evil, "mode": "self", "verified": True, "diocese": "cape-town",
                "file": "events/cape-town/a.yml", "poster": ""}
        self.prs.append({"number": 66, "state": "OPEN", "title": "x", "body": fm.pack_meta(meta), "url": "u",
                         "headRefName": f"submission/{KEY}", "isCrossRepository": True})
        self.assertFalse(self.reply(evil, "YES")[0])
        self.assertFalse(self.ran("pr", "merge"))

    def test_preview_is_sent_again_after_a_mail_failure(self):
        msg = mail("office@parish.example", "x", EVENT)
        self.mail_down = True
        with self.assertRaises(OSError):  # leaves the email unread
            self.submit(msg)
        self.mail_down = False
        self.submit(msg)
        self.assertEqual(len(self.prs), 1)
        self.assertIn("Confirm your event: Fete", self.sent[0][1])
        self.assertIn("10:00", self.sent[0][2])

    def test_published_even_if_the_thank_you_fails(self):
        self.submit(mail("office@parish.example", "x", EVENT))
        self.mail_down = True
        self.assertTrue(self.reply("office@parish.example", "YES")[0])

    def test_yes_but(self):
        self.submit(mail("office@parish.example", "x", EVENT))
        for text in ("Yes but the time is wrong, should be 7pm", "Yes, please change the date to the 14th", "Yes?",
                     "YES\n\nThe start is 11h00 though", "No, that's wrong", "Yes\nPlease add a poster"):
            self.assertFalse(self.reply("office@parish.example", text)[0], text)
            self.assertIn("Not published yet", self.sent[-1][1], text)
        self.assertFalse(self.ran("pr", "merge"))
        n = len(self.sent)
        self.reply("evil@evil.example", "Yes but no")
        self.assertEqual(len(self.sent), n, "strangers get no answer")

    def test_clear_yes(self):
        for text in ("YES", "Yes please", "yes, looks good. Thank you!", "Hi,\n\nYes", "*Yes*\n\nMary Smith\n021 555 1234",
                     "Yes\n\nOn Mon, 21 Dec 2026 at 23:00, Events <events@example.org>\nwrote:\n> change 10:00",
                     "Yes\n\nFrom: Events\nSent: 21 December 2026 23:00\nIf something is wrong, don't reply"):
            self.assertEqual(fm.command(mail("a@b.example", "x", text)), ("YES", True), text)
        for text, cmd in (("Approve trust", "APPROVE TRUST"), ("APPROVE + TRUST", "APPROVE TRUST"), ("Approve", "APPROVE"),
                          ("CANCEL, the date has changed", "CANCEL"), ("Reject", "REJECT")):
            self.assertEqual(fm.command(mail("a@b.example", "x", text)), (cmd, True), text)

    def test_same_event_twice_keeps_both(self):
        first, second = "1" * 10, "2" * 10
        self.submit(mail("office@parish.example", "x", EVENT), first)
        path = self.root / fm.meta_of(self.prs[0], first)["file"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("title: Fete")
        self.submit(mail("office@parish.example", "x", EVENT), second)
        self.assertNotEqual(fm.meta_of(self.prs[0], first)["file"], fm.meta_of(self.prs[1], second)["file"])
        self.assertNotIn("PLEASE NOTE", self.sent[0][2])
        self.assertIn("PLEASE NOTE", self.sent[1][2])

    def test_unknown_text_encoding(self):
        raw = b"From: a@b.example\nSubject: x\nMessage-ID: <1@b>\nContent-Type: text/plain; charset=foo-8\n\n" + EVENT.encode()
        self.submit(email.message_from_bytes(raw, policy=policy.default))
        self.assertEqual(len(self.prs), 1)

    def test_unreadable_email_becomes_an_issue(self):
        with mock.patch.object(fm, "read_submission", side_effect=KeyError("boom")):
            self.submit(mail("a@b.example", "x", "y"))
        self.assertEqual(len(self.issues), 1)


class FakeImap:
    """Just enough IMAP for Originals. `uid_last` puts the UID after the text, as some servers do."""

    def __init__(self, raws, uid_last=False):
        self.raws, self.uid_last = raws, uid_last

    def uid(self, what, which, query):
        if what == "search":
            return "OK", [b" ".join(str(u).encode() for u in self.raws)]
        out = []
        for u in map(int, which.split(",")):
            raw = self.raws[u]
            if "HEADER.FIELDS" in query:
                raw = b"".join(x + b"\r\n" for x in raw.split(b"\r\n") if x.lower().startswith(b"message-id")) + b"\r\n"
            tag = f"UID {u}".encode()
            out += [(b"1 (BODY[] {9}", raw), b" " + tag + b")"] if self.uid_last else [(b"1 (" + tag + b" BODY[] {9}", raw), b")"]
        return "OK", out


class FindingTheSender(unittest.TestCase):
    def test_lookup(self):
        first = b"From: A <a@b.example>\r\nMessage-ID: <1@b>\r\n\r\nhi"
        copycat = first.replace(b"a@b", b"evil@evil")
        no_id = b"From: c@d.example\r\n\r\nhi"
        for last in (False, True):
            box = fm.Originals(FakeImap({9: copycat, 3: first, 5: no_id}, last))
            for raw, want in ((first, "a@b.example"), (no_id, "c@d.example"), (b"Message-ID: <2@b>\r\n\r\n", "")):
                ident = fm.mail_id(email.message_from_bytes(raw, policy=policy.default), raw)
                self.assertEqual(box.sender({"mail": fm.fingerprint(ident)}), want)
            self.assertEqual(box.sender({}), "")


class Settings(unittest.TestCase):
    def run_with(self, **env):
        with mock.patch.dict(os.environ, {"IMAP_HOST": "", "IMAP_USER": "", "IMAP_PASSWORD": ""} | env):
            return fm.main()

    def test_no_mailbox_yet_is_not_a_failure(self):
        self.assertEqual(self.run_with(), 0)

    def test_half_a_mailbox_is(self):
        self.assertEqual(self.run_with(IMAP_HOST="mail.example"), 1)


class Reading(unittest.TestCase):
    def test_times(self):
        for s, want in {"18h30": ("18:30", None), "18h30 - 20h00": ("18:30", "20:00"), "6pm-8pm": ("18:00", "20:00"),
                        "6-8pm": ("18:00", "20:00"), "11-1pm": ("11:00", "13:00"), "18:00 to 20:00": ("18:00", "20:00"),
                        "18h": ("18:00", None), "18h30 for 19h00": ("18:30", None), "6 p.m.": ("18:00", None),
                        "Noon": ("12:00", None), "8.30am to 3pm": ("08:30", "15:00"), "25:00": (None, None),
                        "6": (None, None), "after Mass": (None, None)}.items():
            t = common.parse_times(s)
            self.assertEqual((t.get("time"), t.get("end_time")), want, s)

    def test_dates(self):
        for s, want in {"Sunday 13 December 2026": ("2026-12-13", None, None), "13/12/2026": ("2026-12-13", None, None),
                        "13-15 December 2026": ("2026-12-13", "2026-12-15", None),
                        "Fri 13th to Sun 15th November 2026": ("2026-11-13", "2026-11-15", None),
                        "30 January - 2 February 2027": ("2027-01-30", "2027-02-02", None),
                        "30 December - 2 January 2027": ("2026-12-30", "2027-01-02", None),
                        "13/12/2026 - 15/12/2026": ("2026-12-13", "2026-12-15", None),
                        "13 & 14 Dec 2026": ("2026-12-13", "2026-12-14", None),
                        "13 & 20 Dec 2026": (None, None, None),
                        "13 December 2026 at 18h30": ("2026-12-13", None, "18:30"),
                        "13 December 2026, 6pm": ("2026-12-13", None, "18:00"),
                        "2026-12-13": ("2026-12-13", None, None), "soon": (None, None, None)}.items():
            w = common.parse_when(s)
            self.assertEqual((w.get("date"), w.get("end_date"), w.get("time")), want, s)

    def read(self, body, **kw):
        return common.parse_submission(body, PARISHES, "x", **kw)

    def test_typed_ranges(self):
        e, problems = self.read(f"Title: Camp\nParish: St Mary's, Rondebosch\nDate: 13-15 March {YEAR}\nTime: 18h30 - 20h00\n")
        self.assertEqual(problems, [])
        self.assertEqual((e["date"], e["end_date"], e["time"], e["end_time"]),
                         (f"{YEAR}-03-13", f"{YEAR}-03-15", "18:30", "20:00"))

    def test_from_and_to_times_are_not_a_forward(self):
        body = f"From: 10:00\nTo: 12:00\nDate: 20 March {YEAR}\nTitle: Fete\nParish: St Mary's, Rondebosch\n"
        self.assertEqual(self.read(body)[0]["date"], f"{YEAR}-03-20")

    def test_poster_range(self):
        ex = ocr.Extract(text=f"PARISH CAMP\nSt Mary's Rondebosch\n13-15 March {YEAR}\n18h30 to 20h00")
        e, _ = self.read("see attached", extracts=[ex])
        self.assertEqual((e["date"], e["end_date"], e["time"], e["end_time"]),
                         (f"{YEAR}-03-13", f"{YEAR}-03-15", "18:30", "20:00"))

    def test_forwarded(self):
        gmail = f"---------- Forwarded message ---------\nFrom: Joe <j@x.example>\nDate: {YEAR}-01-05\nSubject: Fete\nTo: <a@b.example>\n\n\n"
        outlook = f"________________________________\nFrom: Joe\nSent: Monday\nTo: Mary\nDate: {YEAR}-01-05\nSubject: Fete\n\n"
        apple = f"Begin forwarded message:\n\nFrom: Joe <j@x.example>\n\nSubject: Fete\n\nDate: {YEAR}-01-05\n\nTo: a@b.example\n\n"
        for name, head in (("gmail", gmail), ("outlook", outlook), ("apple", apple)):
            for body in ("Please list this.\n\n" + head + EVENT, EVENT + "\n" + head + "older text\n"):
                e, problems = self.read(body)
                self.assertEqual((e["date"], problems), (f"{YEAR}-03-20", []), name)


class Posters(unittest.TestCase):
    def test_pasted_into_text(self):
        m = EmailMessage()
        m.set_content("t")
        m.add_alternative('<p>t</p><img src="cid:p">', subtype="html")
        m.get_payload()[1].add_related(picture(900, 1200), "image", "png", cid="<p>")
        self.assertEqual([bool(x.original) for x in ocr.from_attachments(reparse(m))], [True])

    def test_signature_logo(self):
        m = EmailMessage()
        m.set_content('<img src="cid:l">', subtype="html")
        m.add_related(picture(800, 260), "image", "png", cid="<l>", filename="image001.png")
        got = ocr.from_attachments(reparse(m))
        self.assertFalse(any(x.original for x in got))
        self.assertIn("logo", got[0].note)

    def test_poster_beats_logo(self):
        m = EmailMessage()
        m.set_content("t")
        m.add_attachment(picture(600, 600), maintype="image", subtype="png", filename="crest.png", disposition="inline")
        m.add_attachment(picture(800, 1200, colour="blue"), maintype="image", subtype="png", filename="poster.png")
        self.assertIn("poster.png", ocr.from_attachments(reparse(m))[0].note)

    def test_sideways_phone_photo(self):
        from PIL import Image
        exif = Image.Exif()
        exif[0x0112] = 6
        x = ocr.from_image(picture(1200, 800, "JPEG", exif=exif), "p.jpg")
        self.assertEqual((Image.open(io.BytesIO(x.poster_jpeg)).size, x.ext), ((800, 1200), "jpg"))


class Build(unittest.TestCase):
    def test_one_bad_file_does_not_stop_the_site(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for part in ("scripts", "site", "data", "events"):
                shutil.copytree(ROOT / part, root / part)
            (root / "data/parishes.yml").write_text(
                "- {id: good, name: St Good, place: Town, diocese: cape-town, lat: -33.9, lng: 18.4}\n"
                "- {id: noplace, name: St Lost, place: Town, diocese: cape-town}\n"
                "- {id: odd, name: St Odd, place: Town, diocese: nowhere, lat: 1, lng: 1}\n")
            shutil.rmtree(root / "events")
            folder = root / "events/cape-town"
            folder.mkdir(parents=True)
            head = f"diocese: cape-town\ndate: {YEAR}-03-01\n"
            for name, text in {"good": f"title: Fine\nparish: good\n{head}time: 10:00\n",
                               "number": f"title: 2027\nparish: good\n{head}", "noplace": f"title: Lost\nparish: noplace\n{head}",
                               "colon": "title: Fete: big day\nparish: good\n", "empty": "", "list": "- a\n",
                               "odd": f"title: Odd\nparish: odd\ndiocese: nowhere\ndate: {YEAR}-03-01\n",
                               "time": f"title: T\nparish: good\n{head}time: '99:99'\n"}.items():
                (folder / f"{name}.yml").write_text(text)
            (folder / "binary.yml").write_bytes(b"\xff\xfe\x00")
            r = subprocess.run([sys.executable, "scripts/build.py"], cwd=root, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            built = {p.name for p in (root / "_site/e").iterdir()}
            self.assertEqual(built, {"good", "number", "noplace"})
            self.assertEqual({e["id"] for e in json.loads((root / "_site/events.json").read_text())}, {"good", "number"})
            self.assertIn("6 skipped", r.stdout)
            self.assertIn("to the events inbox.", (root / "_site/index.html").read_text())
            subprocess.run([sys.executable, "scripts/build.py"], cwd=root, capture_output=True, check=True,
                           env=os.environ | {"SUBMIT_EMAIL": "events@parish.example"})
            self.assertIn('<a href="mailto:events@parish.example">events@parish.example</a>',
                          (root / "_site/index.html").read_text())


if __name__ == "__main__":
    unittest.main()

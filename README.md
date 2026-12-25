# Parish Events

A static events site for parishes, run on GitHub plus one mailbox. Parishes email their events (typed details, a poster photo or a PDF), confirm a preview by replying YES, and the site rebuilds itself.

```
email / poster / PDF ──► mailbox ──(scheduled Action)──► pull request ──► YES from the parish, or APPROVE from an admin ──► site rebuilds ──► GitHub Pages
```

## How submissions are handled

| Sender | What happens |
| --- | --- |
| Listed parish address, passes the sender check, nothing missing | Preview emailed to the sender. **YES** publishes it. |
| Listed parish, but the reply is more than a plain yes ("Yes, but…") | Nothing is published; the sender is asked again. |
| Anyone else (new address, or failed the sender check) | Preview emailed to that diocese's admins. **APPROVE** publishes, **APPROVE TRUST** also lets that sender self-publish from now on, **REJECT** turns it down. |
| Details missing or unclear | Pull request marked needs-fixing; a verified sender is asked to resend. |
| Not an event (spam etc.) | An issue for a human to look at, without the email's text. No reply is sent. |

Replying **CANCEL** (submitter or admin) closes a pending event or takes a published one off the site. Every email and pull request carries a `[ref:…]` code that links the replies to the event.

**Posters and PDFs:** digital PDFs are read directly. Images and scanned PDFs go to [OCR.space](https://ocr.space/ocrapi) (free tier: 25,000 a month, 1 MB per file, so photos are shrunk first). An AI model (via OpenRouter) then picks out title, date, time, parish and venue from the email text, the OCR text and the poster image; simple rules fill anything it misses, and fields typed in the template always win. The instructions are in `prompts/extract-event.md`, shared by any future PHP or WordPress version. The poster is shown on the event page.

**Sender check:** email "From" addresses are easy to forge, so self-publishing needs the sender to pass DKIM/DMARC, as stamped by *your* mail host in the `Authentication-Results` header. Forged mail falls back to admin approval and is never replied to.

## Repository secrets

| Secret | Needed for |
| --- | --- |
| `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD` | Reading the mailbox (required) |
| `SMTP_HOST` (+ optional `SMTP_PORT` default 465, `SMTP_SECURITY` ssl/starttls, `SMTP_USER` and `SMTP_PASSWORD` if they differ from the IMAP ones, `MAIL_FROM`) | Sending previews and approval emails. Without it, approval happens in pull requests only. |
| `TRUSTED_AUTHSERV_ID` | The sender check: your mail host's name as it appears first in `Authentication-Results`, e.g. `mx.google.com` |
| `OCR_SPACE_API_KEY` | Reading posters and scanned PDFs |
| `OPENROUTER_API_KEY` | AI reading of free-form emails and posters (optional). Models in order: `nvidia/nemotron-nano-12b-v2-vl:free`, then `openrouter/free`; override with an `AI_MODELS` variable. |

Under **Variables** (not secrets), set `SUBMIT_EMAIL` to the address parishes should send events to: every page shows it.

Until the three `IMAP_*` secrets are set, the mailbox check does nothing and only leaves a warning.

Also: Settings → Pages → Source **GitHub Actions**, and Settings → Actions → General → **Allow GitHub Actions to create and approve pull requests**.

## Data

- `data/dioceses.yml`: dioceses and their `admins` (email addresses).
- `data/parishes.yml`: parishes with coordinates and the `emails` allowed to self-publish. APPROVE TRUST adds to this automatically.
- `events/<diocese>/*.yml`: one file per event (+ `.jpg` poster). Edited by the bot; people can fix them in pull requests.

## Workflows

- **Ingest submissions:** scheduled hourly, but GitHub often runs it only a few times a day, so replies can take hours (start it by hand from the Actions tab if it is urgent); reads mail, opens PRs, sends emails, merges on YES/APPROVE, then starts the build.
- **Build and publish:** on every change to `main`, and nightly so finished events move to the archive.
- **End-to-end test:** runs the whole flow against a throwaway mail server on the runner (real PRs, real OCR), checks 32 outcomes, cancels everything it published, and closes the issue and any pull requests it opened. Run it from the Actions tab after any change.
- `python tests/test_unit.py` checks the reading, approval and security rules in a second, with no network. It runs by itself when the code changes.

## Behaviour worth knowing

- Every submission gets its own file, so sending the same event twice makes two listings, never an overwrite. The preview says so when it happens.
- Pictures that look like logos or signatures are ignored. Proper attachments are preferred over pictures pasted into the text.
- An event file or parish entry with a mistake in it is skipped with a warning; the rest of the site still builds.
- An email that can't be opened becomes an issue instead of failing every run.
- An email is marked read only after it's been dealt with, so a failed run retries it next time. Re-sent emails don't create duplicates.
- Failed runs show red in Actions, and GitHub emails the repo owners.
- Merges made by the bot don't trigger workflows (a GitHub rule), so the ingest job starts the build itself. The nightly build is the safety net.
- Pull requests, issues and run logs never show the sender's address or the email's text, because the repo may be public. They do show the event details and poster read from it, before approval.
- Who sent an event is looked up in the mailbox when somebody replies, so keep submission emails in the inbox until the event is over. If one is gone, only a diocese admin can approve or cancel that event.
- Addresses allowed to self-publish are listed in `data/parishes.yml`, which is public in a public repo. Use parish office addresses, not personal ones.
- A monthly keep-alive commit stops GitHub pausing the scheduled workflows after 60 quiet days.

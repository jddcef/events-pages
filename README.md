# Parish Events

A static events site for parishes, run on GitHub plus one mailbox. Parishes email their events (typed details, a poster photo or a PDF), confirm a preview by replying YES, and the site rebuilds itself.

```
email / poster / PDF ──► mailbox ──(hourly Action)──► pull request ──► YES from the parish, or APPROVE from an admin ──► site rebuilds ──► GitHub Pages
```

## How submissions are handled

| Sender | What happens |
| --- | --- |
| Listed parish address, passes the sender check, nothing missing | Preview emailed to the sender. **YES** publishes it. |
| Anyone else (new address, or failed the sender check) | Preview emailed to that diocese's admins. **APPROVE** publishes, **APPROVE TRUST** also lets that sender self-publish from now on, **REJECT** turns it down. |
| Details missing or unclear | Pull request marked needs-fixing; a verified sender is asked to resend. |
| Not an event (spam etc.) | An issue for a human to look at. No reply is sent. |

Replying **CANCEL** (submitter or admin) closes a pending event or takes a published one off the site. Every email and pull request carries a `[ref:…]` code that links the replies to the event.

**Posters and PDFs:** digital PDFs are read directly. Images and scanned PDFs go to [OCR.space](https://ocr.space/ocrapi) (free tier: 25,000 a month, 1 MB per file, so photos are shrunk first). An AI model (via OpenRouter) then picks out title, date, time, parish and venue from the email text, the OCR text and the poster image; simple rules fill anything it misses, and fields typed in the template always win. The instructions are in `prompts/extract-event.md`, shared by any future PHP or WordPress version. The poster is shown on the event page.

**Sender check:** email "From" addresses are easy to forge, so self-publishing needs the sender to pass DKIM/DMARC, as stamped by *your* mail host in the `Authentication-Results` header. Forged mail falls back to admin approval and is never replied to.

## Repository secrets

| Secret | Needed for |
| --- | --- |
| `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD` | Reading the mailbox (required) |
| `SMTP_HOST` (+ optional `SMTP_PORT` default 465, `SMTP_SECURITY` ssl/starttls, `MAIL_FROM`) | Sending previews and approval emails. Without it, approval happens in pull requests only. |
| `TRUSTED_AUTHSERV_ID` | The sender check: your mail host's name as it appears first in `Authentication-Results`, e.g. `mx.google.com` |
| `OCR_SPACE_API_KEY` | Reading posters and scanned PDFs |
| `OPENROUTER_API_KEY` | AI reading of free-form emails and posters (optional). Models in order: `nvidia/nemotron-nano-12b-v2-vl:free`, then `openrouter/free`; override with an `AI_MODELS` variable. |

Also: Settings → Pages → Source **GitHub Actions**, and Settings → Actions → General → **Allow GitHub Actions to create and approve pull requests**.

## Data

- `data/dioceses.yml`: dioceses and their `admins` (email addresses).
- `data/parishes.yml`: parishes with coordinates and the `emails` allowed to self-publish. APPROVE TRUST adds to this automatically.
- `events/<diocese>/*.yml`: one file per event (+ `.jpg` poster). Edited by the bot; people can fix them in pull requests.

## Workflows

- **Ingest submissions:** hourly; reads mail, opens PRs, sends emails, merges on YES/APPROVE, then starts the build.
- **Build and publish:** on every change to `main`, and nightly so finished events move to the archive.
- **End-to-end test:** runs the whole flow against a throwaway mail server on the runner (real PRs, real OCR), checks 28 outcomes, and cancels everything it published. Run it from the Actions tab after any change.

## Behaviour worth knowing

- An email is marked read only after it's been dealt with, so a failed run retries it next time. Re-sent emails don't create duplicates.
- Failed runs show red in Actions, and GitHub emails the repo owners.
- Merges made by the bot don't trigger workflows (a GitHub rule), so the ingest job starts the build itself. The nightly build is the safety net.
- In a public repo, sender addresses appear in pull requests. Use parish office addresses, not personal ones.
- A monthly keep-alive commit stops GitHub pausing the scheduled workflows after 60 quiet days.

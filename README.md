# Parish Events: proof of concept

A static events site that runs on GitHub alone, plus one mailbox.

```
email ──► mailbox ──(hourly Action reads IMAP)──► pull request ──(approver merges)──► Action builds ──► GitHub Pages
```

- **Events** are YAML files in `events/<diocese>/`. **Parishes** (with coordinates) are listed in `data/parishes.yml`, so submitters never send coordinates.
- **`scripts/fetch_mail.py`** reads unread emails, parses them, and opens one pull request per event. The PR lists any problems, says whether the sender is a known parish address, and includes the original email. Emails that aren't events become an issue instead.
- **Approving** = merging the PR (works in the GitHub mobile app). **Rejecting** = closing it. Fixes can be made in the PR before merging.
- **`scripts/build.py`** builds the site: home page with "near me" radius search, one page per diocese, a past-events archive, and one page per event with an "Add to calendar" file. Invalid event files are skipped with a warning, so a bad merge never takes the site down.

## Setup (about 15 minutes)

1. Create a **public** GitHub repo and push this folder to it. (Private repos need a paid plan for Pages.)
2. **Settings → Pages → Source:** GitHub Actions.
3. **Settings → Actions → General → Workflow permissions:** tick *Allow GitHub Actions to create and approve pull requests*.
4. **Settings → Secrets and variables → Actions:** add `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD` for the submissions mailbox (IMAP over SSL, port 993).
   - Gmail: needs 2-step verification and an *app password*. A plain mailbox from a normal mail host is often more stable.
5. Edit `data/dioceses.yml` and `data/parishes.yml`, and delete the sample events.
6. **Actions → End-to-end test → Run workflow** tests everything with sample emails before you have a mailbox. It opens real PRs: merge one and the site rebuilds. Once the mailbox secrets are in, **Ingest submissions** runs hourly on its own.

## What parishes send

Plain email to the submissions address. Field order doesn't matter; only Title, Parish and Date are required.

```
Title: Advent Carol Service
Parish: St Joseph's, Observatory
Date: Sun 13 December 2026        (also 13/12/2026, 2026-12-13, 13 Dec)
Time: 18h30                       (also 18:30, 6:30pm)
End: 20h00
Venue: Main church
Contact: Parish office, 021 000 0000
Description: Nine lessons and carols by candlelight.
Mince pies afterwards.
```

## Behaviour worth knowing

- An email is marked read only after its PR or issue exists, so a failed run retries the same email next time, and a re-sent email doesn't create a duplicate PR.
- A failed run shows red in Actions, and GitHub emails the repo owner by default. That's your alert.
- The ingest workflow makes a tiny commit once a month so GitHub doesn't switch off the scheduled workflows after 60 quiet days. If you protect the `main` branch, allow the Actions bot to push, or drop that step and watch for GitHub's warning email.
- PRs opened by the bot don't trigger other workflows (a GitHub rule). That's why checks run inside the ingest script and appear in the PR text.
- **Privacy:** in a public repo, the sender's email address shows up in the PR. Use a parish office address, not a personal one.

## Testing locally

`DRY_RUN=1` parses the mail and prints the result without changing anything. The proof of concept was tested against a local IMAP server (`pip install pymap`) with a stand-in for the `gh` command.

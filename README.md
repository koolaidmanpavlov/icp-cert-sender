# ICP Cloud Certificate Sender

GitHub Actions cron job that sends ICP training certificates automatically based on the ICP sign-in form. Runs without Andy needing to be at a computer.

## How it works

1. Attendee fills the sign-in Google Form at the start of a class.
2. The existing Apps Script trigger fires the welcome email + handout immediately.
3. **This repo's cron** runs every 15 minutes:
   - Reads the sign-in sheet via the Google Sheets API
   - Finds rows where: sign-in is 90+ min old, training matches a course in `courses.json`, and `cert_sent` is empty
   - Generates a cert PDF (Pillow overlays attendee name + course title + date/hours on a blank PNG template)
   - Sends via Resend with the standard ICP post-course email body and cert attached
   - Uploads the PDF to a designated Google Drive folder (IACET audit backup)
   - Writes `<ISO timestamp> resend:<id>` back to the `cert_sent` column so the row is never reprocessed
4. Failed sends write the error to the `cert_send_error` column for debugging.

## Auth: Workload Identity Federation

No service account keys. GitHub Actions presents an OIDC token, exchanges it for a short-lived GCP token, impersonates the `icp-cert-sender` service account. The service account has Editor access on the sign-in sheet and the Drive backup folder.

WIF config:
- Pool: `projects/998997004675/locations/global/workloadIdentityPools/github-actions`
- Provider: `.../providers/github`
- Service account: `icp-cert-sender@icp-scheduling.iam.gserviceaccount.com`
- Attribute condition restricts impersonation to `koolaidmanpavlov/icp-cert-sender`

## Required GitHub secrets

- `RESEND_API_KEY` — the ICP cert-sender Resend API key

(No GCP secrets needed — WIF handles auth without keys.)

## Config knobs (in `.github/workflows/cron.yml`)

| Env var | Value | What |
|---|---|---|
| `SHEET_ID` | `1Z0dpILZColNERZU1t2XFImXX6cYTPT_vrkbJKpupaFs` | The sign-in sheet |
| `DRIVE_BACKUP_FOLDER_ID` | `1__R6NI7co32HTebvgGVTw-3r8Gylh78I` | The Drive folder for cert PDF backups |
| `CERT_DELAY_MINUTES` | `90` | Don't send certs sooner than this many minutes after sign-in |

## Adding a new course

**Add it in the scheduler, not here.** Go to <https://tools.icp.us/crm/settings/courses> → *Add a course*. The form requires the
certificate settings (title lines, PD hours, template), and a course cannot be made active without them. The cert sender reads
every active course's certificate config from `https://tools.icp.us/api/courses/certs` on each run (`course_config.py`),
so a course added there gets certificates with no change in this repo.

`courses.json` is now only the **fallback**: it is used alone if the scheduler cannot be reached (a warning is printed), and its
entries for retired courses stay valid so old sign-ins still certify. Scheduler entries win over the file. You do not need to edit
it for a new course, but editing it still works as before:

1. Add an entry with the exact training-name string as it appears in the sign-in form dropdown (must match the Notion course catalog page title)
   - `template`/`format`: `"webinar"` or `"in-person"`
   - `title_lines`: the line(s) printed on the cert
   - `hours`: PD hours as a string
2. Commit and push.

Safety nets: an active scheduler course with no certificate settings prints a GitHub `::error::` on every run and is listed at
the top of the daily digest email. Unknown training names in the sign-in sheet are still flagged in the digest. Tests:
`python3 -m unittest tests.test_course_config` (no network).

## Combined multi-course sessions (e.g. two abbreviated back-to-back trainings)

The scheduler's sign-in form pre-fills the training field by joining every
segment's course name with `" + "` when a session bundles more than one
course (see `courseLabel()` in `icpbees/src/signin-pages.js`). The cert
sender splits on that separator (`known_course_names()` in `send_certs.py`)
and treats the row as known as long as every part matches a `courses.json`
key — no need to pre-register the specific combination. One sign-in produces
one email with one PDF attachment per course, each with its own PD hours.

`courses.json`'s `hours` value is a *default* for that course's normal
full-length delivery. If the scheduler session (via `SCHEDULER_SESSIONS_URL`,
default `https://tools.icp.us/api/sessions/list`) has a segment for that
course on the sign-in date with its own start/end time, the cert sender uses
the actual scheduled duration instead — this is what makes an abbreviated
45-minute session bill correct PD hours rather than the course's usual 2.
Set a segment's own time on the scheduler session-detail page (only needed
when a segment's time differs from the session's overall start/end).

## Sign-in sheet schema

Columns A–N are the original form columns. We added:
- O: `cert_sent` (cron writes ISO timestamp + Resend ID when sent)
- P: `cert_send_error` (cron writes error message if send fails)

`cert_sent` means a certificate was issued. Do not type a note there to silence the digest.

## Daily digest

`.github/workflows/daily-digest.yml` runs at 13:00 UTC and emails andy@icp.us from info@learn.icp.us.

The email includes yesterday's sessions, plus unresolved issues the digest has not reported before (cert send errors, sign-ins whose training name matches no course, and active scheduler courses with no certificate settings). If yesterday had no sign-ins and there are no new issues, it sends nothing.

Issue keys already reported are stored in `data/digest_state.json`. The workflow commits that file after a run. Leave it alone; the next run rewrites it.

### Acknowledging a reviewed row

To stop the digest from listing a row you have reviewed, add an entry to `data/digest_acks.json` and commit it to `main` before the next 13:00 UTC run:

```json
{
  "sheet_row": 1643,
  "email": "person@example.com",
  "reason": "Duplicate. Certificate already sent on row 1653."
}
```

The match is the sheet row number plus the email, case-insensitive. `name`, `date`, `training`, and `reason` are notes for the next person reading the file.

This is suppression for the digest only. `send_certs.py` does not read `digest_acks.json`, so acknowledging a row does not send a certificate, does not write `cert_sent` or `cert_send_error`, and does not change column L. Add a training name to `courses.json` or the scheduler course list only when those attendees should receive certificates. That is what causes a send.

Rows that were repeating on the digest as of 2026-12-17 are already in the file: Rosa Miranda's duplicate Safety Summit sign-in (row 1643; she re-signed on row 1653 and the certificate went out that day), three Safety Summit rows typed as Other (1640, 1641, 1646), and the HSMC Milford sign-ins for Tabletop Exercise and Train the Trainer for Active Threat Preparedness (rows 1654–1686, skipping the rows that already received a different course's certificate).

Tests: `python3 -m unittest tests.test_digest` (no network, no email).

## Manual trigger

Cron runs every 15 min, but cron timing on GitHub Actions can drift by 5–20 min during peak hours. To force a run:

- GitHub repo → **Actions** tab → **Send pending certificates** workflow → **Run workflow** button (top-right)
- Optional: toggle "Dry run" to log what *would* happen without actually sending

## IACET audit trail

For any given attendee, three independent sources:

1. **Sheet** — `cert_sent` column has the ISO timestamp + Resend send ID
2. **Drive** — PDF lives at `ICP Certificates / <course-slug> / <YYYY-MM-DD> / <Name>.pdf`
3. **Resend dashboard** — look up the send ID for delivery status, opens, clicks

## Related

- Mac-tied fallback scripts live in `~/Documents/Codex/situational_awareness/` and `~/Documents/Codex/legal_preparedness/`
- Welcome email automation (separate system, fires on form submission): `~/Documents/icp-email-automation/welcome-email.v2.gs`

#!/usr/bin/env python3
"""
ICP Daily Cert-Delivery Digest

Runs once daily via GitHub Actions cron. Reads the ICP sign-in sheet and
emails andy@icp.us a summary of:

1. Yesterday's sessions — sign-in count vs certs sent vs pending vs errors.
2. New cert send errors — rows where cert_send_error is set, cert_sent is
   blank, and this digest has not reported that row before.
3. New sign-ins with unknown training names — the Salem-VA failure mode.
   The training string matches no courses.json key, so the cert sender
   skipped the row. Reported once, not every day after that.

An email goes out only when yesterday had sign-ins, or when there is an
unresolved issue that was not in the previous digest. A day with no
sign-ins and no new issues sends nothing.

Rows listed in data/digest_acks.json (sheet row + email) are acknowledged.
They are not issues, so they are never listed again. The cert sender does
not read that file: acknowledging a row does not send a certificate and
does not change the sign-in.

data/digest_state.json remembers the issue keys already reported. The
daily-digest workflow commits it after a run. Resetting that file re-reports
open issues once; acknowledged rows stay quiet.

Reuses the helpers in send_certs.py: read_sheet_rows, gcp_clients,
session_date_from_timestamp. Same WIF auth, same sheet, same courses.json.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from html import escape

import resend

from send_certs import (
    SHEET_ID,
    SHEET_TAB,
    gcp_clients,
    google_execute,
    known_course_names,
    read_sheet_rows,
    session_date_from_timestamp,
)

SHEET_URL = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"

DIGEST_FROM_EMAIL = "Institute for Childhood Preparedness <info@learn.icp.us>"
DIGEST_TO_EMAIL = os.environ.get("DIGEST_TO_EMAIL", "andy@icp.us")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
DIGEST_DRY_RUN = os.environ.get("DIGEST_DRY_RUN", "") == "1"

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
DIGEST_ACKS_PATH = os.path.join(REPO_ROOT, "data", "digest_acks.json")
DIGEST_STATE_PATH = os.path.join(REPO_ROOT, "data", "digest_state.json")
STATE_COMMENT = (
    "Issue keys already included in a digest email. "
    "Acknowledged rows live in digest_acks.json and are omitted here. "
    "Written by digest.py."
)

# Rows before this date predate the automated cert system — those certs were
# sent manually. Exclude them from the persistent-issue sections so the digest
# only surfaces actionable problems.
DIGEST_IGNORE_BEFORE = "2026-05-25"


def row_issue_key(row):
    """Stable id for one sign-in row. Email is lowercased so ack entries match
    however the sheet capitalized it."""
    return f"row:{int(row['sheet_row'])}|{(row.get('email') or '').strip().lower()}"


def course_issue_key(name):
    return f"course:{name}"


def load_ack_keys(path=None):
    """Return the set of row-issue keys Andy has reviewed.

    A missing file means nothing is acknowledged. A file that exists but is
    not the expected shape is an error: guessing "no acks" would put cleared
    rows back into the digest.
    """
    path = path or DIGEST_ACKS_PATH
    if not os.path.exists(path):
        print(f"WARNING: {path} not found; no rows are acknowledged")
        return set()
    with open(path) as f:
        data = json.load(f)
    entries = data.get("acknowledged")
    if not isinstance(entries, list):
        raise ValueError(f"{path} must contain an 'acknowledged' list")
    keys = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"{path} has a non-object acknowledgement")
        sheet_row = entry.get("sheet_row")
        email = (entry.get("email") or "").strip()
        if sheet_row in (None, "") or not email:
            raise ValueError(f"{path} entry missing sheet_row or email: {entry!r}")
        keys.add(row_issue_key({"sheet_row": sheet_row, "email": email}))
    return keys


def load_reported_keys(path=None):
    """Issue keys included in a previous digest. Missing file = nothing reported yet."""
    path = path or DIGEST_STATE_PATH
    if not os.path.exists(path):
        return set()
    with open(path) as f:
        data = json.load(f)
    keys = data.get("reported_issue_keys", [])
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise ValueError(f"{path} reported_issue_keys must be a list of strings")
    return set(keys)


def save_reported_keys(keys, path=None):
    path = path or DIGEST_STATE_PATH
    payload = {
        "_comment": STATE_COMMENT,
        "reported_issue_keys": sorted(keys),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def is_acknowledged(row, ack_keys):
    if not ack_keys or row.get("sheet_row") in (None, ""):
        return False
    return row_issue_key(row) in ack_keys


def sheet_tab_gid(sheets):
    """Return the numeric gid of SHEET_TAB, or None if it can't be resolved.
    The gid is needed for #gid=...&range=A<row> deep links that land on the
    right tab AND the right row. Never fatal — links degrade to the plain
    spreadsheet URL."""
    try:
        meta = google_execute(
            sheets.spreadsheets().get(
                spreadsheetId=SHEET_ID,
                fields="sheets.properties(sheetId,title)",
            ),
            "read-sheet-metadata",
        )
        for s in meta.get("sheets", []):
            props = s.get("properties", {})
            if props.get("title") == SHEET_TAB:
                return props.get("sheetId")
    except Exception as exc:
        print(f"WARNING: could not resolve gid for '{SHEET_TAB}': {exc}")
    return None


def row_link(gid, sheet_row):
    """Deep link to a specific sheet row, e.g. ...edit#gid=123&range=A1525."""
    if gid is None or not sheet_row:
        return SHEET_URL
    # &amp; — this lands in an HTML href attribute; browsers decode it back to &
    return f"{SHEET_URL}#gid={gid}&amp;range=A{sheet_row}"


def row_link_html(gid, sheet_row):
    """Clickable row-number cell for the issue tables."""
    if not sheet_row:
        return "<span style='color:#888;'>—</span>"
    return (
        f"<a href='{row_link(gid, sheet_row)}' "
        f"style='color:#29B6E7;font-weight:600;text-decoration:none;'>{sheet_row}</a>"
    )


def yesterday_eastern_date():
    """Return yesterday's date in US/Eastern as 'YYYY-MM-DD'. The sheet
    timestamps are interpreted as Eastern, matching send_certs.py."""
    eastern_now = datetime.now(timezone.utc) - timedelta(hours=4)
    return (eastern_now.date() - timedelta(days=1)).strftime("%Y-%m-%d")


def collect(rows, courses, acks=None, yday=None):
    """Split the sheet into yesterday's session stats and open issues.

    `acks` is a set of row_issue_key() values. Acknowledged rows still count
    in yesterday's session reconciliation (that section is a record of what
    happened) but they are not open issues.
    """
    yday = yday or yesterday_eastern_date()
    ack_keys = acks or set()
    by_session_yday = {}
    persistent_errors = []
    persistent_unknowns = []

    for row in rows:
        date_str = session_date_from_timestamp(row["timestamp"])
        training = row["training"]
        # Combined multi-course sign-ins (e.g. "A + B") are known as long as
        # every part matches a course — see known_course_names() in
        # send_certs.py, which the cert sender uses for the same gate.
        is_known = bool(known_course_names(training, courses, date_str))
        # A real course on a date its `event_dates` allow-list excludes (e.g.
        # the Detroit Safety Summit, credited by the Michigan registry) is
        # skipped on purpose — not an unknown course, so don't nag about it.
        date_excluded = not is_known and bool(known_course_names(training, courses))
        first = row.get("first", "")
        last = row.get("last", "")
        full_name = f"{first} {last}".strip() or "(no name)"
        email = row.get("email", "")
        acknowledged = is_acknowledged(row, ack_keys)

        # Open issues — only rows from the automated-system era, and only
        # rows nobody has acknowledged. Acknowledgement is suppression for
        # the digest; it is not a cert_sent value and the sender never sees it.
        if acknowledged or (date_str and date_str < DIGEST_IGNORE_BEFORE) or date_excluded:
            pass
        elif not is_known:
            persistent_unknowns.append({
                "date": date_str or "?",
                "training": training or "(blank)",
                "name": full_name,
                "email": email,
                "timestamp": row["timestamp"],
                "sheet_row": row.get("sheet_row"),
            })
        elif row.get("cert_error") and not row.get("cert_sent"):
            persistent_errors.append({
                "date": date_str or "?",
                "training": training,
                "name": full_name,
                "email": email,
                "error": row["cert_error"],
                "timestamp": row["timestamp"],
                "sheet_row": row.get("sheet_row"),
            })

        # Yesterday's per-session reconciliation
        if date_str == yday:
            key = (training, date_str)
            sess = by_session_yday.setdefault(key, {
                "training": training or "(blank)",
                "sign_ins": 0,
                "certs": 0,
                "pending": 0,
                "errors": 0,
                "unknown_course": not is_known,
            })
            sess["sign_ins"] += 1
            if not is_known:
                pass  # already counted; cert sender skips these
            elif row.get("cert_error") and not row.get("cert_sent"):
                sess["errors"] += 1
            elif row.get("cert_sent"):
                sess["certs"] += 1
            else:
                sess["pending"] += 1

    return yday, list(by_session_yday.values()), persistent_errors, persistent_unknowns


def digest_subject(yday, yday_sessions, n_issues):
    subject_bits = []
    if n_issues:
        subject_bits.append(f"⚠️ {n_issues} issue(s)")
    if yday_sessions:
        n_sessions = len(yday_sessions)
        subject_bits.append(f"{n_sessions} session{'' if n_sessions == 1 else 's'} on {yday}")
    return "ICP Cert Digest — " + " · ".join(subject_bits)


def render_html(yday, yday_sessions, persistent_errors, persistent_unknowns, sheet_gid=None):
    yday_label = datetime.strptime(yday, "%Y-%m-%d").strftime("%A, %B %d, %Y")
    parts = []
    parts.append("<h2 style='color:#0F2A3F;margin:0 0 8px 0;font-size:18px;'>ICP Cert Delivery — Daily Digest</h2>")
    parts.append(f"<p style='color:#555;margin:0 0 6px 0;font-size:13px;'>Summary for <strong>{yday_label}</strong></p>")
    parts.append(
        f"<p style='margin:0 0 18px 0;font-size:13px;'>"
        f"<a href='{SHEET_URL}' style='color:#29B6E7;font-weight:600;text-decoration:none;'>"
        f"📋 Open the sign-in sheet →</a>"
        f"<span style='color:#888;'> &nbsp;(row numbers below link straight to the row)</span></p>"
    )

    # Yesterday's sessions
    if yday_sessions:
        parts.append("<h3 style='color:#0F2A3F;margin:18px 0 6px 0;font-size:15px;'>Yesterday's sessions</h3>")
        parts.append("<table style='border-collapse:collapse;width:100%;font-size:13px;'>")
        parts.append("<tr style='background:#F4F4F4;text-align:left;'><th style='padding:6px 8px;border:1px solid #ddd;'>Training</th><th style='padding:6px 8px;border:1px solid #ddd;'>Sign-ins</th><th style='padding:6px 8px;border:1px solid #ddd;'>Certs sent</th><th style='padding:6px 8px;border:1px solid #ddd;'>Pending</th><th style='padding:6px 8px;border:1px solid #ddd;'>Errors</th><th style='padding:6px 8px;border:1px solid #ddd;'>Status</th></tr>")
        for s in sorted(yday_sessions, key=lambda x: x["training"]):
            ok = (not s["unknown_course"]) and s["errors"] == 0 and s["pending"] == 0 and s["certs"] == s["sign_ins"]
            if s["unknown_course"]:
                status_html = "<span style='color:#9a3412;font-weight:600;'>UNKNOWN COURSE</span>"
            elif s["errors"]:
                status_html = "<span style='color:#9a3412;font-weight:600;'>NEEDS ATTENTION</span>"
            elif s["pending"]:
                status_html = "<span style='color:#854d0e;'>pending</span>"
            elif ok:
                status_html = "<span style='color:#166534;font-weight:600;'>OK</span>"
            else:
                status_html = "<span style='color:#555;'>—</span>"
            parts.append(
                f"<tr><td style='padding:6px 8px;border:1px solid #ddd;'>{escape(s['training'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{s['sign_ins']}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{s['certs']}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{s['pending']}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{s['errors']}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{status_html}</td></tr>"
            )
        parts.append("</table>")
    else:
        parts.append("<h3 style='color:#0F2A3F;margin:18px 0 6px 0;font-size:15px;'>Yesterday's sessions</h3>")
        parts.append("<p style='color:#555;font-size:13px;margin:0 0 12px 0;'>No sign-ins recorded for yesterday.</p>")

    # New cert errors (caller passes only issues not in the previous digest)
    if persistent_errors:
        parts.append("<h3 style='color:#9a3412;margin:22px 0 6px 0;font-size:15px;'>⚠️ New cert send errors</h3>")
        parts.append("<table style='border-collapse:collapse;width:100%;font-size:13px;'>")
        parts.append("<tr style='background:#FEE2E2;text-align:left;'><th style='padding:6px 8px;border:1px solid #ddd;'>Row</th><th style='padding:6px 8px;border:1px solid #ddd;'>Date</th><th style='padding:6px 8px;border:1px solid #ddd;'>Training</th><th style='padding:6px 8px;border:1px solid #ddd;'>Attendee</th><th style='padding:6px 8px;border:1px solid #ddd;'>Email</th><th style='padding:6px 8px;border:1px solid #ddd;'>Error</th></tr>")
        for e in persistent_errors:
            parts.append(
                f"<tr><td style='padding:6px 8px;border:1px solid #ddd;'>{row_link_html(sheet_gid, e['sheet_row'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{escape(e['date'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{escape(e['training'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{escape(e['name'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{escape(e['email'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;color:#9a3412;'>{escape(e['error'])}</td></tr>"
            )
        parts.append("</table>")

    # New unknown-course rows
    if persistent_unknowns:
        parts.append("<h3 style='color:#9a3412;margin:22px 0 6px 0;font-size:15px;'>⚠️ New sign-ins with unknown training name (no cert sent)</h3>")
        parts.append("<p style='color:#555;font-size:12px;margin:0 0 6px 0;'>The training name in column L doesn't match any key in courses.json, so the cert sender skipped these rows. Add the training only if these attendees should get certificates (that is what causes a send) — see the Salem VA incident (2026-05-30). To clear a row you have reviewed without sending, add its row number and email to data/digest_acks.json.</p>")
        parts.append("<table style='border-collapse:collapse;width:100%;font-size:13px;'>")
        parts.append("<tr style='background:#FEE2E2;text-align:left;'><th style='padding:6px 8px;border:1px solid #ddd;'>Row</th><th style='padding:6px 8px;border:1px solid #ddd;'>Date</th><th style='padding:6px 8px;border:1px solid #ddd;'>Training (as typed)</th><th style='padding:6px 8px;border:1px solid #ddd;'>Attendee</th><th style='padding:6px 8px;border:1px solid #ddd;'>Email</th></tr>")
        for u in persistent_unknowns:
            parts.append(
                f"<tr><td style='padding:6px 8px;border:1px solid #ddd;'>{row_link_html(sheet_gid, u['sheet_row'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{escape(u['date'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{escape(u['training'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{escape(u['name'])}</td>"
                f"<td style='padding:6px 8px;border:1px solid #ddd;'>{escape(u['email'])}</td></tr>"
            )
        parts.append("</table>")

    parts.append(
        "<p style='color:#888;font-size:11px;margin:24px 0 0 0;'>Generated by icp-cert-sender · "
        "daily-digest workflow · andy@icp.us · "
        f"<a href='{SHEET_URL}' style='color:#888;'>sign-in sheet</a><br>"
        "Unchanged issues are not repeated. To acknowledge a reviewed row, add its "
        "row number and email to data/digest_acks.json on main. Acknowledging does not send a certificate.</p>"
    )
    return "".join(parts)


def prepare_digest(rows, courses, course_info, ack_keys, previous_keys, yday=None, sheet_gid=None):
    """Decide whether to email, and build the subject/body if so.

    Open issues are unacknowledged errors, unknown training names, and
    scheduler courses that have no certificate settings. Only issues whose
    keys are absent from `previous_keys` are "new". Yesterday's sessions are
    always news, even when every cert went out and every issue was already
    reported.
    """
    yday, yday_sessions, errors, unknowns = collect(rows, courses, acks=ack_keys, yday=yday)
    course_problems = [str(c) for c in (course_info or {}).get("uncertified") or []]
    current_keys = {row_issue_key(e) for e in errors}
    current_keys |= {row_issue_key(u) for u in unknowns}
    current_keys |= {course_issue_key(c) for c in course_problems}
    previous = set(previous_keys or [])
    new_keys = current_keys - previous
    new_errors = [e for e in errors if row_issue_key(e) in new_keys]
    new_unknowns = [u for u in unknowns if row_issue_key(u) in new_keys]
    new_courses = [c for c in course_problems if course_issue_key(c) in new_keys]
    send = bool(yday_sessions) or bool(new_keys)
    subject = digest_subject(yday, yday_sessions, len(new_keys)) if send else ""
    html = None
    if send:
        html = render_html(yday, yday_sessions, new_errors, new_unknowns, sheet_gid=sheet_gid)
        if new_courses:
            banner = (
                "<div style='background:#fcebe9;color:#b3261e;padding:12px 14px;border-radius:8px;margin:0 0 16px 0;font-size:14px;'>"
                "<b>Courses offered with no certificate settings:</b> " + ", ".join(escape(c) for c in new_courses) +
                ". Attendees would NOT get certificates. Fix at "
                "<a href='https://tools.icp.us/crm/settings/courses'>tools.icp.us/crm/settings/courses</a>.</div>"
            )
            html = banner + html
    return {
        "yday": yday,
        "yday_sessions": yday_sessions,
        "open_errors": errors,
        "open_unknowns": unknowns,
        "open_courses": course_problems,
        "current_keys": current_keys,
        "new_keys": new_keys,
        "new_errors": new_errors,
        "new_unknowns": new_unknowns,
        "new_courses": new_courses,
        "send": send,
        "subject": subject,
        "html": html,
        "acked_count": len(ack_keys or []),
    }


def log_plan(plan):
    print(
        f"Digest {plan['yday']}: sessions={len(plan['yday_sessions'])} "
        f"open_issues={len(plan['current_keys'])} new_issues={len(plan['new_keys'])} "
        f"acked={plan['acked_count']} send={plan['send']}"
    )
    if plan["new_errors"] or plan["new_unknowns"] or plan["new_courses"]:
        rows = [str(i["sheet_row"]) for i in plan["new_errors"] + plan["new_unknowns"]]
        extra = "".join(f" course:{c}" for c in plan["new_courses"])
        print("New issues: " + ", ".join(rows) + extra)


def send_digest_email(plan):
    resend.api_key = RESEND_API_KEY
    result = resend.Emails.send({
        "from": DIGEST_FROM_EMAIL,
        "to": DIGEST_TO_EMAIL,
        "subject": plan["subject"],
        "html": plan["html"],
    })
    print(f"Sent digest: subject='{plan['subject']}', resend_id={result.get('id') if isinstance(result, dict) else result}")
    return result


def main():
    if not SHEET_ID:
        sys.exit("ERROR: SHEET_ID required")

    try:
        ack_keys = load_ack_keys()
        previous_keys = load_reported_keys()
    except Exception as exc:
        sys.exit(f"ERROR: could not read digest ack/state files ({exc}). Not sending.")

    from course_config import load_courses
    courses, course_info = load_courses()

    sheets, _drive = gcp_clients()
    rows = read_sheet_rows(sheets)
    gid = sheet_tab_gid(sheets)

    plan = prepare_digest(rows, courses, course_info, ack_keys, previous_keys, sheet_gid=gid)
    log_plan(plan)

    if plan["send"]:
        if DIGEST_DRY_RUN:
            print(f"DRY RUN would send: subject='{plan['subject']}'. Not emailing, not updating state.")
            return
        if not RESEND_API_KEY:
            sys.exit("ERROR: RESEND_API_KEY required")
        send_digest_email(plan)
    else:
        print(
            f"Nothing to report for {plan['yday']} "
            "(no sessions, no new issues). Skipping email."
        )

    # Remember the open set after a real run so the same issues are not new
    # tomorrow. A dry run must not advance this, or a preview would swallow
    # the alert. A failed send never gets here, so it is retried next run.
    if not DIGEST_DRY_RUN and plan["current_keys"] != set(previous_keys):
        save_reported_keys(plan["current_keys"])
        print(f"Updated {DIGEST_STATE_PATH} with {len(plan['current_keys'])} open issue key(s).")


if __name__ == "__main__":
    main()

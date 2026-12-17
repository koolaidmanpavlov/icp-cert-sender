"""python3 -m unittest tests.test_digest   (no network, no email)

The daily digest must not keep emailing the same reviewed rows, and
acknowledging a row must not make the cert sender mail a certificate.
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import resend

import digest
import send_certs as sc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COURSES = json.load(open(os.path.join(ROOT, "courses.json")))
FIXTURE_PATH = os.path.join(ROOT, "tests", "fixtures", "digest_stale_issues_2026-12-17.json")
ACKS_PATH = os.path.join(ROOT, "data", "digest_acks.json")
STALE = json.load(open(FIXTURE_PATH))
# Morning of 2026-12-18, when the next scheduled digest runs. Every stale
# sign-in (October and November) is far outside the sender's 48-hour window.
AS_OF = datetime(2026, 12, 18, 13, 0, tzinfo=timezone.utc)

NOT_COURSES = (
    "Tabletop Exercise",
    "Train the Trainer for Active Threat Preparedness",
    "Other",
)


def sender_would_email(row, courses, now):
    """The gates in send_certs.main that run before process_row / Resend.

    A True result is the only path that generates a PDF and emails it. This
    mirror is here so the test can fail if a stale row would pass those gates.
    It does not send anything.
    """
    if row.get("cert_sent"):
        return False
    date_str = sc.session_date_from_timestamp(row["timestamp"])
    if not sc.known_course_names(row["training"], courses, date_str):
        return False
    sign_in = sc.parse_sheet_timestamp(row["timestamp"])
    if not sign_in:
        return False
    age = now - sign_in
    if age < timedelta(minutes=90) or age > timedelta(hours=48):
        return False
    confirm = row.get("confirm_email") or ""
    if confirm and confirm.lower() != (row.get("email") or "").lower():
        return False
    return True


class DigestAckTests(unittest.TestCase):
    def setUp(self):
        self._send = resend.Emails.send
        def refuse_send(payload):
            raise AssertionError("test tried to send an email: %s" % payload.get("subject"))
        resend.Emails.send = refuse_send

    def tearDown(self):
        resend.Emails.send = self._send

    def test_ack_file_covers_the_36_stale_rows(self):
        self.assertEqual(len(STALE), 36)
        ack_keys = digest.load_ack_keys(ACKS_PATH)
        stale_keys = {digest.row_issue_key(r) for r in STALE}
        self.assertEqual(len(stale_keys), 36)
        # Later acknowledgements may be added; these 36 must stay covered.
        self.assertTrue(stale_keys <= ack_keys)

    def test_stale_rows_are_issues_until_acknowledged(self):
        _yday, _sessions, errors, unknowns = digest.collect(
            STALE, COURSES, acks=set(), yday="2026-12-17")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["sheet_row"], 1643)
        self.assertEqual(errors[0]["error"], "email mismatch")
        self.assertEqual(len(unknowns), 35)
        trainings = {}
        for row in unknowns:
            trainings[row["training"]] = trainings.get(row["training"], 0) + 1
        self.assertEqual(trainings, {
            "Other": 3,
            "Tabletop Exercise": 19,
            "Train the Trainer for Active Threat Preparedness": 13,
        })

    def test_acknowledged_rows_drop_out_of_the_digest(self):
        ack_keys = digest.load_ack_keys(ACKS_PATH)
        plan = digest.prepare_digest(
            STALE, COURSES, {"uncertified": []}, ack_keys, set(), yday="2026-12-17")
        self.assertFalse(plan["send"])
        self.assertEqual(plan["current_keys"], set())
        self.assertIsNone(plan["html"])
        self.assertEqual(plan["subject"], "")
        for row in STALE:
            self.assertNotIn(row["email"], plan["html"] or "")

    def test_ack_match_is_case_insensitive_on_email(self):
        row = {
            "sheet_row": 1643,
            "email": "DaisyMiranda2012@gmail.com",
            "timestamp": "10/13/2026 10:55:20",
            "first": "Rosa",
            "last": "Miranda",
            "training": "Safety Summit",
            "cert_sent": "",
            "cert_error": "email mismatch",
        }
        acks = digest.load_ack_keys(ACKS_PATH)
        _yday, _sessions, errors, unknowns = digest.collect(
            [row], COURSES, acks=acks, yday="2026-12-17")
        self.assertEqual(errors, [])
        self.assertEqual(unknowns, [])

    def test_removing_one_ack_reports_only_that_row(self):
        acks = set(digest.load_ack_keys(ACKS_PATH))
        rosa = digest.row_issue_key(STALE[2])
        self.assertEqual(STALE[2]["sheet_row"], 1643)
        acks.remove(rosa)
        plan = digest.prepare_digest(
            STALE, COURSES, {"uncertified": []}, acks, set(), yday="2026-12-17")
        self.assertTrue(plan["send"])
        self.assertEqual(plan["new_keys"], {rosa})
        self.assertEqual([e["sheet_row"] for e in plan["new_errors"]], [1643])
        self.assertEqual(plan["new_unknowns"], [])
        self.assertIn("daisymiranda2012@gmail.com", plan["html"])
        self.assertNotIn("Tabletop Exercise", plan["html"])
        self.assertIn("⚠️ 1 issue(s)", plan["subject"])

    def test_already_reported_issue_does_not_email_again(self):
        keys = {digest.row_issue_key(r) for r in STALE}
        plan = digest.prepare_digest(
            STALE, COURSES, {"uncertified": []}, set(), keys, yday="2026-12-17")
        self.assertEqual(len(plan["current_keys"]), 36)
        self.assertEqual(plan["new_keys"], set())
        self.assertFalse(plan["send"])
        self.assertIsNone(plan["html"])

    def test_new_unknown_training_is_still_reported_once(self):
        fresh = {
            "sheet_row": 2000,
            "timestamp": "12/16/2026 09:15:00",
            "first": "New",
            "last": "Person",
            "email": "new.person@example.com",
            "training": "Brand New Workshop",
            "cert_sent": "",
            "cert_error": "",
        }
        rows = STALE + [fresh]
        acks = digest.load_ack_keys(ACKS_PATH)
        first = digest.prepare_digest(
            rows, COURSES, {"uncertified": []}, acks, set(), yday="2026-12-17")
        self.assertTrue(first["send"])
        self.assertEqual(first["new_keys"], {digest.row_issue_key(fresh)})
        self.assertIn("new.person@example.com", first["html"])
        self.assertIn("Brand New Workshop", first["html"])
        self.assertNotIn("daisymiranda2012@gmail.com", first["html"])
        self.assertNotIn("Tabletop Exercise", first["html"])
        # The next morning the same open issue is no longer new, and there
        # was no session on the 17th, so nothing is emailed.
        second = digest.prepare_digest(
            rows, COURSES, {"uncertified": []}, acks, first["current_keys"], yday="2026-12-17")
        self.assertFalse(second["send"])

    def test_session_day_emails_without_repeating_old_issues(self):
        session = {
            "sheet_row": 1900,
            "timestamp": "12/17/2026 11:00:00",
            "first": "Pat",
            "last": "Example",
            "email": "pat@example.com",
            "training": "Cybersecurity for Early Childhood Programs",
            "cert_sent": "2026-12-17T16:00:00+00:00 resend:test",
            "cert_error": "",
        }
        plan = digest.prepare_digest(
            STALE + [session], COURSES, {"uncertified": []},
            digest.load_ack_keys(ACKS_PATH), set(), yday="2026-12-17")
        self.assertTrue(plan["send"])
        self.assertEqual(plan["new_keys"], set())
        self.assertEqual(len(plan["yday_sessions"]), 1)
        self.assertEqual(plan["yday_sessions"][0]["certs"], 1)
        self.assertIn("Cybersecurity for Early Childhood Programs", plan["html"])
        self.assertIn("OK", plan["html"])
        self.assertNotIn("⚠️", plan["subject"])
        self.assertNotIn("daisymiranda2012@gmail.com", plan["html"])
        self.assertNotIn("Tabletop Exercise", plan["html"])

    def test_new_uncertified_course_is_reported_then_remembered(self):
        info = {"uncertified": ["Example Course"]}
        first = digest.prepare_digest([], COURSES, info, set(), set(), yday="2026-12-17")
        self.assertTrue(first["send"])
        self.assertEqual(first["new_courses"], ["Example Course"])
        self.assertIn("Example Course", first["html"])
        second = digest.prepare_digest(
            [], COURSES, info, set(), first["current_keys"], yday="2026-12-17")
        self.assertFalse(second["send"])

    def test_state_roundtrip_and_unchanged_set_is_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "digest_state.json")
            self.assertEqual(digest.load_reported_keys(path), set())
            digest.save_reported_keys({"row:1|a@example.com", "course:Example"}, path)
            self.assertEqual(
                digest.load_reported_keys(path),
                {"row:1|a@example.com", "course:Example"},
            )
            # Rewriting the same keys still loads equal, which is what main()
            # uses to skip a no-op commit.
            digest.save_reported_keys({"course:Example", "row:1|a@example.com"}, path)
            self.assertEqual(
                digest.load_reported_keys(path),
                {"row:1|a@example.com", "course:Example"},
            )

    def test_bad_ack_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "digest_acks.json")
            with open(path, "w") as f:
                json.dump({"acknowledged": [{"sheet_row": 1}]}, f)
            with self.assertRaises(ValueError):
                digest.load_ack_keys(path)

    def test_ack_does_not_make_these_trainings_sendable(self):
        for name in NOT_COURSES:
            self.assertNotIn(name, COURSES)
            self.assertIsNone(sc.known_course_names(name, COURSES, "2026-11-09"))
        with open(sc.__file__) as fh:
            sender_src = fh.read()
        self.assertNotIn("digest_acks", sender_src)
        self.assertNotIn("digest_ack", sender_src)
        for row in STALE:
            self.assertFalse(sender_would_email(row, COURSES, AS_OF), row["sheet_row"])
            self.assertEqual(row["cert_sent"], "")

    def test_checked_in_state_starts_empty(self):
        # The 36 rows are suppressed by the ack file, so the memory of what
        # has been reported starts empty. A quiet day does not need a commit.
        state = digest.load_reported_keys(os.path.join(ROOT, "data", "digest_state.json"))
        self.assertEqual(state, set())


if __name__ == "__main__":
    unittest.main()

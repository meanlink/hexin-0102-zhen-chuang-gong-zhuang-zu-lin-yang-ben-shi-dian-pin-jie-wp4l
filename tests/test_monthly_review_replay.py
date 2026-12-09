"""Month-close replay contract: every quote gets one destination.

These fast checks use the seeded April desk fixture. The 900-quote /
three-batch performance and the full late-supplement narrative are exercised
by the task acceptance harness; here we lock the reusable invariants of
``domain.monthly_review``: complete attribution, inclusive deadline boundary,
frozen batch lists, same-clock idempotency and versioned summary recovery.
"""
import json
from unittest import mock

from domain import monthly_review, seed
from runtime import dispatch
from runtime.errors import BusinessError
from tests.desk import DeskTest


class MonthlyReviewReplayTests(DeskTest):
    BODY = {
        "month": "2026-04",
        "as_of": "2026-05-02T12:00:00Z",
        "review": "TEST-APR-REVIEW",
    }

    def replay(self, body=None):
        return monthly_review.replay(self.conn, body or dict(self.BODY))

    def test_replay_traces_every_quote_and_catches_late_supplement(self):
        seed.freeze(self.conn, "EXPORT-FIRST")
        self.accept_correction()
        seed.freeze(self.conn, "EXPORT-NEXT", "13:45:00")
        self.conn.commit()

        result = self.replay()
        self.conn.commit()

        self.assertEqual(result["total_quotes"], 4)
        self.assertEqual(result["difference"], 0)
        self.assertEqual(result["unclassified"], 0)
        self.assertEqual(result["destination_counts"], {
            "not_adopted": 1, "on_time": 2, "other_quote_accepted": 1,
        })
        ash = next(item for item in result["items"] if item["quote"] == "QUOTE-ASH")
        self.assertEqual(ash["destination"], "on_time")
        self.assertEqual(ash["label"], 1)
        self.assertTrue(ash["supplemented"])
        self.assertEqual(ash["return_event"], "IN-ASH-PAPER")

        self.assertEqual(result["batch_count"], 2)
        revised = {(row["export"], row["quote"]): (row["from_label"], row["to_label"])
                   for row in result["revisions"]}
        self.assertEqual(revised[("EXPORT-FIRST", "QUOTE-ASH")], (0, 1))
        self.assertNotIn(("EXPORT-NEXT", "QUOTE-ASH"), revised)
        for check in result["batches"]:
            self.assertTrue(check["list_intact"])

        # The frozen batch tables were not rewritten by the replay.
        first = dispatch.invoke("download-training-export", {"export": "EXPORT-FIRST"},
                                "operator", self.path)
        self.assertEqual([row["quote"] for row in first["records"]],
                         ["QUOTE-ASH", "QUOTE-ELM"])
        ash_row = next(row for row in first["records"] if row["quote"] == "QUOTE-ASH")
        self.assertEqual(ash_row["label"], 0)
        self.assertIsNone(ash_row["return_event"])

    def test_same_clock_rerun_creates_no_new_version_or_rows(self):
        first = self.replay()
        again = self.replay()

        self.assertEqual(first["version"], 1)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["version"], 1)
        self.assertEqual(again["digest"], first["digest"])
        runs = self.conn.execute(
            "SELECT count(*) FROM monthly_review_runs WHERE review=?",
            (self.BODY["review"],)).fetchone()[0]
        items = self.conn.execute(
            "SELECT count(*) FROM monthly_review_items WHERE review=?",
            (self.BODY["review"],)).fetchone()[0]
        self.assertEqual((runs, items), (1, 4))
        with open(first["latest_file"], encoding="utf-8") as handle:
            document = json.load(handle)
        self.assertEqual(document["version"], 1)
        self.assertEqual(document["digest"], first["digest"])

    def test_return_exactly_on_deadline_is_on_time(self):
        # OUT-ASH is 09:00 with 120 planned minutes -> deadline 11:00 exactly.
        self.accept_correction(event_at="11:00:00")
        result = self.replay({**self.BODY, "review": "TEST-BOUNDARY"})
        ash = next(item for item in result["items"] if item["quote"] == "QUOTE-ASH")
        self.assertEqual(ash["deadline"], "2026-04-17T11:00:00Z")
        self.assertEqual(ash["returned_at"], ash["deadline"])
        self.assertEqual(ash["destination"], "on_time")
        self.assertEqual(ash["label_reason"], "on_time")

    def test_failed_new_version_leaves_previous_summary_openable(self):
        first = self.replay({**self.BODY, "review": "TEST-FAIL-STORE"})
        self.assertEqual(first["version"], 1)

        with mock.patch.object(monthly_review, "publish_summary", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                monthly_review.replay(self.conn, {
                    **self.BODY, "review": "TEST-FAIL-STORE",
                    "as_of": "2026-05-03T12:00:00Z"})

        opened = monthly_review.open_summary(self.conn, {"review": "TEST-FAIL-STORE"})
        self.assertEqual(opened["version"], 1)
        with open(first["latest_file"], encoding="utf-8") as handle:
            latest = json.load(handle)
        self.assertEqual(latest["version"], 1)
        runs = self.conn.execute(
            "SELECT count(*) FROM monthly_review_runs WHERE review='TEST-FAIL-STORE'"
        ).fetchone()[0]
        self.assertEqual(runs, 1)

    def test_nonzero_unattributed_gap_is_rejected(self):
        self.replay({**self.BODY, "review": "TEST-GATE"})
        fake_plan = {
            "review": "TEST-GATE", "month": "2026-04", "window": {},
            "totals": {"unclassified": 2, "difference": 2}, "items": [],
            "batches": [], "revisions": [],
        }
        with mock.patch.object(monthly_review, "compute_plan", return_value=fake_plan):
            with self.assertRaisesRegex(BusinessError, "unattributed"):
                monthly_review.replay(self.conn, {
                    **self.BODY, "review": "TEST-GATE",
                    "as_of": "2026-05-03T12:00:00Z"})
        opened = monthly_review.open_summary(self.conn, {"review": "TEST-GATE"})
        self.assertEqual(opened["version"], 1)

    def test_dispatch_exposes_command_with_role_gate_and_read_entry(self):
        out = dispatch.invoke("replay-monthly-review", self.BODY, "operator", self.path)
        self.assertEqual(out["total_quotes"], 4)
        self.assertEqual(out["difference"], 0)

        with self.assertRaises(BusinessError) as error:
            dispatch.invoke("replay-monthly-review", self.BODY, "viewer", self.path)
        self.assertEqual(error.exception.status, 403)
        self.assertEqual(error.exception.code, "forbidden")

        viewed = dispatch.invoke(
            "monthly-review-summary", {"review": self.BODY["review"]}, "viewer", self.path)
        self.assertEqual(viewed["version"], 1)
        self.assertEqual(viewed["total_quotes"], 4)

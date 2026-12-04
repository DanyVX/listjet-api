"""Regression checks for lifecycle metadata and quota release outcomes."""
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

try:
    import requests
except ModuleNotFoundError:
    requests = types.ModuleType("requests")
    requests.RequestException = type("RequestException", (Exception,), {})
    sys.modules["requests"] = requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import dedupe
import jobs
from edited_row import validate_edited_row
from app_error import structured_error


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        dedupe._cache.clear()
        dedupe._cache_loaded_at.clear()
        dedupe._pending.clear()

    def test_new_states_and_legacy_record(self):
        with patch.object(dedupe, "_configured", False):
            dedupe.mark_seen("1", "store", state="previewed")
            dedupe.mark_seen("2", "store", state="rejected")
            self.assertEqual(dedupe.get_record("1", "store")["state"], "previewed")
            self.assertEqual(dedupe.get_record("2", "store")["state"], "rejected")
            dedupe._cache["store"]["3"] = {"seller_item_id": "3", "first_seen": "2026-01-01"}
            self.assertEqual(dedupe.get_record("3", "store")["state"], "legacy_processed")
            with self.assertRaises(ValueError):
                dedupe.mark_seen("4", "store", state="exported")

    def test_quota_status_when_unconfigured(self):
        with patch.object(jobs, "configured", False):
            self.assertEqual(jobs.release_quota("user", 10), "unknown")
            self.assertEqual(jobs.release_quota("user", 0), "unknown")

    def test_error_contract(self):
        payload = structured_error("unavailable", "UPSTREAM_ERROR", "unknown", job_id="123")
        self.assertEqual(payload["code"], "UPSTREAM_ERROR")
        self.assertEqual(payload["job_id"], "123")
        self.assertEqual(payload["quota_status"], "unknown")

    def test_revise_row_validation(self):
        for value in ("", "0", "-1", "NaN"):
            self.assertIn("StartPrice", validate_edited_row({"StartPrice": value}))
        for value in ("", "0", "-1", "1.5"):
            self.assertIn("Quantity", validate_edited_row({"Quantity": value}))
        self.assertEqual(validate_edited_row({"Title": "OK", "StartPrice": "5.2", "Quantity": "2"}), {})

    def test_release_outcomes(self):
        with patch.object(jobs, "configured", True), patch.object(jobs.requests, "post", create=True) as post:
            post.return_value = Mock()
            self.assertEqual(jobs.release_quota("user", 5), "released")
            post.side_effect = jobs.requests.RequestException("unavailable")
            self.assertEqual(jobs.release_quota("user", 5), "release_pending")

    def test_cancellation_is_independent_of_progress_updates(self):
        with patch.object(jobs, "configured", True), patch.object(jobs.requests, "get", create=True) as get, patch.object(jobs, "_patch") as write:
            get.return_value = Mock()
            get.return_value.json.return_value = [{"cancel_requested": True, "progress": {"stage": "search"}}]
            jobs.update_progress("job", {"stage": "build"})
            self.assertNotIn("cancel_requested", write.call_args.args[1])
            self.assertTrue(jobs.is_cancel_requested("job"))
            self.assertEqual(get.call_args.kwargs["params"]["select"], "cancel_requested,progress")
            get.return_value.json.return_value = [{"cancel_requested": False, "progress": {"cancel_requested": True}}]
            self.assertTrue(jobs.is_cancel_requested("job"))
            get.return_value.json.return_value = [{"cancel_requested": False, "progress": {}}]
            self.assertFalse(jobs.is_cancel_requested("job"))


if __name__ == "__main__":
    unittest.main()

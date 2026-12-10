import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from service_update_report import UpdateReportGenerator, release_latest_patch

# Mautic as endoflife.date listed it in December 2026: the 7.2 cycle kept getting patches after its planned EOL
# because 7.3 had not shipped yet.
MAUTIC = {
    "label": "Mautic",
    "releases": [
        {
            "name": "7.2",
            "eolFrom": "2026-09-30",
            "isEol": True,
            "latest": {"name": "7.2.3", "date": "2026-11-25"},
        },
        {
            "name": "7.1",
            "eolFrom": "2026-06-30",
            "isEol": True,
            "latest": {"name": "7.1.3", "date": "2026-07-07"},
        },
    ],
}


def check(product_data, options, service_type="service"):
    generator = UpdateReportGenerator("wodby")
    generator.resolve_eol_product_name = mock.Mock(return_value="product")
    generator.get_eol_product_data = mock.Mock(return_value=product_data)
    return generator.check_eol_options(
        "service-demo", "demo", service_type, options, options, "", "service.yml"
    )


class StaleEolDatesTest(unittest.TestCase):
    def test_patch_after_eol_skips_new_date_and_asks_for_review(self):
        result = check(MAUTIC, [{"version": "7", "tag": "7-r10"}])
        self.assertEqual(result["planned_changes"], [])
        self.assertEqual(result["updates"], [])
        messages = result["notification_groups"]["stale_eol"]
        self.assertEqual(len(messages), 1)
        self.assertIn("`7.2.3` on `2026-11-25`", messages[0])
        self.assertIn("listed EOL `2026-09-30`", messages[0])
        self.assertEqual(result["notification_groups"]["missing_eol"], [])

    def test_patch_after_eol_keeps_existing_date_for_manual_review(self):
        result = check(MAUTIC, [{"version": "7.1", "eol": "2026-01-01T00:00:00+00:00"}])
        self.assertEqual(result["planned_changes"], [])
        self.assertTrue(result["notification_groups"]["stale_eol"])

    def test_patch_after_eol_is_a_warning_for_infrastructure(self):
        result = check(MAUTIC, [{"version": "7"}], service_type="infrastructure")
        self.assertEqual(result["planned_changes"], [])
        self.assertEqual(result["notification_groups"]["stale_eol"], [])
        self.assertEqual(len(result["warnings"]), 1)

    def test_final_patch_on_eol_day_still_sets_the_date(self):
        product = {
            "label": "Python",
            "releases": [
                {"name": "3.10", "eolFrom": "2026-10-01", "latest": {"name": "3.10.22", "date": "2026-10-01"}}
            ],
        }
        result = check(product, [{"version": "3.10"}])
        self.assertEqual(result["notification_groups"]["stale_eol"], [])
        self.assertEqual(len(result["planned_changes"]), 1)
        self.assertIn("2026-10-01", result["updates"][0])

    def test_cycle_without_latest_patch_date_still_sets_the_date(self):
        product = {"label": "Demo", "releases": [{"name": "2", "eolFrom": "2027-01-31"}]}
        result = check(product, [{"version": "2"}])
        self.assertEqual(result["notification_groups"]["stale_eol"], [])
        self.assertEqual(len(result["planned_changes"]), 1)

    def test_release_latest_patch(self):
        self.assertEqual(release_latest_patch(MAUTIC["releases"][0]), ("7.2.3", "2026-11-25"))
        self.assertIsNone(release_latest_patch({"name": "1", "latest": None}))
        self.assertIsNone(release_latest_patch({"name": "1", "latest": {"name": "1.0.1", "date": "soon"}}))


if __name__ == "__main__":
    unittest.main()

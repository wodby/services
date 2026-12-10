import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from service_update_report import UpdateReportGenerator


class ImageRevisionTest(unittest.TestCase):
    def setUp(self):
        self.generator = UpdateReportGenerator("wodby")

    def pick(self, tags, git_tags, wanted="11.4", configured="11.4-3.36.4"):
        return self.generator.latest_wodby_tag(wanted, tags, set(git_tags), configured)

    def test_revision_migration_and_numeric_order(self):
        tags = ["11.4-99.0.0", "11.4-r0", "11.4-r9", "11.4-r10"]
        self.assertEqual(self.pick(tags, tags + ["99.0.0"]), "11.4-r10")

    def test_revision_requires_matching_git_alias(self):
        self.assertEqual(self.pick(["11.4-r0", "11.4-3.36.4"], ["r0", "3.36.4"]), "11.4-3.36.4")

    def test_revision_never_falls_back_to_legacy(self):
        self.assertIsNone(self.pick(["11.4-99.0.0"], ["99.0.0"], configured="11.4-r1"))

    def test_partial_registry_listing_does_not_roll_back_revision(self):
        self.assertIsNone(self.pick(["11.4-r9"], ["11.4-r9"], configured="11.4-r10"))

    def test_exact_selector_precedes_full_version(self):
        tags = ["11.4-r5", "11.4.13-r0"]
        self.assertEqual(self.pick(tags, tags), "11.4-r5")

    def test_full_version_revision_precedes_legacy_exact_selector(self):
        tags = ["11.4-3.36.4", "11.4.12-r9", "11.4.13-r0"]
        self.assertEqual(self.pick(tags, tags + ["3.36.4"]), "11.4.13-r0")

    def test_preserves_postgis_variant(self):
        tags = ["18-r9", "18-postgis-r0", "18.6-postgis-r0"]
        self.assertEqual(self.pick(tags, tags, "18", "18-postgis-1.43.1"), "18-postgis-r0")
        self.assertIsNone(self.pick(["18-r9"], tags, "18", "18-postgis-r0"))

    def test_does_not_select_development_images(self):
        tags = ["8.5-dev-macos-r9", "8.5-dev-r9", "8.5-r0"]
        self.assertEqual(self.pick(tags, tags, "8.5", "8.5-4.71.5"), "8.5-r0")
        self.assertEqual(self.pick(tags, tags, "8.5", "8.5-dev-macos-4.71.5"), "8.5-dev-macos-r9")

    def test_legacy_fallback_requires_repository_release(self):
        self.assertEqual(self.pick(["11.4-3.36.4"], ["3.36.4"]), "11.4-3.36.4")
        self.assertIsNone(self.pick(["11.4-3.36.4"], []))

    def test_changelog_maps_full_version_aliases_through_their_annotation(self):
        messages = {
            ("mariadb", "11.4.12-r5"): "wodby/mariadb:11.4.12-r5 from image release r36",
            ("mariadb", "11.4.13-r0"): "wodby/mariadb:11.4.13-r0 from image release r37",
            ("mariadb", "r37"): "MariaDB updates: 11.4.12 -> 11.4.13",
        }
        self.generator.wodby_release_message = lambda repo, tag: messages.get((repo, tag))
        self.generator.get_github_tag_note = lambda _owner, repo, tag: {"message": messages[(repo, tag)]} if (repo, tag) in messages else None
        changelog = self.generator.get_image_changelog("wodby/mariadb", "11.4.12-r5", "11.4.13-r0")
        self.assertEqual([(e["revision"], e["title"]) for e in changelog["entries"]], [("r37", "MariaDB updates: 11.4.12 -> 11.4.13")])
        self.assertIsNone(changelog["fallback"])

    def test_changelog_without_previous_tag_is_empty(self):
        changelog = self.generator.get_image_changelog("wodby/mariadb", None, "11.4.13-r0")
        self.assertEqual(changelog, {"entries": [], "gaps": [], "fallback": None})

    def test_chart_fallback_extracts_upstream_version(self):
        self.generator.get_wodby_chart_image_tag = lambda _: "0.69-r12"
        result = self.generator.configured_fallback_source_versions(
            {"current_field": "wodby_chart_image_tag"}, [], None, "frpc", None
        )
        self.assertEqual(str(result[0][0]), "0.69")
        self.assertEqual(result[0][1], "0.69-r12")

    def test_rolling_release_option_advances_across_monthly_lines(self):
        tags = ["2026.7-r35", "2026.11-r34", "2026.12-r35", "2026.12.0-r0"]
        self.assertEqual(self.pick(tags, tags, "release", "2026.11-r34"), "2026.12-r35")
        # ESR numeric option still stays on 2026.7.
        self.assertEqual(self.pick(tags, tags, "2026.7", "2026.7-r34"), "2026.7-r35")

    def test_pinned_esr_channel_tracks_configured_line_without_jumping_to_monthly(self):
        tags = ["2026.7-r34", "2026.7-r35", "2026.11-r35", "2026.12-r35", "2026.7.7-r1"]
        self.assertEqual(self.pick(tags, tags, "esr", "2026.7-r34"), "2026.7-r35")
        # Never rolls back within its configured line.
        self.assertIsNone(self.pick(["2026.7-r34", "2026.12-r36"], ["2026.7-r34", "2026.12-r36"], "esr", "2026.7-r35"))
        # Once explicitly moved to 2027.1, tracks 2027.1 revisions.
        next_esr = ["2026.7-r40", "2027.1-r40", "2027.2-r40"]
        self.assertEqual(self.pick(next_esr, next_esr, "esr", "2027.1-r39"), "2027.1-r40")

    def test_rolling_latest_option_advances_across_years_and_keeps_granularity(self):
        tags = ["2026-r34", "2026.12-r34", "2026.12.6-r0"]
        self.assertEqual(self.pick(tags, tags, "latest", "2026-r33"), "2026-r34")
        next_year = ["2026-r34", "2027-r35", "2027.1-r35", "2027.1.0-r0"]
        self.assertEqual(self.pick(next_year, next_year, "latest", "2026-r34"), "2027-r35")

    def test_rolling_option_never_rolls_back(self):
        older_line = ["2026.7-r36", "2026.11-r35"]
        self.assertIsNone(self.pick(older_line, older_line, "release", "2026.12-r35"))
        older_rev = ["2026.12-r34"]
        self.assertIsNone(self.pick(older_rev, older_rev, "release", "2026.12-r35"))

    def test_rolling_options_skip_eol_and_missing_source_notifications(self):
        # Single rolling option (e.g. OpenClaw) produces no missing-EOL or missing-source warnings.
        self.generator.resolve_eol_product_name = lambda _repo, _name: None
        openclaw_res = self.generator.check_eol_options(
            "service-openclaw",
            "openclaw",
            "service",
            [{"version": "latest", "tag": "2026-r33", "default": True}],
            [{"version": "latest", "tag": "2026-r33", "default": True}],
            "",
            "service.yml",
        )
        self.assertEqual(openclaw_res["warnings"], [])
        self.assertEqual(
            openclaw_res["notification_groups"],
            {"major_version": [], "helm_major_version": [], "missing_eol": [], "missing_version_source": [], "stale_eol": []},
        )

        # Mixed rolling + versioned ESR (e.g. Discourse) checks EOL only for 2026.7.
        self.generator.resolve_eol_product_name = lambda _repo, _name: "discourse"
        self.generator.get_eol_product_data = lambda _name: {
            "label": "Discourse",
            "releases": [{"name": "2026.7", "eolFrom": "2027-03-30", "isEol": False}],
        }
        discourse_res = self.generator.check_eol_options(
            "service-discourse",
            "discourse",
            "service",
            [
                {"version": "release", "tag": "2026.11-r34", "default": True},
                {"version": "2026.7", "tag": "2026.7-r34", "eol": "2027-03-30T00:00:00+00:00"},
            ],
            [
                {"version": "release", "tag": "2026.11-r34", "default": True},
                {"version": "2026.7", "tag": "2026.7-r34", "eol": "2027-03-30T00:00:00+00:00"},
            ],
            "",
            "service.yml",
        )
        self.assertEqual(discourse_res["warnings"], [])
        self.assertEqual(discourse_res["notification_groups"]["missing_eol"], [])

        # All-named-channel service (Discourse with release + esr) emits no EOL or source warnings.
        discourse_channels_res = self.generator.check_eol_options(
            "service-discourse",
            "discourse",
            "service",
            [
                {"version": "release", "tag": "2026.11-r34", "default": True},
                {"version": "esr", "tag": "2026.7-r34"},
            ],
            [
                {"version": "release", "tag": "2026.11-r34", "default": True},
                {"version": "esr", "tag": "2026.7-r34"},
            ],
            "",
            "service.yml",
        )
        self.assertEqual(discourse_channels_res["warnings"], [])
        self.assertEqual(
            discourse_channels_res["notification_groups"],
            {"major_version": [], "helm_major_version": [], "missing_eol": [], "missing_version_source": [], "stale_eol": []},
        )


if __name__ == "__main__":
    unittest.main()

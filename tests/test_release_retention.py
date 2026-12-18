# SPDX-License-Identifier: BSD-2-Clause
import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from helpers import record
from intelbrew.core import Error
from intelbrew.release_retention import referenced_releases

from intelbrew.release_retention import active_release_tags, select_releases


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_SPEC = importlib.util.spec_from_file_location(
    "release_retention_script", ROOT / "scripts/release-retention.py"
)
retention_script = importlib.util.module_from_spec(SCRIPT_SPEC)
SCRIPT_SPEC.loader.exec_module(retention_script)


NOW = datetime(2026, 9, 10, tzinfo=timezone.utc)


def release(tag, days, *, draft=False):
    created = NOW - timedelta(days=days)
    return {"tagName": tag, "createdAt": created.isoformat().replace("+00:00", "Z"), "isDraft": draft}


class RetentionSafetyTests(unittest.TestCase):
    # These two were module-level functions. CI runs ``unittest discover``,
    # which collects TestCase methods only, so they never ran.
    def test_retention_keeps_referenced_active_and_newest_unreferenced(self):
        releases = [
            release("intel-1-1-tool", 40),
            release("intel-2-1-tool", 35),
            release("intel-6-1-tool", 10),
            release("intel-3-1-tool", 40),
            release("intel-4-1-other", 40),
            release("intel-5-1-draft", 10, draft=True),
            release("intel-7-1-draft", 1, draft=True),
        ]
        selected = select_releases(releases, referenced={"intel-1-1-tool"},
                                   active={"intel-3-1-tool"}, now=NOW)
        self.assertEqual([item["tagName"] for item in selected],
                         ["intel-2-1-tool", "intel-5-1-draft"])

    def test_active_release_tags_come_from_open_bottle_prs(self):
        self.assertEqual(
            active_release_tags([{"headRefName": "bottles/intel-2-1-tool"},
                                 {"headRefName": "feature/nope"}]),
            {"intel-2-1-tool"},
        )

    def test_active_release_tags_accepts_github_api_head_shape(self):
        self.assertEqual(
            active_release_tags([{"head": {"ref": "bottles/intel-2-1-tool"}},
                                 {"head": {"ref": "feature/nope"}}]),
            {"intel-2-1-tool"},
        )

    def test_referenced_releases_rejects_missing_registry_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(Error, "registry"):
                referenced_releases(Path(directory) / "registry")

    def test_referenced_releases_rejects_malformed_registry_record(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / "registry"
            registry.mkdir()
            (registry / "tool.json").write_text(
                json.dumps(record(release=None)), encoding="utf-8"
            )

            with self.assertRaises(Error):
                referenced_releases(registry)

    def test_referenced_releases_validates_and_collects_records(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / "registry"
            registry.mkdir()
            for name, release in (("tool", "intel-1-1-tool"), ("other", "intel-2-1-other")):
                (registry / f"{name}.json").write_text(
                    json.dumps(record(name=name, release=release)), encoding="utf-8"
                )

            self.assertEqual(
                referenced_releases(registry),
                {"intel-1-1-tool", "intel-2-1-other"},
            )

    def test_open_pull_requests_uses_paginated_api_and_flattens_pages(self):
        pages = [
            [{"head": {"ref": "bottles/intel-1-1-tool"}}],
            [{"head": {"ref": "bottles/intel-2-1-tool"}}],
        ]
        with patch.object(retention_script, "gh_json", return_value=pages) as gh_json:
            pulls = retention_script.open_pull_requests()

        self.assertEqual(
            active_release_tags(pulls), {"intel-1-1-tool", "intel-2-1-tool"}
        )
        gh_json.assert_called_once_with([
            "api", "--paginate", "--slurp",
            "repos/adriank1410/homebrew-intel/pulls?state=open&per_page=100",
        ])

    def test_release_listing_is_not_cut_off_at_the_newest_thousand(self):
        # 1000 releases covered about 17 days in November 2026, less than the
        # 30-day threshold, so a 1000-release list never held a candidate.
        listed = [{"tagName": f"intel-{i}-1-tool"} for i in range(1500)]
        with patch.object(retention_script, "gh_json", return_value=listed) as gh_json:
            self.assertEqual(retention_script.all_releases(), listed)
        arguments = gh_json.call_args.args[0]
        self.assertEqual(arguments[:2], ["release", "list"])
        limit = int(arguments[arguments.index("--limit") + 1])
        self.assertEqual(limit, retention_script.RELEASE_LIST_LIMIT)
        self.assertGreaterEqual(limit, 100_000)

    def test_release_listing_refuses_a_list_that_reaches_the_limit(self):
        listed = [{"tagName": f"intel-{i}-1-tool"} for i in range(3)]
        with patch.object(retention_script, "RELEASE_LIST_LIMIT", 3), \
                patch.object(retention_script, "gh_json", return_value=listed):
            with self.assertRaisesRegex(Error, "partial list"):
                retention_script.all_releases()
        with patch.object(retention_script, "gh_json", return_value={"tagName": "x"}):
            with self.assertRaisesRegex(Error, "invalid release list"):
                retention_script.all_releases()

    def test_main_selects_from_the_complete_release_list(self):
        import io, sys
        # main() compares against the real clock, not the fixed NOW above.
        today = datetime.now(timezone.utc)
        def listed(tag, days):
            created = today - timedelta(days=days)
            return {"tagName": tag, "createdAt": created.isoformat().replace("+00:00", "Z"),
                    "isDraft": False}
        old = [listed(f"intel-{i}-1-tool", 40 + i) for i in range(1, 4)]
        recent = [listed(f"intel-{100 + i}-1-tool", 1) for i in range(1200)]
        with patch.object(sys, "argv", ["release-retention.py"]), \
                patch.dict("os.environ", {"INTELBREW_RETENTION_APPLY": "false"}), \
                patch.object(retention_script, "gh_json", return_value=recent + old), \
                patch.object(retention_script, "open_pull_requests", return_value=[]), \
                patch.object(retention_script, "referenced_releases", return_value=set()), \
                patch.object(retention_script, "gh") as gh, \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(retention_script.main(), 0)
        self.assertIn("DRY-RUN: 3 releases selected for deletion", out.getvalue())
        gh.assert_not_called()

    def test_default_cap_exceeds_the_daily_publication_rate(self):
        import io, sys
        today = datetime.now(timezone.utc)
        listed = [{"tagName": f"intel-{i}-1-tool", "isDraft": False,
                   "createdAt": (today - timedelta(days=40 + i)).isoformat().replace("+00:00", "Z")}
                  for i in range(1, 252)]
        with patch.object(sys, "argv", ["release-retention.py"]), \
                patch.dict("os.environ", {"INTELBREW_RETENTION_APPLY": "false"}), \
                patch.object(retention_script, "gh_json", return_value=listed), \
                patch.object(retention_script, "open_pull_requests", return_value=[]), \
                patch.object(retention_script, "referenced_releases", return_value=set()), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(retention_script.main(), 0)
        # 251 old releases of one formula: the newest stays, 250 qualify, 200 are taken.
        self.assertIn("DRY-RUN: 200 releases selected for deletion", out.getvalue())
        workflow = (ROOT / ".github/workflows/release-retention.yml").read_text(encoding="utf-8")
        self.assertIn("timeout-minutes: 20", workflow)

    def test_workflow_deletes_only_from_main(self):
        workflow = (ROOT / ".github/workflows/release-retention.yml").read_text(encoding="utf-8")
        self.assertIn(
            "INTELBREW_RETENTION_APPLY: ${{ github.ref == 'refs/heads/main' && "
            "(github.event_name == 'schedule' || inputs.apply) }}", workflow)
        self.assertEqual(workflow.count("INTELBREW_RETENTION_APPLY:"), 1)

    def test_apply_deletes_with_captured_output_so_5xx_is_retried(self):
        calls = []
        def fake_gh(arguments, **kwargs):
            calls.append((arguments, kwargs))
            return ""
        with patch.object(retention_script, "gh", side_effect=fake_gh):
            retention_script.delete_release("intel-1-1-tool")
        self.assertEqual(calls, [(["release", "delete", "intel-1-1-tool", "--repo", retention_script.REPOSITORY,
                                   "--yes", "--cleanup-tag"], {})])

    def test_delete_completed_behind_an_error_removes_the_tag(self):
        import io, sys
        calls = []
        def fake_gh(arguments, **kwargs):
            calls.append(arguments)
            if arguments[0] == "release":
                raise Error("gh failed (1): release not found")
            if arguments[:2] == ["api", f"repos/{retention_script.REPOSITORY}/releases/tags/intel-1-1-qt%2Bx"]:
                raise Error("gh failed (1): gh: Not Found (HTTP 404)")
            return ""
        with patch.object(retention_script, "gh", side_effect=fake_gh), \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            retention_script.delete_release("intel-1-1-qt+x")
        self.assertEqual(calls[-1], ["api", "-X", "DELETE",
                                     f"repos/{retention_script.REPOSITORY}/git/refs/tags/intel-1-1-qt%2Bx"])
        self.assertIn("::warning::Release intel-1-1-qt+x is gone", err.getvalue())

    def test_tag_cleanup_accepts_a_tag_that_is_already_gone(self):
        for message in ("gh failed (1): gh: Not Found (HTTP 404)",
                        "gh failed (1): gh: Reference does not exist (HTTP 422)"):
            with self.subTest(message=message), \
                    patch.object(retention_script, "gh", side_effect=Error(message)):
                retention_script.delete_tag("intel-1-1-tool")
        with patch.object(retention_script, "gh",
                          side_effect=Error("gh failed (1): gh: Repository rule violations found (HTTP 422)")):
            with self.assertRaisesRegex(Error, "rule violations"):
                retention_script.delete_tag("intel-1-1-tool")

    def test_failed_delete_of_a_release_that_still_exists_fails(self):
        def fake_gh(arguments, **kwargs):
            if arguments[0] == "release":
                raise Error("gh failed (1): HTTP 502: Server Error")
            return "123"
        with patch.object(retention_script, "gh", side_effect=fake_gh):
            with self.assertRaisesRegex(Error, "HTTP 502"):
                retention_script.delete_release("intel-1-1-tool")

    def test_failed_draft_delete_is_not_taken_for_a_completed_one(self):
        calls = []
        def fake_gh(arguments, **kwargs):
            calls.append(arguments)
            if arguments[0] == "release":
                raise Error("gh failed (1): HTTP 500: Server Error")
            raise Error("gh failed (1): gh: Not Found (HTTP 404)")
        with patch.object(retention_script, "gh", side_effect=fake_gh):
            with self.assertRaisesRegex(Error, "HTTP 500"):
                retention_script.delete_release("intel-1-1-tool", draft=True)
        self.assertEqual(len(calls), 1)

    def test_main_summary_pluralization(self):
        import io, sys
        for count, expected in [(1, "DRY-RUN: 1 release selected for deletion"),
                                (2, "DRY-RUN: 2 releases selected for deletion"),
                                (0, "DRY-RUN: 0 releases selected for deletion")]:
            with self.subTest(count=count), \
                    patch.object(sys, "argv", ["release-retention.py"]), \
                    patch.object(retention_script, "gh_json", return_value=[]), \
                    patch.object(retention_script, "open_pull_requests", return_value=[]), \
                    patch.object(retention_script, "referenced_releases", return_value=set()), \
                    patch.object(retention_script, "select_releases", return_value=[{"tagName": f"t{i}"} for i in range(count)]), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                retention_script.main()
                self.assertIn(expected, out.getvalue())
                self.assertNotIn("release(s)", out.getvalue())


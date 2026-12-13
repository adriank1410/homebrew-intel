# SPDX-License-Identifier: BSD-2-Clause
import importlib.util
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "update_homebrew_pins", ROOT / "scripts/update-homebrew-pins.py")
pins = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pins)


class HomebrewPinUpdateTests(unittest.TestCase):
    def test_pin_maintenance_checks_upstream_every_three_hours(self):
        workflow = json.loads(subprocess.check_output([
            "ruby", "-ryaml", "-rjson", "-e",
            "puts JSON.generate(YAML.load_file(ARGV[0]))",
            str(ROOT / ".github/workflows/homebrew-pins.yml")], text=True))
        triggers = workflow.get("on", workflow.get("true"))
        self.assertEqual(triggers["schedule"], [{"cron": "25 */3 * * *"}])

    @staticmethod
    def _workflow():
        return json.loads(subprocess.check_output([
            "ruby", "-ryaml", "-rjson", "-e",
            "puts JSON.generate(YAML.load_file(ARGV[0]))",
            str(ROOT / ".github/workflows/homebrew-pins.yml")], text=True))

    def test_completed_bottle_runs_on_main_also_trigger_pin_maintenance(self):
        workflow = self._workflow()
        triggers = workflow.get("on", workflow.get("true"))
        self.assertEqual(triggers["workflow_run"],
                         {"workflows": ["Sequoia Intel bottles"], "types": ["completed"]})
        condition = workflow["jobs"]["refresh"]["if"]
        self.assertIn("github.event.workflow_run.head_branch == 'main'", condition)
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository",
                      condition)
        steps = workflow["jobs"]["refresh"]["steps"]
        names = [step.get("id") or step.get("name") for step in steps]
        self.assertLess(names.index("due"), names.index("app-token"))
        for step in steps[names.index("due") + 1:]:
            self.assertEqual(step.get("if"), "steps.due.outputs.due == 'true'")

    def _due(self, event, pinned_hours_ago, *, later_edit_hours_ago=None, pinned=True):
        steps = self._workflow()["jobs"]["refresh"]["steps"]
        script = next(step["run"] for step in steps if step.get("id") == "due")
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True, env=env)
            (repo / "policy").mkdir()

            def commit(content, hours_ago):
                (repo / "policy/config.json").write_text(content)
                subprocess.run(["git", "add", "policy/config.json"], cwd=repo, check=True, env=env)
                when = f"@{int(time.time() - hours_ago * 3600)} +0000"
                subprocess.run(["git", "commit", "-q", "-m", "policy"], cwd=repo, check=True,
                               env={**env, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})

            pair = '  "brew_commit": "aaa",\n  "core_commit": "bbb",\n' if pinned else ""
            commit("{\n" + pair + '  "x": 1\n}\n', pinned_hours_ago)
            if later_edit_hours_ago is not None:
                commit("{\n" + pair + '  "x": 2\n}\n', later_edit_hours_ago)
            subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"],
                           cwd=repo, check=True, env=env)
            output = repo / "output"
            output.write_text("")
            result = subprocess.run(["bash", "-c", script], cwd=repo, capture_output=True, text=True,
                                    env={**env, "EVENT_NAME": event, "GITHUB_OUTPUT": str(output)})
            if result.returncode:
                return f"exit {result.returncode}: {result.stderr.strip()}"
            return output.read_text().strip()

    def test_sweep_triggered_checks_keep_the_six_hour_cadence(self):
        self.assertEqual(self._due("workflow_run", 1), "due=false")
        self.assertEqual(self._due("workflow_run", 3.1), "due=false")
        self.assertEqual(self._due("workflow_run", 5.9), "due=false")
        self.assertEqual(self._due("workflow_run", 6.1), "due=true")
        self.assertEqual(self._due("workflow_dispatch", 0.1), "due=true")
        self.assertEqual(self._due("workflow_run", 2.9), "due=false")

    def test_scheduled_checks_keep_the_same_six_hour_cadence(self):
        # Pins changed at 22:04 and again at 22:52 UTC on 12 December because
        # the 22:28 scheduled run ignored the sweep-triggered change.
        self.assertEqual(self._due("schedule", 0.8), "due=false")
        self.assertEqual(self._due("schedule", 3.1), "due=false")
        self.assertEqual(self._due("schedule", 5.9), "due=false")
        self.assertEqual(self._due("schedule", 6.1), "due=true")
        self.assertEqual(self._due("schedule", 7, later_edit_hours_ago=0.5), "due=true")

    def test_only_a_pin_change_resets_the_sweep_triggered_clock(self):
        self.assertEqual(self._due("workflow_run", 7, later_edit_hours_ago=0.5), "due=true")

    def test_sweep_triggered_check_fails_without_a_pin_history(self):
        self.assertEqual(self._due("workflow_run", 5, pinned=False),
                         "exit 1: Cannot read when the pins last changed on main")

    def test_maintenance_workflow_updates_a_current_branch_with_app_auth(self):
        workflow = json.loads(subprocess.check_output([
            "ruby", "-ryaml", "-rjson", "-e",
            "puts JSON.generate(YAML.load_file(ARGV[0]))",
            str(ROOT / ".github/workflows/homebrew-pins.yml")], text=True))
        job = workflow["jobs"]["refresh"]
        self.assertEqual(workflow["concurrency"], {
            "group": "homebrew-pin-maintenance", "cancel-in-progress": False})
        script = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("git fetch origin main", script)
        self.assertIn("git merge --no-edit origin/main", script)
        self.assertIn("git ls-remote --exit-code --heads origin", script)
        self.assertNotIn("|| true", script)
        self.assertNotIn("pr merge", script)
        self.assertTrue(any(step.get("id") == "app-token" for step in job["steps"]))
        operations = (ROOT / "docs/OPERATIONS.md").read_text()
        self.assertIn(
            "squash-merges that pull request after the required `tests` check",
            operations,
        )
        self.assertNotIn("It never merges the proposal", operations)

    def test_resolve_pins_reads_both_heads_before_returning(self):
        responses = iter(("a" * 40 + "\trefs/heads/main\n",
                          "b" * 40 + "\trefs/heads/main\n"))
        runner = Mock(side_effect=lambda command: next(responses))

        self.assertEqual(pins.resolve_pins(runner), {
            "brew_commit": "a" * 40,
            "core_commit": "b" * 40,
        })
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(runner.call_args_list[0].args[0][-1], "refs/heads/main")
        self.assertEqual(runner.call_args_list[1].args[0][-1], "refs/heads/main")

    def test_resolve_pins_rejects_malformed_remote_without_writing(self):
        with self.assertRaisesRegex(pins.Error, "Cannot resolve"):
            pins.resolve_pins(Mock(return_value="not-a-sha refs/heads/main\n"))

    def test_second_remote_failure_leaves_policy_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            original = '{"schema": 1, "repository": "adriank1410/homebrew-intel"}\n'
            config.write_text(original)
            with patch.object(pins, "CONFIG_PATH", config), patch.object(
                    pins.subprocess, "check_output", side_effect=[
                        "a" * 40 + " refs/heads/main\n",
                        subprocess.CalledProcessError(128, ["git", "ls-remote"])]):
                with self.assertRaisesRegex(pins.Error, "Cannot resolve core_commit"):
                    pins.main(["--write"])
            self.assertEqual(config.read_text(), original)

    def test_update_config_changes_only_the_two_pin_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = {"schema": 1, "repository": "adriank1410/homebrew-intel",
                        "brew_commit": "c" * 40, "max_graph_nodes": 4}
            path.write_text(json.dumps(original, indent=2) + "\n")

            self.assertTrue(pins.update_config(path, {
                "brew_commit": "a" * 40, "core_commit": "b" * 40,
            }))
            updated = json.loads(path.read_text())
            self.assertEqual(updated["brew_commit"], "a" * 40)
            self.assertEqual(updated["core_commit"], "b" * 40)
            self.assertEqual(updated["max_graph_nodes"], 4)
            self.assertFalse(pins.update_config(path, {
                "brew_commit": "a" * 40, "core_commit": "b" * 40,
            }))

    def test_update_config_rejects_unexpected_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"schema": 1, "repository": "other"}))
            with self.assertRaisesRegex(pins.Error, "Unexpected configuration"):
                pins.update_config(path, {"brew_commit": "a" * 40,
                                          "core_commit": "b" * 40})


if __name__ == "__main__":
    unittest.main()

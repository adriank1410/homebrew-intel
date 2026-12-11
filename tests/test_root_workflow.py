# SPDX-License-Identifier: BSD-2-Clause
import json
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    return json.loads(subprocess.check_output(
        ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_file(ARGV[0]))",
         str(ROOT / ".github/workflows" / name)], text=True))


class RootWorkflowTests(unittest.TestCase):
    def test_bottle_gems_are_not_unconditionally_bootstrapped_for_noop_runs(self):
        steps = workflow("bottle-root.yml")["jobs"]["build"]["steps"]
        self.assertFalse(any("install-bundler-gems" in step.get("run", "") for step in steps))

    def test_caller_fans_out_complete_root_pipelines_with_bounded_concurrency(self):
        document = workflow("bottles.yml")
        job = document["jobs"]["root-pipeline"]
        self.assertEqual(job["uses"], "./.github/workflows/bottle-root.yml")
        self.assertEqual(job["strategy"]["max-parallel"], 5)
        self.assertFalse(job["strategy"]["fail-fast"])
        self.assertEqual(job["with"], {
            "root": "${{ matrix.root }}",
            "core_commit": "${{ needs.plan.outputs.core_commit }}",
        })
        self.assertEqual(job["secrets"], {
            "app_private_key": "${{ secrets.INTELBREW_APP_PRIVATE_KEY }}",
        })
        self.assertEqual(job["permissions"], {
            "contents": "read",
            "actions": "read",
            "id-token": "write",
            "attestations": "write",
        })
        self.assertNotIn("inherit", json.dumps(job))
        self.assertIn("github.event_name == 'schedule'", job["if"])
        self.assertIn("inputs.formula == 'all'", job["if"])

    def test_root_lock_uses_canonical_planned_root_not_raw_dispatch(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("root_lock_planner", ROOT / "scripts/plan-workflow.py")
        planner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(planner)
        for requested in ("simdutf", " simdutf ", "homebrew/core/simdutf"):
            self.assertEqual(planner.requested_roots(requested, ["simdutf"], allow_csv=True), ["simdutf"])
        job = workflow("bottles.yml")["jobs"]["root-pipeline"]
        self.assertEqual(job["concurrency"], {
            "group": "intelbrew-root-${{ github.ref }}-${{ matrix.root }}",
            "cancel-in-progress": False,
        })

    def test_manual_single_root_does_not_wait_for_sweep(self):
        group = workflow("bottles.yml")["concurrency"]["group"]
        self.assertIn("github.event_name == 'workflow_dispatch'", group)
        self.assertIn("inputs.formula != 'all'", group)
        self.assertIn("!contains(inputs.formula, ',')", group)
        self.assertIn("format('-{0}', inputs.formula)", group)
        self.assertIn("${{ github.ref }}", group)

    def test_only_full_sweeps_share_the_replaceable_sweep_group(self):
        group = workflow("bottles.yml")["concurrency"]["group"]
        prefix, single, other, sweep = (
            "intelbrew-bottles-${{ github.ref }}${{ ",
            "github.event_name == 'workflow_dispatch' && inputs.formula != 'all' && "
            "!contains(inputs.formula, ',') && format('-{0}', inputs.formula)",
            "(github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && "
            "inputs.formula != 'all')) && format('-run-{0}', github.run_id)",
            "''",
        )
        self.assertEqual(group, prefix + " || ".join((single, other, sweep)) + " }}")

        def suffix(event, formula):
            # The same expression, evaluated the way GitHub does: && before ||.
            dispatch = event == "workflow_dispatch"
            if dispatch and formula != "all" and "," not in formula:
                return f"-{formula}"
            if event == "push" or (dispatch and formula != "all"):
                return "-run-RUN"
            return ""
        self.assertEqual(suffix("schedule", ""), "")
        self.assertEqual(suffix("workflow_dispatch", "all"), "")
        self.assertEqual(suffix("workflow_dispatch", "simdutf"), "-simdutf")
        self.assertEqual(suffix("workflow_dispatch", "simdjson,gnupg"), "-run-RUN")
        self.assertEqual(suffix("push", ""), "-run-RUN")

    def test_root_workflow_declares_explicit_inputs_and_secret(self):
        document = workflow("bottle-root.yml")
        trigger = document.get("on", document.get("true"))
        call = trigger["workflow_call"]
        self.assertEqual(call["inputs"], {
            "root": {"description": "Formula root", "required": True, "type": "string"},
            "core_commit": {"description": "Pinned Homebrew/core commit", "required": True, "type": "string"},
        })
        self.assertEqual(call["secrets"], {"app_private_key": {"required": True}})

    def test_root_workflow_keeps_build_verify_publish_in_one_run(self):
        jobs = workflow("bottle-root.yml")["jobs"]
        self.assertEqual(set(jobs), {"build", "verify", "publish"})

        build = jobs["build"]
        self.assertEqual(build["name"], "build (${{ inputs.root }})")
        self.assertEqual(build["runs-on"], "macos-15-intel")
        self.assertNotIn("needs", build)
        self.assertEqual(build.get("outputs"), {
            "held": "${{ steps.build.outputs.held }}",
            "repeatable_hold": "${{ steps.build.outputs.repeatable_hold }}",
        })
        self.assertEqual(build["permissions"]["actions"], "read")
        build_upload = next(step for step in build["steps"]
                            if step.get("uses", "").startswith("actions/upload-artifact@")
                            and step.get("with", {}).get("name") == "candidate-${{ inputs.root }}")
        self.assertEqual(build_upload["with"]["name"], "candidate-${{ inputs.root }}")

        verify = jobs["verify"]
        self.assertEqual(verify["name"], "verify (${{ inputs.root }})")
        self.assertEqual(verify["needs"], "build")
        self.assertEqual(
            verify.get("if"),
            "needs.build.result == 'success' && needs.build.outputs.held != 'true'",
        )
        self.assertEqual(verify["runs-on"], "macos-15-intel")
        download = next(step for step in verify["steps"]
                        if step.get("uses", "").startswith("actions/download-artifact@"))
        self.assertEqual(download["with"]["name"], "candidate-${{ inputs.root }}")
        verify_upload = next(step for step in verify["steps"]
                             if step.get("uses", "").startswith("actions/upload-artifact@"))
        self.assertEqual(verify_upload["with"]["name"], "verified-${{ inputs.root }}")

        publish = jobs["publish"]
        self.assertEqual(publish["name"], "publish (${{ inputs.root }})")
        self.assertEqual(publish["needs"], "verify")
        self.assertEqual(publish["runs-on"], "ubuntu-24.04")
        self.assertIn("refs/heads/main", publish["if"])
        self.assertIn("needs.verify.result == 'success'", publish["if"])
        self.assertIn("github.repository == 'adriank1410/homebrew-intel'", publish["if"])
        self.assertEqual(publish["permissions"], {
            "contents": "read",
            "actions": "read",
            "id-token": "write",
            "attestations": "write",
        })
        publish_download = next(step for step in publish["steps"]
                                if step.get("uses", "").startswith("actions/download-artifact@"))
        self.assertEqual(publish_download["with"]["name"], "verified-${{ inputs.root }}")
        self.assertTrue(any(step.get("uses", "").startswith("actions/attest@")
                            for step in publish["steps"]))
        token = next(step for step in publish["steps"]
                      if step.get("uses", "").startswith("actions/create-github-app-token@"))
        self.assertEqual(token["with"]["private-key"], "${{ secrets.app_private_key }}")
        operation = next(step for step in publish["steps"]
                         if "intelbrew.publish" in step.get("run", ""))
        self.assertEqual(operation["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token }}")

    def test_recovery_recognises_every_attestation_step_by_name(self):
        from intelbrew.recovery import ATTESTATION_STEP_NAMES
        steps = workflow("bottle-root.yml")["jobs"]["publish"]["steps"]
        attests = [step for step in steps if step.get("uses", "").startswith("actions/attest@")]
        self.assertEqual({step["name"] for step in attests}, ATTESTATION_STEP_NAMES)
        # Recovery reads a "failure" conclusion as "no attestation"; GitHub only
        # reports one for a step without continue-on-error, so only the last
        # attempt may run without it.
        self.assertEqual([step.get("continue-on-error", False) for step in attests],
                         [True] * (len(attests) - 1) + [False])

    def test_publish_attestation_retries_twice_and_the_last_attempt_fails_the_job(self):
        steps = workflow("bottle-root.yml")["jobs"]["publish"]["steps"]
        attests = [step for step in steps if step.get("uses", "").startswith("actions/attest@")]
        self.assertEqual([step["id"] for step in attests], ["attest-1", "attest-2", "attest-3"])
        for step in attests:
            self.assertEqual(step["uses"], attests[0]["uses"])
            self.assertEqual(step["with"], attests[0]["with"])
        self.assertEqual(attests[0]["if"], "steps.validate.outputs.has_bottles == 'true'")
        names = [step.get("name") for step in steps]
        first_wait = steps[names.index("Wait before retrying the attestation")]
        last_wait = steps[names.index("Wait before the last attestation")]
        self.assertEqual((first_wait["if"], first_wait["run"]),
                         ("steps.attest-1.outcome == 'failure'", "sleep 20"))
        self.assertEqual((last_wait["if"], last_wait["run"]),
                         ("steps.attest-2.outcome == 'failure'", "sleep 40"))
        order = [steps.index(attests[0]), steps.index(first_wait), steps.index(attests[1]),
                 steps.index(last_wait), steps.index(attests[2])]
        self.assertEqual(order, sorted(order))
        self.assertTrue(attests[0]["continue-on-error"])
        self.assertTrue(attests[1]["continue-on-error"])
        self.assertNotIn("continue-on-error", attests[2])
        self.assertEqual(attests[1]["if"], "steps.attest-1.outcome == 'failure'")
        self.assertEqual(attests[2]["if"],
                         "steps.attest-1.outcome == 'failure' && steps.attest-2.outcome != 'success'")
        fail = next(step for step in steps
                    if step.get("name") == "Fail the job when the attestation did not succeed")
        self.assertIn("steps.validate.outputs.has_bottles == 'true'", fail["if"])
        for number in (1, 2, 3):
            self.assertIn(f"steps.attest-{number}.outcome != 'success'", fail["if"])
        self.assertEqual(fail["run"], "exit 1")
        self.assertLess(names.index("Fail the job when the attestation did not succeed"),
                        names.index("Publish immutable release and attested registry PR"))

    def test_artifact_uploads_retry_twice_and_the_last_attempt_fails_the_job(self):
        document = workflow("bottle-root.yml")
        expected = {
            "build": ("candidate-${{ inputs.root }}", "upload-candidate"),
            "verify": ("verified-${{ inputs.root }}", "upload-verified"),
        }
        for stage, (artifact, prefix) in expected.items():
            steps = document["jobs"][stage]["steps"]
            uploads = [step for step in steps
                       if step.get("uses", "").startswith("actions/upload-artifact@")
                       and step.get("with", {}).get("name") == artifact]
            self.assertEqual([step["id"] for step in uploads],
                             [f"{prefix}-1", f"{prefix}-2", f"{prefix}-3"])
            for step in uploads:
                self.assertTrue(step["uses"].startswith(
                    "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"))
                self.assertEqual(step["with"]["name"], artifact)
                self.assertEqual(step["with"]["if-no-files-found"], "error")
                self.assertGreaterEqual(step["with"]["retention-days"], 35)
                self.assertEqual(step["with"]["compression-level"], 0)
            if stage == "build":
                self.assertEqual(
                    uploads[0]["if"],
                    "steps.build.outcome == 'success' && steps.build.outputs.held != 'true'",
                )
            else:
                self.assertNotIn("if", uploads[0])
            self.assertIs(uploads[0].get("continue-on-error"), True)
            self.assertNotIn("overwrite", uploads[0]["with"])
            self.assertEqual(uploads[1]["if"], f"steps.{prefix}-1.outcome == 'failure'")
            self.assertIs(uploads[1].get("continue-on-error"), True)
            self.assertIs(uploads[1]["with"].get("overwrite"), True)
            self.assertEqual(
                uploads[2]["if"],
                f"steps.{prefix}-1.outcome == 'failure' && steps.{prefix}-2.outcome != 'success'",
            )
            self.assertNotIn("continue-on-error", uploads[2])
            self.assertIs(uploads[2]["with"].get("overwrite"), True)
            positions = [index for index, step in enumerate(steps) if step.get("id", "").startswith(prefix)]
            for earlier, later, wait_for, pause in (
                (positions[0], positions[1], f"steps.{prefix}-1.outcome == 'failure'", "sleep 20"),
                (positions[1], positions[2], f"steps.{prefix}-2.outcome == 'failure'", "sleep 40"),
            ):
                waits = [step for step in steps[earlier + 1:later] if step.get("run") == pause]
                self.assertEqual([(step.get("if"), step.get("run")) for step in waits], [(wait_for, pause)])
            guard = steps[positions[2] + 1]
            upload_failed = (
                f"steps.{prefix}-1.outcome != 'success' && "
                f"steps.{prefix}-2.outcome != 'success' && "
                f"steps.{prefix}-3.outcome != 'success'"
            )
            if stage == "build":
                self.assertEqual(guard.get("if"), (
                    "steps.build.outcome == 'success' && steps.build.outputs.held != 'true' && "
                    + upload_failed
                ))
            else:
                self.assertEqual(guard.get("if"), upload_failed)
            self.assertEqual(guard.get("run"), "exit 1")
            self.assertNotIn("continue-on-error", guard)

        build_steps = document["jobs"]["build"]["steps"]
        compile_step = next(step for step in build_steps if step.get("id") == "build")
        self.assertIs(compile_step.get("continue-on-error"), True)
        self.assertIn("intelbrew.ci build", compile_step["run"])
        failure_upload = next(
            step for step in build_steps
            if step.get("with", {}).get("name") == "intelbrew-failure-${{ inputs.root }}"
        )
        self.assertEqual(failure_upload["if"], "steps.failure-record.outputs.present == 'true'")
        self.assertGreaterEqual(failure_upload["with"]["retention-days"], 35)
        fail_if_not_hold = next(
            step for step in build_steps
            if step.get("name") == "Fail the job when the build failed and was not a confirmed repeatable hold"
        )
        self.assertEqual(
            fail_if_not_hold["if"],
            "steps.build.outcome != 'success' && steps.build.outputs.held != 'true'",
        )
        self.assertEqual(fail_if_not_hold.get("run"), "exit 1")


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: BSD-2-Clause
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import G, archive, record
from intelbrew.core import Error
from intelbrew.recovery import discover_recovery_roots, validate_recovery


REPOSITORY = "adriank1410/homebrew-intel"
RUN_ID = "34689178258"
ROOT = "tool"


class RecoveryValidationTests(unittest.TestCase):
    def candidate(self, directory: Path, *, run_id=RUN_ID):
        bottle, package = archive(directory)
        source = directory / package["source"]["filename"]
        with tarfile.open(source, "w:gz") as bundle:
            data = b"{}\n"
            member = tarfile.TarInfo("sources.json")
            member.size = len(data)
            bundle.addfile(member, io.BytesIO(data))
        package["source"] = {
            "filename": source.name,
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "size": source.stat().st_size,
        }
        package["run_id"] = run_id
        manifest = {
            "schema": 1,
            "root": ROOT,
            "core_commit": G,
            "brew_commit": G,
            "workflow_commit": G,
            "plan": {"schema": 1, "roots": [ROOT], "order": [], "nodes": {}},
            "packages": [package],
            "verified": True,
        }
        (directory / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")
        return manifest

    @staticmethod
    def run_payload(**changes):
        result = {
            "id": int(RUN_ID),
            "run_attempt": 1,
            "path": ".github/workflows/bottles.yml",
            "head_branch": "main",
            "head_sha": G,
            "status": "completed",
            "conclusion": "success",
            "head_repository": {"full_name": REPOSITORY},
        }
        result.update(changes)
        return result

    @staticmethod
    def successful_job(root=ROOT):
        return {"name": f"verify ({root})", "status": "completed", "conclusion": "success"}

    @staticmethod
    def failed_publisher_job(root=ROOT, attempt=1, conclusion="failure"):
        return {"name": f"publish ({root})", "status": "completed",
                "conclusion": conclusion, "run_attempt": attempt}

    @staticmethod
    def reusable_job(stage, root=ROOT, *, conclusion="success", attempt=None):
        job = {"name": f"root-pipeline ({root}) / {stage} ({root})",
               "status": "completed", "conclusion": conclusion}
        if attempt is not None:
            job["run_attempt"] = attempt
        return job

    def gh_fixture(self, run, *, jobs=None, previous_jobs=None):
        jobs = [self.successful_job(), self.failed_publisher_job()] if jobs is None else jobs
        previous_jobs = [] if previous_jobs is None else previous_jobs

        def fake(arguments):
            if arguments == ["api", f"repos/{REPOSITORY}/actions/runs/{RUN_ID}"]:
                return run
            latest = [
                f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100",
            ]
            if arguments == ["api", "--paginate", "--slurp", latest[0]]:
                return [{"jobs": jobs}]
            prior = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/attempts/1/jobs?per_page=100"
            if arguments == ["api", "--paginate", "--slurp", prior]:
                return [{"jobs": previous_jobs}]
            raise AssertionError(f"unexpected GitHub API request: {arguments!r}")

        return fake

    def validate(self, *, source_run=RUN_ID, run=None, jobs=None, previous_jobs=None, env=None):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            manifest = self.candidate(directory)
            attestations = []
            with patch.dict(os.environ, {"INTELBREW_ATTESTATION_TOKEN": "read-token", **(env or {})}, clear=False), \
                 patch("intelbrew.recovery.gh_json", side_effect=self.gh_fixture(
                     run or self.run_payload(), jobs=jobs, previous_jobs=previous_jobs)), \
                 patch("intelbrew.recovery.attest", side_effect=lambda path, repository, commit, **kwargs: attestations.append((path.name, repository, commit, kwargs))):
                result = validate_recovery(directory, ROOT, source_run, manifest, REPOSITORY)
            return result, attestations

    def test_accepts_source_run_and_attests_every_candidate_file(self):
        result, attestations = self.validate()
        self.assertEqual(result, (G, G, RUN_ID, "1"))
        self.assertEqual({item[0] for item in attestations},
                         {"manifest.json", "tool--1.0.sequoia.bottle.tar.gz", "tool--1.0.sources.tar.gz"})
        self.assertEqual({item[1] for item in attestations}, {REPOSITORY})
        self.assertEqual({item[2] for item in attestations}, {G})
        self.assertEqual({item[3]["token"] for item in attestations}, {"read-token"})

    def test_accepts_completed_run_failed_only_by_publication_jobs(self):
        result, _ = self.validate(run=self.run_payload(conclusion="failure"))
        self.assertEqual(result, (G, G, RUN_ID, "1"))

    def test_accepts_timed_out_source_and_publication(self):
        result, _ = self.validate(
            run=self.run_payload(conclusion="timed_out"),
            jobs=[self.successful_job(), self.failed_publisher_job(conclusion="timed_out")],
        )
        self.assertEqual(result, (G, G, RUN_ID, "1"))

    def test_rejects_canceled_source(self):
        with self.assertRaisesRegex(Error, "unsupported conclusion"):
            self.validate(run=self.run_payload(conclusion="cancelled"))

    def test_rejects_canceled_publication(self):
        with self.assertRaisesRegex(Error, "publication job"):
            self.validate(jobs=[self.successful_job(),
                                self.failed_publisher_job(conclusion="cancelled")])

    def test_discovers_failed_published_roots_with_live_verified_artifacts(self):
        run = self.run_payload(conclusion="failure")
        jobs = [self.failed_publisher_job(),
                {"name": "publish (other)", "status": "completed", "conclusion": "failure",
                 "run_attempt": 1},
                self.successful_job(),
                {"name": "verify (other)", "status": "completed", "conclusion": "success"}]
        artifacts = [{"name": "verified-tool", "expired": False},
                     {"name": "verified-other", "expired": True},
                     {"name": "verified-unpublished", "expired": False}]

        def fake(arguments):
            if arguments == ["api", f"repos/{REPOSITORY}/actions/runs/{RUN_ID}"]:
                return run
            jobs_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"
            if arguments == ["api", "--paginate", "--slurp", jobs_endpoint]:
                return [{"jobs": jobs}]
            artifacts_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts?per_page=100"
            if arguments == ["api", "--paginate", "--slurp", artifacts_endpoint]:
                return [{"artifacts": artifacts}]
            raise AssertionError(arguments)

        with patch("intelbrew.recovery.gh_json", side_effect=fake):
            self.assertEqual(discover_recovery_roots(REPOSITORY, RUN_ID), [ROOT])

    def test_discovery_uses_prior_successful_verification_attempt(self):
        run = self.run_payload(run_attempt=2, conclusion="failure")
        latest = [self.failed_publisher_job(attempt=2)]
        prior = [self.successful_job()]
        artifacts = [{"name": "verified-tool", "expired": False}]

        def fake(arguments):
            if arguments == ["api", f"repos/{REPOSITORY}/actions/runs/{RUN_ID}"]:
                return run
            latest_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"
            if arguments == ["api", "--paginate", "--slurp", latest_endpoint]:
                return [{"jobs": latest}]
            prior_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/attempts/1/jobs?per_page=100"
            if arguments == ["api", "--paginate", "--slurp", prior_endpoint]:
                return [{"jobs": prior}]
            artifacts_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts?per_page=100"
            if arguments == ["api", "--paginate", "--slurp", artifacts_endpoint]:
                return [{"artifacts": artifacts}]
            raise AssertionError(arguments)

        with patch("intelbrew.recovery.gh_json", side_effect=fake):
            self.assertEqual(discover_recovery_roots(REPOSITORY, RUN_ID), [ROOT])

    def test_discovery_accepts_reusable_workflow_job_prefix(self):
        run = self.run_payload(conclusion="failure")
        jobs = [self.reusable_job("verify"),
                self.reusable_job("publish", conclusion="failure", attempt=1)]
        artifacts = [{"name": "verified-tool", "expired": False}]

        def fake(arguments):
            if arguments == ["api", f"repos/{REPOSITORY}/actions/runs/{RUN_ID}"]:
                return run
            jobs_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"
            if arguments == ["api", "--paginate", "--slurp", jobs_endpoint]:
                return [{"jobs": jobs}]
            artifacts_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts?per_page=100"
            if arguments == ["api", "--paginate", "--slurp", artifacts_endpoint]:
                return [{"artifacts": artifacts}]
            raise AssertionError(arguments)

        with patch("intelbrew.recovery.gh_json", side_effect=fake):
            self.assertEqual(discover_recovery_roots(REPOSITORY, RUN_ID), [ROOT])

    ATTEST = "Attest verified bottle and accompanying source bundle"

    def publisher_with_steps(self, root, attests, *, attempt=1, publish="skipped"):
        """A publish job shaped like GitHub's jobs API for bottle-root.yml.

        ``attests`` holds the API conclusions of attest-1, the retry and
        attest-3.  The API reports a failed continue-on-error step (attest-1
        and the retry) as "success"; only attest-3 can report "failure".
        """
        job = self.reusable_job("publish", root, conclusion="failure", attempt=attempt)
        first, retry, last = attests
        job["steps"] = [
            {"name": "Validate bounded data only; never source downloaded files", "conclusion": "success"},
            {"name": self.ATTEST, "conclusion": first},
            {"name": "Wait before retrying the attestation", "conclusion": "skipped" if retry == "skipped" else "success"},
            {"name": "Retry the attestation", "conclusion": retry},
            {"name": "Wait before the last attestation", "conclusion": "skipped" if last == "skipped" else "success"},
            {"name": self.ATTEST, "conclusion": last},
            {"name": "Fail the job when the attestation did not succeed", "conclusion": "skipped"},
            {"name": "Issue a short-lived token for this repository only",
             "conclusion": "skipped" if last == "failure" else "success"},
            {"name": "Publish immutable release and attested registry PR", "conclusion": publish},
        ]
        return job

    def discovery_fixture(self, run, jobs, artifacts, previous_jobs=None):
        def fake(arguments):
            if arguments == ["api", f"repos/{REPOSITORY}/actions/runs/{RUN_ID}"]:
                return run
            jobs_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"
            if arguments == ["api", "--paginate", "--slurp", jobs_endpoint]:
                return [{"jobs": jobs}]
            prior = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/attempts/1/jobs?per_page=100"
            if previous_jobs is not None and arguments == ["api", "--paginate", "--slurp", prior]:
                return [{"jobs": previous_jobs}]
            artifacts_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts?per_page=100"
            if arguments == ["api", "--paginate", "--slurp", artifacts_endpoint]:
                return [{"artifacts": artifacts}]
            raise AssertionError(arguments)
        return fake

    def test_discovery_skips_publications_whose_attestation_never_succeeded(self):
        run = self.run_payload(conclusion="failure")
        all_failed = self.publisher_with_steps("other", ("success", "success", "failure"))
        legacy = self.reusable_job("publish", "legacy", conclusion="failure", attempt=1)
        legacy["steps"] = [{"name": self.ATTEST, "conclusion": "failure"}]
        lost = self.reusable_job("publish", "lost", conclusion="failure", attempt=1)
        lost["steps"] = []
        retried = self.publisher_with_steps(ROOT, ("success", "success", "skipped"), publish="failure")
        first_try = self.publisher_with_steps("first", ("success", "skipped", "skipped"), publish="failure")
        roots = (ROOT, "other", "legacy", "lost", "first")
        jobs = [all_failed, legacy, lost, retried, first_try,
                *(self.reusable_job("verify", root) for root in roots)]
        artifacts = [{"name": f"verified-{root}", "expired": False} for root in roots]
        output = io.StringIO()
        with patch("intelbrew.recovery.gh_json",
                   side_effect=self.discovery_fixture(run, jobs, artifacts)), \
             patch("sys.stdout", output):
            self.assertEqual(discover_recovery_roots(REPOSITORY, RUN_ID), ["first", ROOT])
        self.assertEqual(output.getvalue().splitlines(), [
            f"::notice::Not recovering {root}: its publish job created no attestation; "
            "re-run that publish job or rebuild the root."
            for root in ("legacy", "lost", "other")])

    @staticmethod
    def timed(job, started, completed):
        job["started_at"] = started
        job["completed_at"] = completed
        return job

    def earlier_attempt_case(self, verify_started, verify_completed,
                             publish_started="2026-12-06T05:07:00Z"):
        """Attempt 1 attested and then failed to publish; a re-run of the failed
        jobs (attempt 2) failed every attestation.  GitHub lists the carried-over
        verify job with run_attempt 2 but keeps its original timestamps."""
        run = self.run_payload(conclusion="failure", run_attempt=2)
        latest = [self.timed(self.publisher_with_steps(ROOT, ("success", "success", "failure"), attempt=2),
                             "2026-12-06T06:02:04Z", "2026-12-06T06:03:30Z"),
                  self.timed(self.reusable_job("verify", attempt=2), verify_started, verify_completed)]
        prior = [self.timed(self.publisher_with_steps(ROOT, ("success", "skipped", "skipped"), publish="failure"),
                            publish_started, "2026-12-06T05:09:00Z")]
        artifacts = [{"name": "verified-tool", "expired": False}]
        output = io.StringIO()
        with patch("intelbrew.recovery.gh_json",
                   side_effect=self.discovery_fixture(run, latest, artifacts, prior)), \
             patch("sys.stdout", output):
            roots = discover_recovery_roots(REPOSITORY, RUN_ID)
        return roots, output.getvalue()

    def test_discovery_keeps_a_root_attested_by_an_earlier_attempt(self):
        roots, output = self.earlier_attempt_case("2026-12-06T04:50:02Z", "2026-12-06T05:06:28Z")
        self.assertEqual(roots, [ROOT])
        self.assertEqual(output, "")

    def test_discovery_ignores_an_earlier_attestation_after_verify_ran_again(self):
        # A full re-run re-executed verify after attempt 1 attested, replacing
        # the artifact that attestation covered.
        roots, output = self.earlier_attempt_case("2026-12-06T06:02:04Z", "2026-12-06T06:16:47Z")
        self.assertEqual(roots, [])
        self.assertIn(f"Not recovering {ROOT}:", output)

    def test_discovery_needs_timestamps_to_trust_an_earlier_attestation(self):
        for started, completed in ((None, None), ("2026-12-06T04:50:02Z", "05:06"),
                                   ("2026-12-06T04:50:02Z", 1765000000)):
            with self.subTest(completed=completed):
                roots, _ = self.earlier_attempt_case(started, completed)
                self.assertEqual(roots, [])
        for publish_started in (None, "", "2026-12-06 05:07:00", "2026-12-06T05:07:00+00:00"):
            with self.subTest(publish_started=publish_started):
                roots, _ = self.earlier_attempt_case("2026-12-06T04:50:02Z", "2026-12-06T05:06:28Z",
                                                     publish_started)
                self.assertEqual(roots, [])

    def test_discovery_skips_a_publication_stopped_during_attestation(self):
        run = self.run_payload(conclusion="failure")
        roots = (ROOT, "timedout", "pending")
        cancelled = self.publisher_with_steps(ROOT, ("success", "cancelled", "skipped"))
        cancelled["conclusion"] = "failure"
        timed_out = self.publisher_with_steps("timedout", ("success", "success", "skipped"))
        timed_out["conclusion"] = "timed_out"
        timed_out["steps"][5]["conclusion"] = "cancelled"
        never = self.publisher_with_steps("pending", ("success", None, "skipped"))
        jobs = [cancelled, timed_out, never, *(self.reusable_job("verify", root) for root in roots)]
        artifacts = [{"name": f"verified-{root}", "expired": False} for root in roots]
        with patch("intelbrew.recovery.gh_json",
                   side_effect=self.discovery_fixture(run, jobs, artifacts)), \
             patch("sys.stdout", io.StringIO()) as output:
            self.assertEqual(discover_recovery_roots(REPOSITORY, RUN_ID), [])
        self.assertEqual(len(output.getvalue().splitlines()), 3)

    def test_discovery_returns_nothing_when_every_attestation_failed(self):
        run = self.run_payload(conclusion="failure")
        jobs = [self.publisher_with_steps(ROOT, ("success", "success", "failure")),
                self.reusable_job("verify")]
        with patch("intelbrew.recovery.gh_json",
                   side_effect=self.discovery_fixture(run, jobs, [])), \
             patch("sys.stdout", io.StringIO()):
            self.assertEqual(discover_recovery_roots(REPOSITORY, RUN_ID), [])

    def test_reusable_workflow_job_prefix_must_match_stage_root(self):
        jobs = [self.reusable_job("verify"),
                {"name": "root-pipeline (other) / publish (tool)",
                 "status": "completed", "conclusion": "failure", "run_attempt": 1}]
        with self.assertRaisesRegex(Error, "publication job"):
            self.validate(jobs=jobs)

    def test_discovery_rejects_a_successful_source_run(self):
        with patch("intelbrew.recovery.gh_json", return_value=self.run_payload(conclusion="success")):
            with self.assertRaisesRegex(Error, "failed"):
                discover_recovery_roots(REPOSITORY, RUN_ID)

    def test_discovery_accepts_timed_out_source_and_publication(self):
        run = self.run_payload(conclusion="timed_out")
        jobs = [self.successful_job(), self.failed_publisher_job(conclusion="timed_out")]
        artifacts = [{"name": "verified-tool", "expired": False}]

        def fake(arguments):
            if arguments == ["api", f"repos/{REPOSITORY}/actions/runs/{RUN_ID}"]:
                return run
            jobs_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"
            if arguments == ["api", "--paginate", "--slurp", jobs_endpoint]:
                return [{"jobs": jobs}]
            artifacts_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts?per_page=100"
            if arguments == ["api", "--paginate", "--slurp", artifacts_endpoint]:
                return [{"artifacts": artifacts}]
            raise AssertionError(arguments)

        with patch("intelbrew.recovery.gh_json", side_effect=fake):
            self.assertEqual(discover_recovery_roots(REPOSITORY, RUN_ID), [ROOT])

    def test_discovery_excludes_canceled_source(self):
        with patch("intelbrew.recovery.gh_json", return_value=self.run_payload(conclusion="cancelled")):
            with self.assertRaisesRegex(Error, "failed publication"):
                discover_recovery_roots(REPOSITORY, RUN_ID)

    def test_discovery_rejects_more_than_the_matrix_bound(self):
        roots = [f"formula{i}" for i in range(257)]
        jobs = ([{"name": f"publish ({root})", "status": "completed",
                  "conclusion": "failure", "run_attempt": 1}
                 for root in roots] +
                [{"name": f"verify ({root})", "status": "completed",
                  "conclusion": "success"}
                 for root in roots])
        artifacts = [{"name": f"verified-{root}", "expired": False} for root in roots]

        def fake(arguments):
            if arguments == ["api", f"repos/{REPOSITORY}/actions/runs/{RUN_ID}"]:
                return self.run_payload(conclusion="failure")
            jobs_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"
            if arguments == ["api", "--paginate", "--slurp", jobs_endpoint]:
                return [{"jobs": jobs}]
            artifacts_endpoint = f"repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts?per_page=100"
            if arguments == ["api", "--paginate", "--slurp", artifacts_endpoint]:
                return [{"artifacts": artifacts}]
            raise AssertionError(arguments)

        with patch("intelbrew.recovery.gh_json", side_effect=fake):
            with self.assertRaisesRegex(Error, "bound"):
                discover_recovery_roots(REPOSITORY, RUN_ID)

    def test_rejects_foreign_workflow_path(self):
        with self.assertRaisesRegex(Error, "workflow path"):
            self.validate(run=self.run_payload(path=".github/workflows/other.yml"))

    def test_rejects_non_main_source_branch(self):
        with self.assertRaisesRegex(Error, "main branch"):
            self.validate(run=self.run_payload(head_branch="feature/recovery"))

    def test_rejects_workflow_sha_mismatch(self):
        with self.assertRaisesRegex(Error, "workflow commit"):
            self.validate(run=self.run_payload(head_sha="c" * 40))

    def test_rejects_source_run_id_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            manifest = self.candidate(directory)
            with patch.dict(os.environ, {"INTELBREW_ATTESTATION_TOKEN": "read-token"}), \
                 patch("intelbrew.recovery.gh_json") as gh_json:
                with self.assertRaisesRegex(Error, "run id"):
                    validate_recovery(directory, ROOT, "123", manifest, REPOSITORY)
            gh_json.assert_not_called()

    def test_rejects_non_ascii_source_run_id(self):
        with self.assertRaisesRegex(Error, "source run id"):
            self.validate(source_run="１２３")

    def test_rejects_package_run_id_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            manifest = self.candidate(directory, run_id="123")
            with patch.dict(os.environ, {"INTELBREW_ATTESTATION_TOKEN": "read-token"}), \
                 patch("intelbrew.recovery.gh_json") as gh_json:
                with self.assertRaisesRegex(Error, "Package run id"):
                    validate_recovery(directory, ROOT, RUN_ID, manifest, REPOSITORY)
            gh_json.assert_not_called()

    def test_rejects_failed_root_verification(self):
        failed = {"name": f"verify ({ROOT})", "status": "completed", "conclusion": "failure"}
        with self.assertRaisesRegex(Error, "verification job"):
            self.validate(run=self.run_payload(conclusion="failure"),
                          jobs=[failed, self.failed_publisher_job()])

    def test_reuses_prior_successful_root_when_latest_retry_omits_it(self):
        latest = [{"name": "verify (other)", "status": "completed", "conclusion": "success"},
                  self.failed_publisher_job(attempt=2)]
        result, _ = self.validate(run=self.run_payload(run_attempt=2), jobs=latest,
                                  previous_jobs=[self.successful_job()])
        self.assertEqual(result, (G, G, RUN_ID, "2"))

    def test_binds_release_attempt_to_failed_publisher_job(self):
        jobs = [self.successful_job(), self.failed_publisher_job(attempt=1)]
        result, _ = self.validate(run=self.run_payload(run_attempt=2), jobs=jobs)
        self.assertEqual(result, (G, G, RUN_ID, "1"))

    def test_rejects_missing_publisher_job(self):
        with self.assertRaisesRegex(Error, "publication job"):
            self.validate(jobs=[self.successful_job()])

    def test_rejects_successful_publisher_job(self):
        with self.assertRaisesRegex(Error, "publication job"):
            self.validate(jobs=[self.successful_job(), self.failed_publisher_job(conclusion="success")])

    def test_rejects_duplicate_publisher_jobs(self):
        with self.assertRaisesRegex(Error, "publication job"):
            self.validate(jobs=[self.successful_job(), self.failed_publisher_job(),
                                self.failed_publisher_job()])

    def test_rejects_publisher_attempt_after_source_run_attempt(self):
        with self.assertRaisesRegex(Error, "Publication job attempt"):
            self.validate(run=self.run_payload(run_attempt=1),
                          jobs=[self.successful_job(), self.failed_publisher_job(attempt=2)])

    def test_rejects_non_positive_publisher_attempt(self):
        publisher = self.failed_publisher_job(attempt=0)
        with self.assertRaisesRegex(Error, "publication job attempt"):
            self.validate(jobs=[self.successful_job(), publisher])

    def test_ignores_recovery_runner_identity(self):
        result, _ = self.validate(env={"GITHUB_SHA": "c" * 40,
                                       "GITHUB_RUN_ID": "99999999999",
                                       "GITHUB_RUN_ATTEMPT": "99"})
        self.assertEqual(result, (G, G, RUN_ID, "1"))

    def test_fails_closed_when_attestation_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            manifest = self.candidate(directory)
            with patch.dict(os.environ, {"INTELBREW_ATTESTATION_TOKEN": "read-token"}, clear=False), \
                 patch("intelbrew.recovery.gh_json", side_effect=self.gh_fixture(self.run_payload())), \
                 patch("intelbrew.recovery.attest", side_effect=Error("attestation failed")):
                with self.assertRaisesRegex(Error, "attestation failed"):
                    validate_recovery(directory, ROOT, RUN_ID, manifest, REPOSITORY)

    def test_requires_dedicated_attestation_token(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            manifest = self.candidate(directory)
            with patch.dict(os.environ, {"INTELBREW_ATTESTATION_TOKEN": ""}, clear=False), \
                 patch("intelbrew.recovery.gh_json", side_effect=self.gh_fixture(self.run_payload())), \
                 patch("intelbrew.recovery.attest") as attest_mock:
                with self.assertRaisesRegex(Error, "attestation token"):
                    validate_recovery(directory, ROOT, RUN_ID, manifest, REPOSITORY)
            attest_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()

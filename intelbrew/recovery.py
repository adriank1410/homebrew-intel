# SPDX-License-Identifier: BSD-2-Clause
"""Validate an already-verified candidate against its completed source run."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .ci import validate_candidate
from .cli import attest
from .core import Error, canonical_name, load_config, require_sha
from .registry_pr import gh_json


WORKFLOW_PATH = ".github/workflows/bottles.yml"
MAX_RECOVERY_ROOTS = 24
MAX_AUTOMATIC_RECOVERY_ROOTS = 256


def _number(value: Any, label: str) -> str:
    if isinstance(value, bool):
        raise Error(f"Invalid {label}")
    text = str(value) if isinstance(value, int) else value
    if (not isinstance(text, str) or not text.isascii() or not text.isdigit()
            or int(text) <= 0):
        raise Error(f"Invalid {label}")
    return text


def _jobs(payload: Any) -> list[dict[str, Any]]:
    pages = payload if isinstance(payload, list) else [payload]
    result: list[dict[str, Any]] = []
    for page in pages:
        if isinstance(page, list):
            result.extend(_jobs(page))
            continue
        if not isinstance(page, dict) or not isinstance(page.get("jobs"), list):
            raise Error("GitHub returned an invalid workflow job list")
        if any(not isinstance(item, dict) for item in page["jobs"]):
            raise Error("GitHub returned an invalid workflow job")
        result.extend(page["jobs"])
    return result


def _attempt_jobs(repository: str, run_id: str, attempt: int | None = None) -> list[dict[str, Any]]:
    if attempt is None:
        endpoint = f"repos/{repository}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
    else:
        endpoint = f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
    return _jobs(gh_json(["api", "--paginate", "--slurp", endpoint]))


def _has_successful_root(jobs: list[dict[str, Any]], root: str) -> bool:
    return any(_job_root(job.get("name"), "verify") == root and
               job.get("status") == "completed" and
               job.get("conclusion") == "success" for job in jobs)


def _job_root(name: Any, stage: str) -> str | None:
    """Return a root only for a known legacy or reusable-workflow job name."""
    if not isinstance(name, str):
        return None
    legacy_prefix = f"{stage} ("
    if name.startswith(legacy_prefix) and name.endswith(")"):
        try:
            return canonical_name(name[len(legacy_prefix):-1])
        except Error:
            return None
    prefix = "root-pipeline ("
    marker = f") / {stage} ("
    if not name.startswith(prefix) or marker not in name or not name.endswith(")"):
        return None
    pipeline_root, stage_root = name[len(prefix):].split(marker, 1)
    if not stage_root.endswith(")"):
        return None
    try:
        pipeline_root = canonical_name(pipeline_root)
        stage_root = canonical_name(stage_root[:-1])
    except Error:
        return None
    return stage_root if pipeline_root == stage_root else None


def _publication_attempt(jobs: list[dict[str, Any]], root: str,
                         source_attempt: int) -> str:
    matches = [job for job in jobs if _job_root(job.get("name"), "publish") == root]
    if (len(matches) != 1 or matches[0].get("status") != "completed"
            or matches[0].get("conclusion") not in {"failure", "timed_out"}):
        raise Error("Expected exactly one failed publication job for root")
    attempt = _number(matches[0].get("run_attempt"), "publication job attempt")
    if int(attempt) > source_attempt:
        raise Error("Publication job attempt exceeds source run attempt")
    return attempt


# Steps of the publish job in bottle-root.yml that create the attestation the
# recovery validator requires.  Only the last of them runs without
# continue-on-error; GitHub reports a failed continue-on-error step with the
# conclusion "success", so a "failure" can only come from that last attempt (or
# from the single attestation step of older workflow revisions) and means no
# attestation was created.
ATTESTATION_STEP_NAMES = frozenset({
    "Attest verified bottle and accompanying source bundle",
    "Retry the attestation",
})


def _attestation_missing(job: dict[str, Any]) -> bool:
    """Whether a publish job's steps show that it created no attestation.

    A job without a step list is left to the validator.  An empty step list
    (for example a lost runner) cannot have attested.  Any attestation step
    that neither succeeded nor was skipped (failed, cancelled, timed out or
    never concluded) means the job stopped before a successful attempt: a
    retry step only runs after a (masked) failure, and a successful attempt
    skips every later one.
    """
    steps = job.get("steps")
    if not isinstance(steps, list):
        return False
    conclusions = [step.get("conclusion") for step in steps
                   if isinstance(step, dict) and step.get("name") in ATTESTATION_STEP_NAMES]
    return ("success" not in conclusions
            or any(conclusion not in {"success", "skipped"} for conclusion in conclusions))


def _unattested_roots(jobs: list[dict[str, Any]], roots: set[str]) -> set[str]:
    return {root for job in jobs
            if (root := _job_root(job.get("name"), "publish")) in roots
            and _attestation_missing(job)}


_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _timestamp(value: Any) -> str | None:
    """A GitHub ISO-8601 UTC timestamp; these compare correctly as strings."""
    return value if isinstance(value, str) and _TIMESTAMP.fullmatch(value) else None


def _verify_completions(jobs: list[dict[str, Any]]) -> dict[str, str]:
    """When each root's verify job (and its artifact upload) last completed.

    GitHub stamps jobs carried over into a re-run attempt with the new attempt
    number but keeps their original start and completion times, so only the
    timestamps tell whether verify ran again.
    """
    completions: dict[str, str] = {}
    for job in jobs:
        root = _job_root(job.get("name"), "verify")
        completed = _timestamp(job.get("completed_at"))
        if root is not None and completed is not None:
            completions[root] = completed
    return completions


def _attested_roots(jobs: list[dict[str, Any]], roots: set[str],
                    verify_completions: dict[str, str]) -> set[str]:
    """Roots whose publish job attested the artifact that verify last uploaded."""
    attested: set[str] = set()
    for job in jobs:
        root = _job_root(job.get("name"), "publish")
        if root not in roots or not isinstance(job.get("steps"), list) or _attestation_missing(job):
            continue
        started = _timestamp(job.get("started_at"))
        verified = verify_completions.get(root)
        if started is not None and verified is not None and verified <= started:
            attested.add(root)
    return attested


def _job_roots(jobs: list[dict[str, Any]], stage: str,
               conclusion: str | set[str]) -> set[str]:
    conclusions = {conclusion} if isinstance(conclusion, str) else conclusion
    roots: set[str] = set()
    for job in jobs:
        if (job.get("status") != "completed"
                or job.get("conclusion") not in conclusions):
            continue
        root = _job_root(job.get("name"), stage)
        if root is not None:
            roots.add(root)
    return roots


def _artifact_roots(payload: Any) -> set[str]:
    pages = payload if isinstance(payload, list) else [payload]
    roots: set[str] = set()
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("artifacts"), list):
            raise Error("GitHub returned an invalid workflow artifact list")
        for artifact in page["artifacts"]:
            if (not isinstance(artifact, dict) or artifact.get("expired") is not False
                    or not isinstance(artifact.get("name"), str)
                    or not artifact["name"].startswith("verified-")):
                continue
            try:
                roots.add(canonical_name(artifact["name"].removeprefix("verified-")))
            except Error:
                continue
    return roots


def discover_recovery_roots(repository: str, source_run: str | int) -> list[str]:
    """Find failed publication roots with retained verified artifacts.

    This is a read-only discovery pass for the ``workflow_run`` trigger.  Roots
    whose publish job never created an attestation in any attempt are skipped
    with a notice, because the validator requires that attestation.  The
    per-root validator remains authoritative before any release is created.
    """
    run_id = _number(source_run, "source run id")
    if repository != load_config()["repository"]:
        raise Error("Recovery repository mismatch")
    run = gh_json(["api", f"repos/{repository}/actions/runs/{run_id}"])
    if not isinstance(run, dict) or _number(run.get("id"), "workflow run id") != run_id:
        raise Error("Workflow run id mismatch")
    if run.get("path") != WORKFLOW_PATH or run.get("head_branch") != "main":
        raise Error("Workflow run is outside the main bottles workflow")
    head_repository = run.get("head_repository")
    if not isinstance(head_repository, dict) or head_repository.get("full_name") != repository:
        raise Error("Workflow run is from another repository")
    if str(run.get("status", "")).lower() != "completed":
        raise Error("Workflow run is not completed")
    if str(run.get("conclusion", "")).lower() not in {"failure", "timed_out"}:
        raise Error("Workflow run has no failed publication to recover")
    source_attempt = int(_number(run.get("run_attempt"), "workflow run attempt"))
    jobs = _attempt_jobs(repository, run_id)
    failed = _job_roots(jobs, "publish", {"failure", "timed_out"})
    if len(failed) > MAX_AUTOMATIC_RECOVERY_ROOTS:
        raise Error("Recovery root count exceeds bound")
    for root in failed:
        _publication_attempt(jobs, root, source_attempt)
    # An earlier attempt's attestation still satisfies the validator, so a root
    # is skipped only when no attempt of its publish job attested.  That holds
    # only while the verified artifact is the one the earlier attempt signed:
    # if verify ran again after that publish job started, the artifact was
    # replaced and the old attestation covers other digests.
    unattested = _unattested_roots(jobs, failed)
    verify_completions = _verify_completions(jobs) if unattested else {}
    for previous in range(source_attempt - 1, 0, -1):
        if not unattested:
            break
        unattested -= _attested_roots(_attempt_jobs(repository, run_id, previous),
                                      unattested, verify_completions)
    for root in sorted(unattested):
        print(f"::notice::Not recovering {root}: its publish job created no attestation; "
              "re-run that publish job or rebuild the root.", flush=True)
    failed -= unattested
    if not failed:
        return []
    verified = _job_roots(jobs, "verify", "success")
    pending = failed - verified
    for previous in range(source_attempt - 1, 0, -1):
        if not pending:
            break
        verified.update(_job_roots(_attempt_jobs(repository, run_id, previous), "verify", "success"))
        pending = failed - verified
    if not verified.intersection(failed):
        return []
    artifacts = gh_json(["api", "--paginate", "--slurp",
                         f"repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100"])
    roots = sorted(failed & verified & _artifact_roots(artifacts))
    if len(roots) > MAX_AUTOMATIC_RECOVERY_ROOTS:
        raise Error("Recovery root count exceeds bound")
    return roots


def validate_recovery(candidate: Path, root: str, source_run: str | int,
                     manifest: dict[str, Any], repository: str) -> tuple[str, str, str, str]:
    """Bind a verified artifact to its completed source run and root verification.

    The source run and its attempt are read from GitHub's API.  The recovery
    runner's ``GITHUB_*`` environment is deliberately not consulted.
    """
    root = canonical_name(root)
    run_id = _number(source_run, "source run id")
    if repository != load_config()["repository"]:
        raise Error("Recovery repository mismatch")
    token = os.environ.get("INTELBREW_ATTESTATION_TOKEN")
    if not isinstance(token, str) or not token:
        raise Error("Recovery requires a dedicated attestation token")
    checked = validate_candidate(candidate, expected_root=root, verified=True)
    if checked != manifest:
        raise Error("Recovery manifest does not match candidate")
    workflow_commit = require_sha(checked["workflow_commit"], git=True)
    core_commit = require_sha(checked["core_commit"], git=True)
    packages = checked.get("packages")
    if not isinstance(packages, list):
        raise Error("Recovery manifest has no package list")
    for package in packages:
        if not isinstance(package, dict) or package.get("run_id") != run_id:
            raise Error("Package run id differs from source run")

    run = gh_json(["api", f"repos/{repository}/actions/runs/{run_id}"])
    if not isinstance(run, dict) or _number(run.get("id"), "workflow run id") != run_id:
        raise Error("Workflow run id mismatch")
    if run.get("path") != WORKFLOW_PATH:
        raise Error("Workflow run has an unexpected workflow path")
    if run.get("head_branch") != "main":
        raise Error("Workflow run is not from the main branch")
    head_repository = run.get("head_repository")
    if not isinstance(head_repository, dict) or head_repository.get("full_name") != repository:
        raise Error("Workflow run is from another repository")
    if run.get("head_sha") != workflow_commit:
        raise Error("Workflow run workflow commit differs from manifest")
    if str(run.get("status", "")).lower() != "completed":
        raise Error("Workflow run is not completed")
    if str(run.get("conclusion", "")).lower() not in {"success", "failure", "timed_out"}:
        raise Error("Workflow run has an unsupported conclusion")
    attempt_text = _number(run.get("run_attempt"), "workflow run attempt")
    attempt = int(attempt_text)

    jobs = _attempt_jobs(repository, run_id)
    publication_attempt = _publication_attempt(jobs, root, attempt)
    if not _has_successful_root(jobs, root):
        for previous in range(attempt - 1, 0, -1):
            if _has_successful_root(_attempt_jobs(repository, run_id, previous), root):
                break
        else:
            raise Error("No successful verification job for root")

    for path in sorted(candidate.iterdir(), key=lambda item: item.name):
        attest(path, repository, workflow_commit, token=token)
    return workflow_commit, core_commit, run_id, publication_attempt

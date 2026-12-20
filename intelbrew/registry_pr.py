# SPDX-License-Identifier: BSD-2-Clause
"""Create and reconcile the narrowly-scoped automated registry pull request."""
from __future__ import annotations

import argparse
import base64
import copy
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from .cli import attest
from .core import (MAX_JSON, ROOT, Error,
                   download, load_config, read_json, require_sha, retry_transient, run,
                   canonical_name, validate_record)

BOT_LOGIN_ENV = "INTELBREW_BOT_LOGIN"
APP_LOGIN_RE = re.compile(r"app/[a-z0-9][a-z0-9-]*\Z")
BRANCH_RE = re.compile(r"bottles/intel-[0-9]+-[0-9]+-[a-z0-9_.+@-]+\Z")
MAIN = "main"


def gh(arguments: list[str], *, capture: bool = True) -> str:
    """Run gh with no credential helper or shell interpolation.

    Output is always captured so a failure's stderr reaches retry_transient's
    classifier (an uncaptured failure only says "see output" and is never
    retried). With capture=False it is echoed to the log after the command
    ends and the caller gets an empty string.
    """
    out = retry_transient(lambda: run(["gh", *arguments], echo=not capture, cwd=ROOT))
    return out if capture else ""


def gh_json(arguments: list[str]) -> Any:
    try:
        return json.loads(gh(arguments))
    except (ValueError, TypeError) as exc:
        raise Error("GitHub CLI returned invalid JSON") from exc


def _configured_bot_login() -> str | None:
    """Return the exact configured GitHub App login, or None if unusable."""
    value = os.environ.get(BOT_LOGIN_ENV)
    if value is None or APP_LOGIN_RE.fullmatch(value) is None:
        return None
    return value


def allowed_pr(pr: dict[str, Any], *, repository: str) -> bool:
    """Return whether a PR is exactly the bot-owned registry surface."""
    head = pr.get("headRepository") or {}
    base = pr.get("baseRepository") or {}
    author = pr.get("author") or {}
    head_repo = head.get("nameWithOwner") or pr.get("headRepositoryNameWithOwner")
    base_repo = (base.get("nameWithOwner") or pr.get("baseRepositoryNameWithOwner") or
                 (repository if not pr.get("isCrossRepository", False) else None))
    bot_login = _configured_bot_login()
    return (bot_login is not None and
            pr.get("state", "OPEN") == "OPEN" and
            pr.get("baseRefName") == MAIN and
            pr.get("headRefName", "") and BRANCH_RE.fullmatch(pr["headRefName"]) and
            head_repo == repository and base_repo == repository and
            not pr.get("isCrossRepository", False) and
            author.get("login") == bot_login and
            (author.get("is_bot", True) is True))


def same_repository_prs(prs: list[Any]) -> list[dict[str, Any]]:
    """Drop pull requests whose head branch lives in a fork.

    ``gh pr list --head NAME`` matches the branch name in any repository, so
    anyone could open a fork pull request from a branch with an automation
    name and make the lookup see two. Automation never acts on a fork pull
    request, so such a pull request must not count. An entry that does not say
    it is same-repository is dropped; the ownership checks still apply to the
    one that remains.
    """
    return [pr for pr in prs if isinstance(pr, dict) and pr.get("isCrossRepository") is False]


def changed_registry_files(pr: dict[str, Any]) -> list[str]:
    """Validate the PR file list and return its canonical registry paths."""
    files = pr.get("files")
    if not isinstance(files, list) or not files:
        raise Error("Registry PR has no file list")
    paths: list[str] = []
    for item in files:
        if not isinstance(item, dict):
            raise Error("Registry PR contains an invalid file entry")
        change = item.get("status", item.get("changeType", "")).lower()
        if change not in {"added", "modified"}:
            raise Error("Registry PR contains a deletion or unsupported file change")
        path = item.get("filename", item.get("path"))
        if not isinstance(path, str) or not re.fullmatch(r"registry/[a-z0-9][a-z0-9+_.-]*(?:@[0-9][a-z0-9+_.-]*)?\.json", path):
            raise Error("Registry PR changes a file outside registry/*.json")
        paths.append(path)
    if len(paths) != len(set(paths)):
        raise Error("Registry PR file list contains duplicates")
    return paths


def _record_from_content(payload: dict[str, Any], path: str) -> dict[str, Any]:
    if payload.get("type") != "file" or not isinstance(payload.get("content"), str):
        raise Error(f"Registry path is not a regular file: {path}")
    try:
        encoded = b"".join(payload["content"].encode("ascii").split())
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_JSON:
            raise Error("Registry JSON exceeds size limit")
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise Error(f"Invalid registry JSON: {path}") from exc
    if not isinstance(value, dict):
        raise Error(f"Registry JSON is not an object: {path}")
    validate_record(value, published=True)
    if path != f"registry/{value['name']}.json":
        raise Error(f"Registry filename does not match record name: {path}")
    return value


def _manifest_asset(repository: str, release: str) -> tuple[str, int, str]:
    data = gh_json(["api", f"repos/{repository}/releases/tags/{release}"])
    assets = data.get("assets") if isinstance(data, dict) else None
    if not isinstance(assets, list):
        raise Error("Release has no bounded asset list")
    matches = [a for a in assets if isinstance(a, dict) and a.get("name") == "manifest.json"]
    if len(matches) != 1:
        raise Error("Release must contain exactly one manifest.json")
    asset = matches[0]
    # The API ``url`` returns asset metadata, whereas the browser URL is the
    # immutable release payload consumed by the bounded downloader.
    url = asset.get("browser_download_url")
    digest = asset.get("digest")
    size = asset.get("size")
    if not isinstance(url, str) or not isinstance(digest, str) or not digest.startswith("sha256:"):
        raise Error("Release manifest lacks an immutable SHA-256 asset digest")
    if not isinstance(size, int) or not 0 < size <= MAX_JSON:
        raise Error("Release manifest exceeds the bounded size limit")
    return url, size, require_sha(digest.removeprefix("sha256:"))


def _download_manifest(repository: str, release: str, directory: Path) -> dict[str, Any]:
    url, size, digest = _manifest_asset(repository, release)
    path = directory / "manifest.json"
    download(url, path, digest, size)
    manifest = read_json(path)
    if not isinstance(manifest, dict):
        raise Error("Release manifest is not an object")
    return manifest


def validate_manifest_records(manifest: dict[str, Any], records: list[dict[str, Any]], *,
                              release: str, existing: list[dict[str, Any]] | None = None) -> None:
    """Bind PR records, or compatible already-published dependencies, to a manifest."""
    if manifest.get("schema") != 1 or manifest.get("verified") is not True:
        raise Error("Release manifest is not a verified candidate manifest")
    canonical_name(manifest.get("root"))
    for field in ("core_commit", "brew_commit", "workflow_commit"):
        require_sha(manifest.get(field), git=True)
    if manifest.get("release") not in (None, release):
        raise Error("Manifest release identity mismatch")
    packages = manifest.get("packages")
    if not isinstance(packages, list) or not packages:
        raise Error("Manifest has no package records")
    normalized_manifest: dict[str, dict[str, Any]] = {}
    for package in packages:
        if not isinstance(package, dict):
            raise Error("Manifest contains an invalid package record")
        item = copy.deepcopy(package)
        item["release"] = None
        validate_record(item, published=False)
        if item["name"] in normalized_manifest:
            raise Error("Manifest contains duplicate package records")
        normalized_manifest[item["name"]] = item
    normalized_records: dict[str, dict[str, Any]] = {}
    for record in records:
        validate_record(record, published=True)
        item = copy.deepcopy(record)
        if item.get("release") != release:
            raise Error("Registry record release does not match branch release")
        item["release"] = None
        normalized_records[item["name"]] = item
    existing = existing or []
    for record in existing:
        validate_record(record, published=True)
        name = record["name"]
        if name == manifest["root"] or name in normalized_records or name not in normalized_manifest:
            continue
        if _compatible_dependency(record, normalized_manifest[name]):
            normalized_records[name] = normalized_manifest[name]
    if normalized_records != normalized_manifest:
        raise Error("Registry records do not match the immutable release manifest")


def _compatible_dependency(current: dict[str, Any], proposed: dict[str, Any]) -> bool:
    current = copy.deepcopy(current); proposed = copy.deepcopy(proposed)
    current["release"] = proposed["release"] = None
    for item in (current, proposed):
        item.pop("sha256", None); item.pop("size", None)
        source = item.get("source")
        if isinstance(source, dict):
            source.pop("sha256", None); source.pop("size", None)
    return current == proposed


TRANSIENT_CONCLUSIONS = {"cancelled", "timed_out", "action_required", "stale"}


def _workflow_state(repository: str, head_sha: str) -> str:
    """Return dispatch/rerun/wait/ready or raise for a terminal failure for this head."""
    return _checks_decision(repository, head_sha)[0]


def _checks_decision(repository: str, head_sha: str) -> tuple[str, int | None]:
    """Return the next Checks action for this head and the run it applies to."""
    data = gh_json(["api", f"repos/{repository}/actions/runs?head_sha={head_sha}&event=workflow_dispatch&per_page=100"])
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        raise Error("GitHub returned an invalid workflow run list")
    matching = []
    for item in runs:
        if not isinstance(item, dict) or item.get("head_sha") != head_sha:
            continue
        path = item.get("path", "")
        if str(path).endswith(".github/workflows/checks.yml"):
            matching.append(item)
    if not matching:
        return "dispatch", None
    matching.sort(key=lambda item: (item.get("run_number", 0), item.get("created_at", "")))
    latest = matching[-1]
    status = str(latest.get("status", "")).lower()
    conclusion = str(latest.get("conclusion", "")).lower()
    if status in {"queued", "in_progress", "waiting", "requested", "pending"}:
        return "wait", None
    if status != "completed":
        raise Error(f"Checks workflow has malformed status {status!r}")
    if conclusion in TRANSIENT_CONCLUSIONS:
        attempts = sum(1 for item in matching
                       if str(item.get("conclusion", "")).lower() in TRANSIENT_CONCLUSIONS)
        if attempts >= 3:
            raise Error("Checks workflow reached three transient cancellations for this head; manual review required")
        return "dispatch", None
    if conclusion == "success":
        return "ready", None
    if conclusion == "failure":
        # A runner that cannot reach github.com fails checkout with a plain
        # failure, indistinguishable here from a real test failure.  Re-run the
        # failed jobs once; a failure on the second attempt needs review.
        run_id = latest.get("id")
        attempt = latest.get("run_attempt", 1)
        if (not isinstance(run_id, int) or isinstance(run_id, bool) or
                not isinstance(attempt, int) or isinstance(attempt, bool)):
            raise Error("Checks workflow completed with failure and has no valid run identity; manual review required")
        if attempt < 2:
            return "rerun", run_id
        raise Error("Checks workflow completed with failure after an automatic re-run; manual review required")
    if conclusion in {"timed_out", "action_required"}:
        raise Error(f"Checks workflow completed with {conclusion}; manual review required")
    raise Error(f"Checks workflow completed with unsupported conclusion {conclusion!r}; manual review required")


def _dispatch_checks(repository: str, branch: str, pr: dict[str, Any]) -> str:
    head_sha = pr.get("headRefOid")
    if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise Error("PR has no valid head commit")
    state, run_id = _checks_decision(repository, head_sha)
    if state == "dispatch":
        gh(["workflow", "run", "checks.yml", "--repo", repository, "--ref", branch], capture=False)
    elif state == "rerun":
        gh(["api", "--method", "POST", f"repos/{repository}/actions/runs/{run_id}/rerun-failed-jobs"],
           capture=False)
        return "wait"
    return state


def _merge_if_ready(repository: str, pr: dict[str, Any], workflow_state: str) -> None:
    if pr.get("mergeStateStatus") != "CLEAN":
        return
    number = pr.get("number")
    if not isinstance(number, int):
        raise Error("PR has no number")
    head = pr.get("headRefOid")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise Error("PR has no valid head commit")
    if workflow_state != "ready":
        return
    rollup = pr.get("statusCheckRollup") or []
    tests_clean = any(isinstance(check, dict) and check.get("name") == "tests" and
                      str(check.get("status", "")).upper() == "COMPLETED" and
                      str(check.get("conclusion", "")).upper() == "SUCCESS"
                      for check in rollup)
    if not tests_clean:
        return
    gh(["pr", "merge", str(number), "--repo", repository, "--squash",
        "--match-head-commit", head, "--delete-branch"], capture=False)


def _release_order(pr: dict[str, Any]) -> tuple[int, int, str]:
    """Order duplicate formula releases newest-first, independent of API order."""
    branch = pr.get("headRefName", "")
    match = BRANCH_RE.fullmatch(branch) if isinstance(branch, str) else None
    if match is None:
        return (-1, -1, "")
    run_id, attempt, formula = re.match(
        r"bottles/intel-([0-9]+)-([0-9]+)-(.+)", branch
    ).groups()
    return (int(run_id), int(attempt), formula)


def _fetch_pr_files(repository: str, pr: dict[str, Any]) -> list[dict[str, Any]]:
    number = pr.get("number")
    if not isinstance(number, int):
        raise Error("PR has no number")
    payload = gh_json(["api", "--paginate", "--slurp", f"repos/{repository}/pulls/{number}/files"])
    if not isinstance(payload, list):
        raise Error("GitHub returned an invalid pull-file list")
    files: list[dict[str, Any]] = []
    for page in payload:
        if not isinstance(page, list):
            raise Error("GitHub returned an invalid pull-file page")
        files.extend(page)
    paths = changed_registry_files({"files": files})
    sha = pr.get("headRefOid")
    if not isinstance(sha, str):
        raise Error("PR has no head commit")
    records = []
    for path in paths:
        payload = gh_json(["api", "--method", "GET", f"repos/{repository}/contents/{path}",
                           "-f", f"ref={sha}"])
        records.append(_record_from_content(payload, path))
    return records


def _existing_manifest_records(repository: str, manifest: dict[str, Any], directory: Path,
                               changed: set[str], *, include_changed: bool) -> list[dict[str, Any]]:
    packages = manifest.get("packages")
    if not isinstance(packages, list):
        raise Error("Manifest has no package records")
    records = []
    for package in packages:
        if not isinstance(package, dict):
            raise Error("Manifest contains an invalid package record")
        name = canonical_name(package.get("name"))
        if name in changed and not include_changed:
            continue
        try:
            payload = gh_json(["api", "--method", "GET",
                               f"repos/{repository}/contents/registry/{name}.json", "-f", "ref=main"])
            record = _record_from_content(payload, f"registry/{name}.json")
        except Error as exc:
            if "HTTP 404" in str(exc):
                continue
            raise
        release = record["release"]
        existing_dir = directory / name
        existing_dir.mkdir()
        existing_manifest = _download_manifest(repository, release, existing_dir)
        workflow_commit = existing_manifest.get("workflow_commit")
        require_sha(workflow_commit, git=True)
        attest(existing_dir / "manifest.json", repository, workflow_commit,
               token=os.environ.get("INTELBREW_ATTESTATION_TOKEN"))
        packages = existing_manifest.get("packages")
        if not isinstance(packages, list):
            raise Error("Published dependency manifest has no package records")
        matching = [package for package in packages
                    if isinstance(package, dict) and package.get("name") == name]
        if len(matching) != 1:
            raise Error("Published dependency is absent from its attested manifest")
        validate_manifest_records({**existing_manifest, "root": name, "packages": matching},
                                  [record], release=release)
        records.append(record)
    return records


def validate_pr(repository: str, pr: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if not allowed_pr(pr, repository=repository):
        raise Error("Refusing a PR outside the bot-owned same-repository registry surface")
    release = pr["headRefName"].removeprefix("bottles/")
    records = _fetch_pr_files(repository, pr)
    with tempfile.TemporaryDirectory(prefix="intelbrew-manifest-") as temp:
        manifest = _download_manifest(repository, release, Path(temp))
        workflow_commit = manifest.get("workflow_commit")
        require_sha(workflow_commit, git=True)
        attest(Path(temp) / "manifest.json", repository, workflow_commit,
               token=os.environ.get("INTELBREW_ATTESTATION_TOKEN"))
        existing = _existing_manifest_records(repository, manifest, Path(temp),
                                              {record["name"] for record in records},
                                              include_changed=pr.get("mergeStateStatus") == "DIRTY")
        validate_manifest_records(manifest, records, release=release, existing=existing)
    return records, existing, manifest


def _git(arguments: list[str], directory: Path) -> str:
    return run(["git", "-c", "credential.helper=", "-c",
                "credential.https://github.com.helper=!gh auth git-credential",
                "-c", "commit.gpgsign=false", *arguments], cwd=directory)


def _unchanged_on_main(repository: str, pr: dict[str, Any],
                       existing: list[dict[str, Any]]) -> set[str]:
    """Return names whose record on main is the one this branch started from.

    A conflicted pull request is stale only for the records that main changed
    after the branch point. A record main still holds unchanged is simply the
    older version this pull request replaces, as a clean merge would. The
    branch point comes from the compare API, because ``baseRefOid`` moves with
    main. Any failed lookup raises, which leaves the pull request open.
    """
    head = pr.get("headRefOid")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise Error("PR has no valid head commit")
    comparison = gh_json(["api", f"repos/{repository}/compare/{MAIN}...{head}"])
    merge_base = comparison.get("merge_base_commit") if isinstance(comparison, dict) else None
    base = require_sha(merge_base.get("sha") if isinstance(merge_base, dict) else None, git=True)
    unchanged: set[str] = set()
    for record in existing:
        path = f"registry/{canonical_name(record['name'])}.json"
        try:
            payload = gh_json(["api", "--method", "GET", f"repos/{repository}/contents/{path}",
                               "-f", f"ref={base}"])
        except Error as exc:
            if "HTTP 404" in str(exc):
                continue  # added on main after the branch point
            raise
        if _record_from_content(payload, path) == record:
            unchanged.add(record["name"])
    return unchanged


def _rebuild_conflicted_pr(repository: str, pr: dict[str, Any], records: list[dict[str, Any]],
                           existing: list[dict[str, Any]], manifest: dict[str, Any],
                           unchanged: frozenset[str] | set[str] = frozenset()) -> None:
    root = manifest["root"]
    existing_by_name = {record["name"]: record for record in existing}
    manifest_by_name = {record["name"]: record for record in manifest["packages"]}
    compatible = set()
    for record in records:
        current = existing_by_name.get(record["name"])
        if current is None:
            continue
        if record["name"] in unchanged:
            # Main has not touched this record since the branch point, so the
            # conflict is elsewhere and this record is still main's successor.
            continue
        if record["name"] == root:
            raise Error("Refusing to replace a registry root already present on main")
        if not _compatible_dependency(current, manifest_by_name[record["name"]]):
            raise Error(f"Refusing to overwrite incompatible registry dependency: {record['name']}")
        compatible.add(record["name"])
    retained = [record for record in records if record["name"] not in compatible]
    if not any(record["name"] == root for record in retained):
        raise Error("Refusing to replace a registry root with an existing dependency record")
    branch, head = pr["headRefName"], pr["headRefOid"]
    with tempfile.TemporaryDirectory(prefix="intelbrew-registry-rebuild-") as raw:
        directory = Path(raw) / "repo"
        gh(["repo", "clone", repository, str(directory), "--", "--filter=blob:none"], capture=False)
        _git(["switch", "--create", branch, "origin/main"], directory)
        for name in manifest_by_name:
            path = directory / "registry" / f"{name}.json"
            snapshot = existing_by_name.get(name)
            if snapshot is None:
                if path.exists():
                    raise Error(f"Registry main changed during reconciliation: {name}")
            elif not path.is_file() or read_json(path) != snapshot:
                raise Error(f"Registry main changed during reconciliation: {name}")
        for record in retained:
            path = directory / "registry" / f"{record['name']}.json"
            path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        _git(["config", "user.name", "intelbrew registry controller"], directory)
        _git(["config", "user.email", "registry-controller@users.noreply.github.com"], directory)
        _git(["add", "--", *[f"registry/{record['name']}.json" for record in retained]], directory)
        _git(["commit", "-m", "registry: reconcile attested bottle records"], directory)
        _git(["push", f"--force-with-lease=refs/heads/{branch}:{head}", "origin",
              f"HEAD:refs/heads/{branch}"], directory)


def _close_stale_pr(repository: str, pr: dict[str, Any], error: Error) -> None:
    """Close an obsolete bot PR so one stale release cannot block the queue."""
    number = pr.get("number")
    if not isinstance(number, int):
        raise Error("Stale registry PR has no number") from error
    gh(["pr", "close", str(number), "--repo", repository, "--delete-branch"], capture=False)


def _disable_existing_auto_merge(repository: str, pr: dict[str, Any]) -> dict[str, Any]:
    if not pr.get("autoMergeRequest"):
        return pr
    number = pr.get("number")
    if not isinstance(number, int):
        raise Error("PR has no number")
    gh(["pr", "merge", str(number), "--repo", repository, "--disable-auto"], capture=False)
    refreshed = _find_pr(repository, pr.get("headRefName", ""))
    if refreshed is None:
        raise Error("PR disappeared after disabling auto-merge")
    return refreshed


def _find_pr(repository: str, branch: str) -> dict[str, Any] | None:
    prs = gh_json(["pr", "list", "--repo", repository, "--limit", "100", "--state", "open", "--head", branch,
                   "--base", MAIN, "--json",
                   "number,state,author,headRefName,headRefOid,baseRefName,headRepository,"
                   "isCrossRepository,files,statusCheckRollup,autoMergeRequest,mergeStateStatus"])
    if not isinstance(prs, list):
        raise Error("GitHub CLI returned an invalid PR list")
    prs = same_repository_prs(prs)
    if len(prs) > 1:
        raise Error("Multiple open registry PRs exist for one branch")
    return prs[0] if prs else None


def ensure_pr(repository: str, branch: str, release: str, *, title: str | None = None,
              body: str | None = None) -> dict[str, Any]:
    """Create/find a registry PR and merge its validated head only after checks."""
    if not BRANCH_RE.fullmatch(branch) or not re.fullmatch(r"intel-[0-9]+-[0-9]+-[a-z0-9_.+@-]+", release):
        raise Error("Invalid registry branch or release")
    pr = _find_pr(repository, branch)
    if pr is None:
        try:
            gh(["pr", "create", "--repo", repository, "--base", MAIN, "--head", branch,
                "--title", title or f"Publish Intel bottles: {release}",
                "--body", body or "Automated registry update; attested manifest and protected-branch checks required."])
        except Error as exc:
            # GitHub can report a failure after it has created the PR (and a
            # retry then fails because the PR exists); continue with that PR.
            pr = _find_pr(repository, branch)
            if pr is None:
                raise
            print(f"::warning::Adopting PR #{pr.get('number')} for {branch} after a reported create failure: {exc}",
                  file=sys.stderr)
        else:
            pr = _find_pr(repository, branch)
            if pr is None:
                raise Error("PR creation succeeded but the open PR was not found")
    pr = _disable_existing_auto_merge(repository, pr)
    validate_pr(repository, pr)
    state = _dispatch_checks(repository, branch, pr)
    _merge_if_ready(repository, pr, state)
    return pr


def reconcile(repository: str) -> None:
    """Revalidate and advance every eligible open bot registry PR."""
    prs = gh_json(["pr", "list", "--repo", repository, "--limit", "100", "--state", "open", "--base", MAIN,
                   "--json", "number,state,author,headRefName,headRefOid,baseRefName,headRepository,"
                   "isCrossRepository,files,statusCheckRollup,"
                   "autoMergeRequest,mergeStateStatus"])
    if not isinstance(prs, list):
        raise Error("GitHub CLI returned an invalid PR list")
    errors: list[str] = []
    # GitHub normally returns newest PRs first, but that is not an API
    # contract.  Sort only within each formula group so an older duplicate
    # release cannot win when two updates for that formula are queued together,
    # while preserving the API order between unrelated formulas.
    grouped: dict[str, list[dict[str, Any]]] = {}
    for candidate in prs:
        grouped.setdefault(_release_order(candidate)[2], []).append(candidate)
    prs = [candidate for group in grouped.values()
           for candidate in sorted(group, key=_release_order, reverse=True)]
    for candidate in prs:
        if not isinstance(candidate, dict):
            continue
        branch = candidate.get("headRefName", "")
        if not BRANCH_RE.fullmatch(branch):
            continue
        if not allowed_pr(candidate, repository=repository):
            errors.append(f"PR {candidate.get('number', '?')}: outside the allowed bot surface")
            continue
        try:
            # The initial list is only a snapshot.  Earlier candidates may
            # merge and change the base branch before this candidate is
            # processed, so make every decision from a fresh exact-head
            # lookup and re-apply the ownership boundary to that object.
            pr = _find_pr(repository, branch)
            if pr is None:
                raise Error("Registry PR disappeared before reconciliation")
            if not allowed_pr(pr, repository=repository):
                raise Error("Refusing a refreshed PR outside the bot-owned same-repository registry surface")
            pr = _disable_existing_auto_merge(repository, pr)
            if pr.get("mergeStateStatus") == "BEHIND":
                number = pr.get("number")
                head = pr.get("headRefOid")
                if not isinstance(number, int) or not isinstance(head, str):
                    raise Error("Behind registry PR lacks update identity")
                gh(["api", "--method", "PUT", f"repos/{repository}/pulls/{number}/update-branch",
                    "-f", f"expected_head_sha={head}"], capture=False)
                refreshed = _find_pr(repository, branch)
                if refreshed is None:
                    raise Error("Registry PR disappeared during branch update")
                pr = refreshed
                if pr.get("headRefOid") == head:
                    # GitHub may acknowledge update-branch before the PR object
                    # exposes its new head.  The next maintenance run will continue.
                    continue
            elif pr.get("mergeStateStatus") == "DIRTY":
                records, existing, manifest = validate_pr(repository, pr)
                changed = {record["name"] for record in records}
                unchanged = _unchanged_on_main(
                    repository, pr, [record for record in existing if record["name"] in changed])
                _rebuild_conflicted_pr(repository, pr, records, existing, manifest, unchanged)
                continue
            pr = _disable_existing_auto_merge(repository, pr)
            validate_pr(repository, pr)
            state = _dispatch_checks(repository, branch, pr)
            _merge_if_ready(repository, pr, state)
        except Error as exc:
            message = str(exc)
            if ("Refusing to replace a registry root already present on main" in message or
                    "Refusing to replace a registry root with an existing dependency record" in message or
                    "Refusing to overwrite incompatible registry dependency:" in message or
                    "Registry records do not match the immutable release manifest" in message):
                _close_stale_pr(repository, candidate, exc)
                continue
            errors.append(f"PR {candidate.get('number', '?')}: {exc}")
    if errors:
        raise Error("; ".join(errors))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=load_config()["repository"])
    parser.add_argument("--reconcile", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not args.reconcile:
            raise Error("Use --reconcile from the trusted main workflow")
        if (os.environ.get("GITHUB_ACTIONS") != "true" or
                os.environ.get("GITHUB_REPOSITORY") != args.repository or
                os.environ.get("GITHUB_REF") != "refs/heads/main" or
                os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or
                os.environ.get("RUNNER_OS") != "Linux"):
            raise Error("Reconciliation is restricted to the main-branch GitHub-hosted Linux job")
        reconcile(args.repository)
        return 0
    except (Error, KeyError, OSError, TypeError, ValueError) as exc:
        print(f"intelbrew registry-pr: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

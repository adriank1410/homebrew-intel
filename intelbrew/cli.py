# SPDX-License-Identifier: BSD-2-Clause
"""User entry point. Mutations require --apply, and never include source builds."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import shutil
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from typing import Any

from . import __version__
from .core import (LOCAL_BLOCKS, Error, Planner, artifact_url, brew_env, check_bottle,
                   download, ensure_complete, load_config, matching_record,
                   native, read_json, registry, require_sha, retry_settings, retry_transient, run,
                   write_json_new)
from .formatting import (BOLD, BOLD_BLUE, BOLD_CYAN, BOLD_GREEN, BOLD_RED,
                         BOLD_YELLOW, DIM, is_color_enabled, ohai, onoe, opoo, style)

HOMEBREW_PREFIX = Path("/usr/local")
# gh exits with status 4 when a command needs authentication.
_GH_AUTH_REQUIRED = "gh failed (4):"
_AMBIGUOUS_SIGSTORE_FAILURE = 'verifying with issuer "sigstore.dev"'


def _gh_env(token: str | None) -> dict[str, str] | None:
    """Return the environment for gh, or None to inherit the current one.

    brew starts external commands with a filtered environment that drops
    GH_TOKEN and GITHUB_TOKEN but keeps HOMEBREW_* variables, so a caller
    without a stored gh login (a CI job, for example) can only pass a token as
    HOMEBREW_GITHUB_API_TOKEN. A stored login keeps precedence: that variable
    may hold an old token which only brew uses.
    """
    if token is None:
        if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
            return None
        token = os.environ.get("HOMEBREW_GITHUB_API_TOKEN")
        if not token:
            return None
        try:
            run(["gh", "auth", "token", "--hostname", "github.com"])
            return None
        except Error:
            pass
    env = os.environ.copy()
    env["GH_TOKEN"] = token
    return env


def attest(path: Path, repository: str, workflow_commit: str, *, token: str | None = None,
           verbose: bool = False) -> None:
    require_sha(workflow_commit, git=True)
    if not shutil.which("gh"):
        raise Error("GitHub CLI (gh) is required to verify personal bottles; no verification bypass exists")
    env = _gh_env(token)
    # Reusable workflows are the signer, while old releases retain the
    # original top-level signer. Both must match the exact source commit.
    attempts, delay = retry_settings()
    for round_number in range(attempts):
        if round_number > 0 and delay > 0:
            time.sleep(delay * (2 ** (round_number - 1)))
        failures: list[tuple[str, Error]] = []
        for workflow in ("bottle-root.yml", "bottles.yml"):
            args = ["gh", "attestation", "verify", str(path), "--repo", repository,
                    "--signer-workflow", f"{repository}/.github/workflows/{workflow}",
                    "--source-ref", "refs/heads/main", "--source-digest", workflow_commit,
                    "--signer-digest", workflow_commit, "--deny-self-hosted-runners"]
            try:
                # gh initializes Sigstore's public-good verifier in each
                # process. A transient trust-root/network initialization
                # failure is safe to retry here.
                retry_transient(lambda: run(args, env=env, echo=verbose))
                return
            except Error as exc:
                if str(exc).startswith(_GH_AUTH_REQUIRED):
                    raise Error("GitHub CLI (gh) is not logged in, so the bottle attestation cannot be verified. "
                                "Run `gh auth login`, or set HOMEBREW_GITHUB_API_TOKEN (for example in CI); "
                                "brew does not pass GH_TOKEN or GITHUB_TOKEN on to its commands.") from exc
                failures.append((workflow, exc))
        # gh reports every bundle that did not verify as the bare
        # 'verifying with issuer "sigstore.dev"' and drops the cause, so a
        # transient verifier fault looks like an identity mismatch. The first
        # workflow always fails that way for an old release, so the message is
        # not transient on its own; only when both signers fail with it is the
        # pair verified again. A retry is fail-closed: the bottle is accepted
        # only if a later verification genuinely succeeds.
        if not all(_AMBIGUOUS_SIGSTORE_FAILURE in str(exc) for _, exc in failures):
            break
    raise Error("; ".join(f"{workflow}: {exc}" for workflow, exc in failures)) from failures[-1][1]



def render(plan: dict, stream: Any = None) -> None:
    if stream is None:
        stream = sys.stdout
    if is_color_enabled(stream):
        header = (style("Formula".ljust(27), BOLD, stream) + " " +
                  style("Version".ljust(19), BOLD, stream) + " " + style("Source", BOLD, stream))
        sep = style("─" * 70, DIM, stream)
        print(header, file=stream)
        print(sep, file=stream)
        for name in plan["order"]:
            item = plan["nodes"][name]
            provider = item["provider"]
            if provider == "personal":
                prov_styled = style(f"{provider:10}", BOLD_CYAN, stream)
                name_styled = style(f"{name:27}", BOLD, stream)
            elif provider == "official":
                prov_styled = style(f"{provider:10}", BOLD_GREEN, stream)
                name_styled = f"{name:27}"
            elif provider == "installed":
                prov_styled = style(f"{provider:10}", DIM, stream)
                name_styled = style(f"{name:27}", DIM, stream)
            elif provider == "missing":
                prov_styled = style(f"{provider:10}", BOLD_RED, stream)
                name_styled = style(f"{name:27}", BOLD_RED, stream)
            elif provider == "build":
                prov_styled = style(f"{provider:10}", BOLD_YELLOW, stream)
                name_styled = style(f"{name:27}", BOLD_YELLOW, stream)
            else:
                prov_styled = f"{provider:10}"
                name_styled = f"{name:27}"
            ver_styled = f"{item['pkg_version']:19}"
            print(f"{name_styled} {ver_styled} {prov_styled}", file=stream)
        print(f"\n{style('No core remote, formula definitions or dependency names are changed.', DIM, stream)}", file=stream)
    else:
        print("Formula                     Version             Source", file=stream)
        print("-" * 70, file=stream)
        for name in plan["order"]:
            item = plan["nodes"][name]
            print(f'{name:27} {item["pkg_version"]:19} {item["provider"]}', file=stream)
        print("\nNo core remote, formula definitions or dependency names are changed.", file=stream)


def render_inactive_plan(plan: dict, stream: Any) -> bool:
    """Explain blocked or already-current plans before printing operation headings."""
    missing = [name for name in plan["order"] if plan["nodes"][name]["provider"] == "missing"]
    if missing:
        onoe("Missing bottles: " + ", ".join(missing), stream=stream)
        return True
    if all(plan["nodes"][name]["provider"] == "installed" for name in plan["order"]):
        ohai("All requested packages are already up-to-date.", stream=stream)
        return True
    return False


def render_upgrade(plan: dict, stream: Any = None) -> None:
    if stream is None:
        stream = sys.stdout
    if render_inactive_plan(plan, stream):
        return
    roots = [r for r in plan["roots"] if plan["nodes"][r].get("provider") != "installed"]
    count = len(roots)
    if count > 0:
        plural = "s" if count != 1 else ""
        ohai(f"Upgrading {count} outdated package{plural}:", stream=stream)
        for name in roots:
            item = plan["nodes"][name]
            installed = item.get("installed_versions") or []
            old_ver = installed[-1] if installed else None
            new_ver = item["pkg_version"]
            name_disp = style(name, BOLD, stream)
            if old_ver:
                print(f"{name_disp} {old_ver} -> {new_ver}", file=stream)
            else:
                print(f"{name_disp} {new_ver}", file=stream)
    deps = [n for n in plan["order"] if n not in plan["roots"] and plan["nodes"][n].get("provider") != "installed"]
    if deps:
        plural = "ies" if len(deps) != 1 else "y"
        ohai(f"Installing {len(deps)} dependenc{plural}:", stream=stream)
        for name in deps:
            name_disp = style(name, BOLD, stream)
            print(f"{name_disp} {plan['nodes'][name]['pkg_version']}", file=stream)


def render_install(plan: dict, stream: Any = None) -> None:
    if stream is None:
        stream = sys.stdout
    if render_inactive_plan(plan, stream):
        return
    deps = [n for n in plan["order"] if n not in plan["roots"] and plan["nodes"][n].get("provider") != "installed"]
    if deps:
        roots_str = ", ".join(plan["roots"])
        dep_str = ", ".join(deps)
        ohai(f"Installing dependencies for {roots_str}: {dep_str}", stream=stream)
    roots = [r for r in plan["roots"] if plan["nodes"][r].get("provider") != "installed"]
    if roots:
        plural = "s" if len(roots) != 1 else ""
        ohai(f"Installing {len(roots)} package{plural}:", stream=stream)
        for name in roots:
            name_disp = style(name, BOLD, stream)
            print(f"{name_disp} {plan['nodes'][name]['pkg_version']}", file=stream)


def filter_available_plan(plan: dict) -> tuple[dict, list[dict]]:
    """Keep only roots whose complete runtime plan has no missing provider."""
    nodes = plan["nodes"]
    order = plan["order"]
    skipped: list[dict] = []
    retained_roots: list[str] = []
    retained_nodes: set[str] = set()

    def closure(root: str) -> set[str]:
        reachable: set[str] = set()
        pending = [root]
        while pending:
            name = pending.pop()
            if name in reachable:
                continue
            if name not in nodes:
                raise Error(f"Incomplete plan: missing node {name}")
            reachable.add(name)
            pending.extend(nodes[name].get("dependencies", ()))
        return reachable

    for root in plan["roots"]:
        reachable = closure(root)
        missing = [
            name for name in order
            if name in reachable and nodes[name]["provider"] == "missing"
        ]
        if missing:
            skipped.append({"root": root, "missing_dependencies": missing})
            continue
        retained_roots.append(root)
        retained_nodes.update(reachable)

    filtered = {
        "schema": plan["schema"],
        "roots": retained_roots,
        "order": [name for name in order if name in retained_nodes],
        "nodes": {name: nodes[name] for name in order if name in retained_nodes},
    }
    return filtered, skipped


def missing_provider_details(plan: dict, records: dict) -> list[dict]:
    """Explain unique missing nodes using the original plan and published registry."""
    details: list[dict] = []
    seen: set[str] = set()
    for name in plan["order"]:
        if name in seen or plan["nodes"][name]["provider"] != "missing":
            continue
        seen.add(name)
        item = plan["nodes"][name]
        published = records.get(name)
        if item.get("blocked") in LOCAL_BLOCKS:
            # The planner stopped at this Mac's own state, not at bottle coverage.
            reason = item["blocked"]
        elif published is None:
            reason = "no_published_record"
        elif (item["pkg_version"] != published["pkg_version"]
              or item["version_scheme"] != published["version_scheme"]):
            reason = "version_or_scheme_differs"
        elif matching_record(item, records) is not None:
            # Planner removed this match while replanning a stale runtime closure.
            reason = "runtime_dependency_drift"
        else:
            # The recipe differs in more than its bottle block, or that could not be shown.
            reason = "recipe_differs"
        details.append({
            "name": name,
            "target_pkg_version": item["pkg_version"],
            "published_pkg_version": published["pkg_version"] if published is not None else None,
            "reason": reason,
        })
    return details


def coverage_report(installed: dict, targets: list[str]) -> dict:
    core = set(installed.get("core", ()))
    target_set = set(targets)
    monitored = core & target_set
    unmonitored = core - target_set
    return {
        "schema": 1,
        "monitored_core": sorted(monitored),
        "unmonitored_core": sorted(unmonitored),
        "policy_exclusions": [],
        "proposed_candidates": sorted(unmonitored),
        "external_tap_formulae": sorted(set(installed.get("external_taps", ()))),
    }


def render_coverage(report: dict, stream: Any = None) -> None:
    if stream is None:
        stream = sys.stdout
    monitored = report["monitored_core"]
    unmonitored = report["unmonitored_core"]
    exclusions = report["policy_exclusions"]
    proposed = report["proposed_candidates"]
    external = report["external_tap_formulae"]
    if is_color_enabled(stream):
        ohai(f"Monitored core formulae ({len(monitored)})", stream=stream)
        if monitored:
            print(f"    {', '.join(monitored)}", file=stream)
        if unmonitored:
            opoo(f"Core formulae not explicitly on target list ({len(unmonitored)})", stream=stream)
            print(f"    {', '.join(unmonitored)}", file=stream)
        if exclusions:
            ohai(f"Monitoring exclusions ({len(exclusions)})", stream=stream)
            print(f"    {', '.join(exclusions)}", file=stream)
        if proposed:
            ohai(f"Proposed candidates ({len(proposed)})", stream=stream)
            print(f"    {', '.join(proposed)}", file=stream)
        if external:
            ohai(f"External tap formulae ({len(external)})", stream=stream)
            print(f"    {', '.join(external)}", file=stream)
    else:
        print(f"Monitored core formulae ({len(monitored)}): "
              f'{", ".join(monitored) if monitored else "none"}', file=stream)
        print(f"Core formulae not explicitly on target list ({len(unmonitored)})", file=stream)
        print(f"Monitoring exclusions ({len(exclusions)}): "
              f'{", ".join(exclusions) if exclusions else "none"}', file=stream)
        print(f"Proposed candidates ({len(proposed)}): "
              f'{", ".join(proposed) if proposed else "none"}', file=stream)
        print(f"External tap formulae ({len(external)}): "
              f'{", ".join(external) if external else "none"}', file=stream)


def render_skipped(skipped: list[dict], stream: Any = None,
                   missing_providers: list[dict] | None = None) -> None:
    if stream is None:
        stream = sys.stdout
    roots = [item["root"] for item in skipped]
    missing = sorted({name for item in skipped for name in item["missing_dependencies"]})
    if is_color_enabled(stream):
        opoo(f"Skipped unavailable upgrade roots ({style(str(len(roots)), BOLD, stream)}): {style(', '.join(roots), BOLD, stream)}", stream=stream)
        if set(roots) != set(missing):
            opoo(f"Missing providers ({style(str(len(missing)), BOLD, stream)}): {', '.join(missing) if missing else 'none'}", stream=stream)
    else:
        print(f"Skipped unavailable upgrade roots ({len(roots)}): {', '.join(roots)}", file=stream)
        if set(roots) != set(missing):
            print(f"Missing providers ({len(missing)}): {', '.join(missing) if missing else 'none'}", file=stream)
    if missing_providers:
        labels = {
            "no_published_record": "no published record",
            "version_or_scheme_differs": "version or scheme differs",
            "recipe_differs": "recipe differs",
            "runtime_dependency_drift": "runtime dependency drift",
            "installed_options_or_head": "installed with options or HEAD",
            "foreign_install": "foreign install",
            "installed_newer": "installed version is newer",
            "pinned": "pinned",
        }
        reasons = Counter(item["reason"] for item in missing_providers)
        summary = ", ".join(
            f"{labels[reason]}: {count}"
            for reason, count in sorted(reasons.items(), key=lambda pair: labels[pair[0]])
        )
        print(f"Missing provider reasons ({len(missing_providers)}): {summary}", file=stream)
        print("Run `brew intel upgrade --available --json` for individual details.", file=stream)


def render_sync(report: dict, *, apply: bool, stream: Any = None) -> None:
    if stream is None:
        stream = sys.stdout
    if is_color_enabled(stream):
        ohai(f"Coverage: {len(report['monitored_core'])} monitored, "
             f"{len(report['eligible'])} eligible additions, {len(report['excluded'])} excluded.", stream=stream)
        if report["eligible"]:
            print(f"    Eligible additions: {style(', '.join(report['eligible']), BOLD_GREEN, stream)}", file=stream)
        reasons = Counter(item["reason"] for item in report["excluded"])
        if reasons:
            print("    Excluded: " + "; ".join(f"{reason}: {count}" for reason, count in sorted(reasons.items())), file=stream)
            print(f"    Use {style('`brew intel sync --json`', BOLD, stream)} for individual exclusion reasons.", file=stream)
        if report.get("pr_url"):
            print(f"    Coverage PR: {style(report['pr_url'], BOLD_CYAN, stream)} (eligible additions await protected checks and maintenance).", file=stream)
        elif not apply:
            print(f"    {style('Dry run.', BOLD_YELLOW, stream)} Add {style('--apply', BOLD, stream)} to propose eligible names to GitHub; no packages are installed.", file=stream)
        else:
            print("    No new coverage PR needed.", file=stream)
    else:
        print(f"Coverage: {len(report['monitored_core'])} monitored, "
              f"{len(report['eligible'])} eligible additions, {len(report['excluded'])} excluded.", file=stream)
        if report["eligible"]:
            print("Eligible additions: " + ", ".join(report["eligible"]), file=stream)
        reasons = Counter(item["reason"] for item in report["excluded"])
        if reasons:
            print("Excluded: " + "; ".join(f"{reason}: {count}" for reason, count in sorted(reasons.items())), file=stream)
            print("Use `brew intel sync --json` for individual exclusion reasons.", file=stream)
        if report.get("pr_url"):
            print(f"Coverage PR: {report['pr_url']} (eligible additions await protected checks and maintenance).", file=stream)
        elif not apply:
            print("Dry run. Add --apply to propose eligible names to GitHub; no packages are installed.", file=stream)
        else:
            print("No new coverage PR needed.", file=stream)


def missing_libexec_hint(prefix: Path | None = None) -> str | None:
    """Explain Homebrew >= 7.0.14 post-install failure when /usr/local/libexec cannot be created."""
    root = HOMEBREW_PREFIX if prefix is None else prefix
    libexec = root / "libexec"
    if libexec.exists() or libexec.is_symlink() or not root.is_dir() or os.access(root, os.W_OK):
        return None
    return (f"{libexec} is missing and {root} is not writable "
            f"(required by Homebrew >= 7.0.14 post-install). "
            f"Run once: sudo mkdir -p {libexec} && sudo chown \"$(id -un):$(id -gn)\" {libexec}")


def apply_plan(plan: dict, records: dict, config: dict, *, cache: Path, verbose: bool = False,
               keep_request_flags: bool = False) -> None:
    ensure_complete(plan)
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    if cache.is_symlink():
        raise Error("Cache directory may not be a symlink")
    lock = cache / "operation.lock"
    if lock.is_symlink():
        raise Error("Refusing a symlink lock file")
    with lock.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Error("Another intelbrew operation is running") from exc
        downloaded: dict[str, Path] = {}
        for name in plan["order"]:
            item = plan["nodes"][name]
            if item["provider"] != "personal":
                continue
            record = matching_record(item, records)
            if record is None:
                raise Error("Registry changed after planning")
            path = cache / record["sha256"] / record["filename"]
            ohai(f"Downloading bottle: {name}")
            download(artifact_url(config["repository"], record), path,
                     record["sha256"], record["size"])
            ohai(f"Verifying bottle attestation for {name}")
            attest(path, config["repository"], record["workflow_commit"], verbose=verbose)
            if not verbose:
                checkmark = style("✔", BOLD_GREEN) if is_color_enabled() else "✔"
                print(f"{checkmark} Attestation verified (SLSA Provenance v1)")
            check_bottle(path, record)
            if verbose:
                source_url = artifact_url(config["repository"], record, record["source"]["filename"])
                print(f"Source and license notices for {name}: {source_url}")
            downloaded[name] = path
        for name in plan["order"]:
            if plan["nodes"][name]["provider"] == "official":
                run(["brew", "fetch", "--force-bottle", f"homebrew/core/{name}"],
                    capture=False, env=brew_env())
        fresh = native({"mode": "inspect", "names": plan["order"]})
        for name in plan["order"]:
            old, now = plan["nodes"][name], fresh[name]
            for field in ("formula_sha256", "pkg_version", "installed_versions", "pinned",
                          "foreign_install", "installed_options", "installed_head"):
                if old[field] != now[field]:
                    raise Error(f"Homebrew state changed for {name}; re-run the plan")
        journal_dir = Path(tempfile.mkdtemp(prefix="transaction-", dir=cache))
        write_json_new(journal_dir / "plan.json", plan)
        if verbose:
            print(f"Installation journal: {journal_dir}")
        completed = 0
        try:
            for name in plan["order"]:
                item = plan["nodes"][name]
                if item["provider"] == "installed":
                    continue
                request = {
                    "mode": "install", "name": name,
                    "target": str(downloaded[name]) if name in downloaded else f"homebrew/core/{name}",
                    "formula_sha256": item["formula_sha256"], "pkg_version": item["pkg_version"],
                    # `brew install` without --as-dependency marks the keg as
                    # installed on request; with it, Homebrew keeps the old
                    # keg's flag. A bare `upgrade` makes every outdated formula
                    # a root, so an upgrade must not relabel what is installed.
                    "as_dependency": (name not in plan["roots"]
                                      or (keep_request_flags and bool(item["installed_versions"]))),
                }
                if name in downloaded:
                    request["sha256"] = records[name]["sha256"]
                native(request, capture=False)
                receipt = native({"mode": "receipt", "name": name})
                write_json_new(journal_dir / f"{completed:04d}-{name}.json", receipt)
                completed += 1
        except Error as exc:
            packages = "package" if completed == 1 else "packages"
            hint = missing_libexec_hint()
            suffix = f" {hint}" if hint else ""
            raise Error(f"Stopped after {completed} {packages}; this is not a transaction rollback. "
                        f"Old versioned kegs are retained. Journal: {journal_dir}. {exc}{suffix}") from exc
        except KeyboardInterrupt:
            # Without this the journal path is lost behind a Python traceback.
            packages = "package" if completed == 1 else "packages"
            onoe(f"Interrupted after {completed} completed {packages}; this is not a transaction rollback. "
                 f"The package being installed may be incomplete. Old versioned kegs are retained. "
                 f"Journal: {journal_dir}.")
            raise
        ohai("Summary")
        bottles = "bottle" if completed == 1 else "bottles"
        print(f"🍺  Installed {completed} {bottles}. No Homebrew source build was permitted.")
        print("==> No cleanup was run. Existing reverse dependencies may still need a linkage review.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("command", choices=("plan", "install", "upgrade", "doctor", "coverage", "sync"))
    parser.add_argument("formulae", nargs="*")
    parser.add_argument("--apply", action="store_true", help="Install the complete validated plan (otherwise dry run)")
    parser.add_argument("--json", action="store_true", help="Print plan JSON")
    parser.add_argument("--available", action="store_true",
                        help="For upgrade, omit roots with missing runtime providers")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print verbose output")
    args = parser.parse_args(argv)
    try:
        if platform.system() != "Darwin" or platform.machine() != "x86_64":
            raise Error("Supported client: native Intel macOS 15 (Sequoia) or 26 (Tahoe), /usr/local Homebrew")
        config = load_config()
        records = registry()
        if args.available and args.command != "upgrade":
            raise Error("--available is only supported with upgrade")
        if args.command == "sync":
            if args.formulae:
                raise Error("sync takes installed core formulae, not explicit names")
            from .coverage_sync import sync
            report = sync(config, apply=args.apply)
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                render_sync(report, apply=args.apply)
            return 0
        if args.command == "coverage":
            if args.apply or args.formulae or args.available:
                raise Error("coverage takes neither formula names, --apply nor --available")
            targets_doc = read_json(Path(__file__).resolve().parents[1] / "policy/targets.json")
            if targets_doc.get("schema") != 1 or not isinstance(targets_doc.get("formulae"), list):
                raise Error("Invalid coverage target policy")
            installed = native({"mode": "coverage"})
            report = coverage_report(installed, targets_doc["formulae"])
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                render_coverage(report)
            return 0
        if args.command == "doctor":
            if args.apply or args.formulae:
                raise Error("doctor takes neither formula names nor --apply")
            guard = native({"mode": "guard-test"})
            print(json.dumps({"version": __version__, "repository": config["repository"],
                              "published_records": len(records), "guard": guard,
                              "gh_available": bool(shutil.which("gh")),
                              "raw_brew_upgrade_uses_personal_bottles": False}, indent=2))
            return 0
        names = args.formulae
        if not names:
            if args.command == "install":
                raise Error("install needs at least one formula name")
            names = native({"mode": "outdated"})
            if args.command == "upgrade":
                targets_doc = read_json(Path(__file__).resolve().parents[1] / "policy/targets.json")
                installed = native({"mode": "coverage"})
                report = coverage_report(installed, targets_doc["formulae"])
                if report["unmonitored_core"] and not args.json:
                    stream = sys.stdout
                    if is_color_enabled(stream):
                        opoo(f"{len(report['unmonitored_core'])} installed core formulae are not explicitly "
                             "on the target list; run `brew intel coverage` to review.", stream=stream)
                    else:
                        print("Coverage notice: "
                              f'{len(report["unmonitored_core"])} installed core formulae are not explicitly '
                              "on the target list; run `brew intel coverage` to review.", file=stream)
        if not names:
            if is_color_enabled():
                ohai("No unpinned, outdated core formulae.")
            else:
                print("No unpinned, outdated core formulae.")
            return 0
        inspector = lambda batch: native({"mode": "inspect", "names": batch})
        plan = Planner(inspector, records, max_nodes=config["max_graph_nodes"],
                       allow_drift_as_missing=bool(args.available)).make(names)
        skipped: list[dict] = []
        if args.available:
            missing_providers = missing_provider_details(plan, records)
            plan, skipped = filter_available_plan(plan)
            if skipped:
                if args.json:
                    print(json.dumps({"skipped": skipped,
                                      "missing_providers": missing_providers}, indent=2), file=sys.stderr)
                else:
                    render_skipped(skipped, missing_providers=missing_providers)
            if not plan["roots"]:
                if args.json:
                    print(json.dumps(plan, indent=2))
                else:
                    if is_color_enabled():
                        ohai("No fully available upgrade roots; nothing installed.")
                    else:
                        print("No fully available upgrade roots; nothing installed.")
                return 0
        if args.json:
            print(json.dumps(plan, indent=2))
        elif args.command == "upgrade":
            render_upgrade(plan)
        elif args.command == "install":
            render_install(plan)
        else:
            render(plan)
        if args.apply:
            if args.command == "plan":
                raise Error("plan is read-only; use install/upgrade --apply")
            apply_plan(plan, records, config,
                       cache=Path.home() / "Library/Caches/homebrew-intel",
                       verbose=args.verbose,
                       keep_request_flags=args.command == "upgrade")
        elif not args.json:
            print("\nDry run only. Add --apply to install. Missing bottles cause an error, not compilation.")
        return 0
    except (Error, KeyError, TypeError, OSError) as exc:
        onoe(str(exc))
        return 1
    except KeyboardInterrupt:
        onoe("Interrupted.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

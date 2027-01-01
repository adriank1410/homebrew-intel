# Maintainer operations

## Repository and settings

The repository has already been created. `python3 scripts/deploy.py` remains a
no-write validation/helper for a fresh deployment; do not run its fresh-create
path against this repository. Future source changes belong in reviewed PRs.

Recommended server-side settings are squash-only merge, update-branch support,
automatic deletion of merged topic branches, read-by-default Actions permissions,
required `tests`, no force-push/deletion of `main`, protected `v*`/`intel-*`
tags, and a separate ruleset on `coverage/intel-installed`. That standing branch
restricts creation, updates and deletion to repository admins; it must not copy
`main`'s pull-request or non-fast-forward rules, because `brew intel sync --apply`
pushes with `--force-with-lease`. Restricting deletion also stops GitHub from
removing the reused head when merged topic branches are deleted automatically.
Workflow actions are pinned to reviewed full commit SHAs. Registry automation
uses a private GitHub App installed only on this repository. Configure repository
variable `INTELBREW_APP_CLIENT_ID` and secret `INTELBREW_APP_PRIVATE_KEY`. The App
needs Contents, Pull requests, Actions and Workflows read/write permissions; Metadata read
is mandatory. It needs no webhook, OAuth user authorization or account permissions.
The main-branch publication, recovery, registry and pin-maintenance jobs create
installation tokens explicitly restricted to `homebrew-intel`. Publication and
recovery request Workflows write: GitHub requires it to create a release at the verified build
commit when workflow files have changed on the default branch in the meantime.
The registry token retains only Contents, Pull requests and Actions write.
Pin maintenance requests Contents, Pull requests and Workflows write so its
maintenance branch can incorporate newer main commits containing workflow changes.
After adding the App permission, approve the installation's permission update
before deploying the workflow. Never retarget a release to a newer commit to
avoid this requirement; its tag must identify the verified pipeline snapshot.
Tokens
expire after one hour and the pinned action revokes them at job completion.
The controller accepts only the exact `app/<slug>` identity returned by that
action. Missing identity or credentials do not fall back to a personal token.

Using the App to create/update PRs avoids the human workflow-approval gate that
GitHub applies to PRs created with `GITHUB_TOKEN`. The repository's "Allow GitHub
Actions to create and approve pull requests" switch alone does not remove that
gate. The controller never approves reviews. Attestation verification uses the
separate built-in token (`INTELBREW_ATTESTATION_TOKEN`); the App needs no extra
attestation permission. Its private key is not passed to builds or package tests.
Verify GitHub settings separately before treating them as a security boundary.

### Update the Homebrew pair

`policy/config.json` records both `brew_commit` and `core_commit`. Production
planning and runner preparation use exactly that pair; an explicit mismatched
`INTELBREW_CORE_COMMIT` is rejected. Published records retain their original pins.

`homebrew-pins.yml` is scheduled every three hours at minute 25 UTC and supports manual dispatch on `main`;
automatic pin changes land at least six hours apart.
GitHub delays and drops scheduled runs under load, so every completed `Sequoia Intel bottles`
run on `main` also triggers it. A scheduled or sweep-triggered run proceeds only when the pins
on `main` last changed at least six hours earlier; a manual dispatch always checks.
It proposes current upstream main commits together on `automation/homebrew-pins`,
refreshes an existing proposal from repository main, and opens or updates a PR
using the scoped App token. If registry maintenance moves that branch during the update, the
run prepares it again from the new tip. Registry maintenance squash-merges that pull request after the required `tests` check
succeeds for that exact head. It does not queue GitHub auto-merge. A failed
native check leaves the proposal open.
After merging the exact tested head, maintenance dispatches a full bottle sweep
on `main` so new formula versions are considered without waiting for the next
scheduled build. A dispatch failure fails maintenance visibly; the hourly bottle
schedule remains the fallback. GitHub can delay scheduled runs.

The Linux schedule prefilter uses live Homebrew API metadata only when its
`tap_git_head` matches the reviewed core pin. While upstream has advanced, it
conservatively delegates planning to the Intel runner. This may allocate an
hourly native planning job even when no bottles need building; the native
planner still suppresses covered builds. Comparing recipe bytes alone cannot
prove that a newer API engine evaluated them like the pinned engine.

For a manual proposal, run `python3.11 scripts/update-homebrew-pins.py` to inspect
the upstream pair, or add `--write` to update both fields locally before opening
a PR. The native check loads all reviewed targets through the production bridge
and invokes an actual Cargo formula fetch hook in staged source, using the
GitHub Intel runner's Rust toolchain. It deliberately calls the hook directly:
`brew fetch` can otherwise skip it when build dependencies are absent. This is a
compatibility smoke check, not a substitute for full bottle build/pour validation.

The required `tests` status combines unit/policy checks and the applicable native
result. A failed, cancelled or skipped required native run cannot report success.
Registry-only PRs and their dispatched checks skip the Intel job. To force it on
a reviewed branch, run `gh workflow run checks.yml --ref BRANCH -f native=true`.

### Recover a failed publication

`recover.yml` can publish existing `verified-<root>` artifacts from a completed
`bottles.yml` run on `main`, without rebuilding or issuing replacement attestations.
A failed main bottle run triggers one automatic recovery pass for failed
publication jobs (including timeouts) with retained verified artifacts. Recovery does not trigger
itself, and build or verification failures are not treated as publish failures.
The build and verify jobs retry `actions/upload-artifact` twice after a failed
attempt. Later attempts set `overwrite` because a failed create can leave the
artifact name reserved. The job fails when none of the three attempts succeeds.
Recovery still requires a `verified-<root>` artifact from a completed
verification job.
For an explicit retry after repairing a persistent failure, dispatch it on `main`
with `source_run` and `roots` (a JSON array, at most 24 roots).
It checks the source run, successful independent verification, original manifest
and asset attestations before publishing with a fresh App token. The records and
release targets retain the original build run and commit; the recovery job runs
the current trusted code. Artifacts must still be available and the pinned Brew
commit must still match. If a release already exists, retry verifies its tag,
asset sizes and SHA-256 digests against the original candidate, and uploads only
missing assets. It never replaces an existing asset. An already-pushed branch is
reused through the normal registry validation; merged or closed PRs are not
recreated.

The recovery job also requests Workflows write, scoped to this repository.
Use this after fixing publication credentials: rerunning an old workflow uses
its old token-permission inputs even when the default branch has been fixed.

To request a reviewed native build through the repository, edit
`policy/build-request.json` on `main`, choose one name from `policy/targets.json`,
and increment `sequence`. Only that path is a push trigger for the expensive
bottle workflow; ordinary code/docs commits are not.

Before merging pipeline changes, dispatch `bottles.yml` on the review branch
with a small selection such as `formula=simdjson,gnupg`. This also exercises
partial failure if one selected root is blocked by policy. This runs the native source/guard tests, build and fresh
runner verification. Publication remains restricted to `main`; a branch run
cannot produce client-trusted releases. On an Intel Sequoia Mac, the read-only
native tests (which may download source archives into Homebrew's cache) run with:

```sh
INTELBREW_NATIVE_TESTS=1 python3.11 -m unittest discover -s tests -p test_native.py -v
```

## Review a build

Open the workflow run on GitHub. Verify both Intel jobs, native receipts,
`brew linkage --test`, `brew test` and attestation. Inspect package versions/
revisions, recipe hashes, core/engine commits, dependency closure and licenses.
The publisher creates a registry PR and dispatches `checks.yml` explicitly.
The App also triggers ordinary PR checks without a human approval step. Only
PRs authored by the configured App,
same-repository registry changes matching the attested release manifest qualify
for immediate, head-pinned automated merging. The protected `main` still requires the `tests` check and an
up-to-date base. Do not bypass a missing check.
When independent builds publish the same dependency, the controller can rebuild
a conflicted registry branch from main after checking both attested manifests.
It preserves the already-published dependency only when its recipe, version and
provenance match; incompatible records or a changed main snapshot stop the repair.
A record that `main` has not changed since the branch point, such as the older
version of the root being updated, is replaced as a clean merge would replace it.
A record that `main` did change still stops the repair, and the pull is closed as stale.

Source and workflow PRs still need explicit owner approval to merge. The
App-authored Homebrew pin update is the maintenance exception above, and the narrowly
scoped owner-authored `coverage/intel-installed` PR is the exception described below. On a client run
`brew update`, then `brew intel doctor` and `brew intel plan NAME`. Apply a small
subset first. Build dispatch or release creation is not permission to change the
user's Cellar.

## Missing or stale bottles

A missing bottle on the client is an error, not a source fallback. Trigger a
build for the desired root. A compatible official bottle is preferred. Recipe,
revision or runtime drift triggers rebuilding, except a change of only the
official `bottle do` block (see [architecture](ARCHITECTURE.md)). Unreviewed licensing obligations,
unsupported VCS resources, cycles, excluded heavy builds, >60 source nodes or >2 GB
of candidate artifacts stop the run. Never remove a safety check merely to make
CI green.

The source-required profile supports standard copyleft archives with retained
license notices and verified source contents. Full-commit Git exports are also
supported, including submodules at their recorded Git commit, as are
exact-revision Subversion exports. Unpinned Git and other VCS strategies fail
explicitly before compiling dependencies. Source sets are fetched before building, then Go/Cargo source caches
are captured after compilation. GNU ftpmirror resources gain the canonical
ftp.gnu.org mirror; the original recipe and required checksum stay unchanged.
If an upstream host returns a bot challenge or refuses the download, source
collection is retried once with the inputs of the root's previously published,
attested source bundle; a file is used only when it matches the recipe checksum.
See [License review](LICENSE-REVIEW.md) for the
supported expressions and remaining limitations.

`all` checks the reviewed target list. Manual dispatch also accepts a comma-separated
subset. Completed candidate and verified artifacts select the downstream matrices;
a failed root stays failed but does not block successful siblings. No artifact
means no downstream job for that root. Existing matching bottles are reused.
Candidate and verified artifacts are retained for 35 days, covering the maximum
workflow duration so early results survive long build queues.
The workflow summary and failed root logs identify remaining coverage gaps.

## Client failure and recovery

The plan is checked for complete coverage before installation. Personal bottles
are downloaded and attested first, then metadata/state is checked again. A client
lock prevents two `brew intel` applications from overlapping; it does not lock
ordinary `brew` in another Terminal.

Completed packages get journal entries under
`~/Library/Caches/homebrew-intel/transaction-*`. A later failure does not roll
back prior installs. Old versioned kegs are retained and cleanup disabled, but
links can change. Do not blindly run uninstall/reinstall/cleanup/reset commands.
A corrupt cached download is retained for inspection; move an identified bad
file to Trash manually after checking its path.

## Scheduling, costs and privacy

Set `INTELBREW_ENABLE_SCHEDULE=true` after native validation. The bottle workflow
checks reviewed roots hourly at minute 15 UTC. Linux preflight can omit fully covered
roots only when its API metadata matches the resolved core revision. Uncertain
roots are inspected together on a pinned Intel runner before allocating build
jobs. This native preflight reuses metadata, checks source policy and reports
blocked roots independently. Up to 24 eligible roots enter each scheduled batch, ordered by the number of
required source builds and then name, with at most five concurrent root pipelines.
Each root builds, verifies on a separate fresh runner, and publishes independently;
a slow or failed build does not hold ready bottles behind a whole-batch barrier.
The reusable `bottle-root.yml` signs new artifacts; the CLI also accepts the legacy
`bottles.yml` signer, with the same exact commit, main-ref and hosted-runner checks.
When the sweep merges at least one bottle registry pull, it dispatches the next
full sweep itself, for up to eight waves, after those pulls reach `main`. A sweep
that publishes nothing, a single-root repair, and the eighth wave leave the
remaining roots to the hourly schedule.
The native preflight writes a coverage summary against the exact core and engine
pins: covered, eligible, selected, waiting for the batch cap, deferred for
dependency waves, and blocked roots with their reasons. A successful workflow
can still have incomplete coverage; the summary and warning state that explicitly.
The `llvm-no-pgo` recipe variant builds LLVM separately before Rust-dependent
waves; its provenance and retained verification gates are documented in
`docs/BUILD-HOLDS.md`.
The `openjdk-intel-boot-jdk-26` variant replaces only the AArch64-only macOS
boot JDK of `openjdk` 27.x with the pinned official x64 JDK 26.0.2.1. It is
documented in the same file.
Explicit small manual selections still force native verification; `all` uses the
same native preflight. A manual single-root request has its own concurrency group,
so an urgent repair can run alongside a sweep. A manual multi-root request and a
`policy/build-request.json` push each get a group of their own too: in the shared
sweep group a waiting run is replaced by the next one, so the hourly schedule
cancelled such a request while it waited behind a sweep. Repeated requests for the same root
remain serialized through a lock on the canonical planned root, also shared with
scheduled builds; aliases and whitespace cannot bypass it. Manual requests can
temporarily add runners beyond the sweep's five-root limit.
Registry maintenance runs
after successful Checks runs from this repository and every five minutes, revalidates eligible PRs, updates outdated branches, and
dispatches missing checks and retries cancelled or timed-out checks, with at most
three dispatch attempts per head commit. A test failure or exhausted retry budget
requires attention. GitHub can delay scheduled runs.
Disable the variable to pause both schedules; manual dispatch remains available.
Inter-job artifacts expire after 35 days. No paid-runner selection is automatic.
Conflicting registry changes or unreviewed licenses require attention; they do
not relax the policy or permit source fallback on clients.

Client updates remain manual. The following chain includes coverage publication
and requires the repository owner's authenticated `gh` account; other users omit
`brew intel sync --apply` (or use read-only `brew intel sync` separately):

```sh
brew update &&
brew intel sync --apply &&
brew intel upgrade --available --apply &&
brew upgrade --cask &&
brew cleanup
```

The Intel step includes official core bottles; the following step updates casks
with standard Homebrew dependency handling. Other taps are outside the client
scope. `--available` omits roots with missing bottle dependencies and reports them.
Its JSON diagnostics on stderr include unique `missing_providers` with target
and published versions, distinguishing absent records, version or scheme
mismatches, changed recipes and runtime dependency drift. The plan on stdout
keeps its existing shape.
A formula blocked by the Mac's own state appears there with reason `pinned`,
`installed_options_or_head`, `foreign_install` or `installed_newer`; only the
roots that need it are skipped.
Without it, incomplete coverage stops the whole operation. A separate
`brew cleanup` can remove retained old kegs; it is never run by this client.

Only canonical candidate package names were retained from the local audit. No
Brewfile, machine configuration, cask inventory, user-directory path, credential,
original archive or full installed-info snapshot belongs in this public repo.

## Connector-triggered builds

A commit to `policy/build-request.json` on `main` starts the guarded workflow.
Set `formula` to one reviewed target and increment `sequence`; every edit is
visible in Git history. Registry PRs then follow the same attestation, required
checks and protected-branch merge path as scheduled builds.

## Updating installed-package coverage

Run `brew intel sync --json` for the detailed local eligibility report. Add
`--apply` to publish eligible additions using the repository owner's existing
GitHub CLI login. The client operates in a temporary checkout; it does not edit
the installed tap, change core remotes, remove existing targets, or install
packages. The fixed `coverage/intel-installed` branch avoids duplicate PRs.

Five-minute coverage maintenance merges that PR into `main`; it does not push the
coverage head. The owner CLI clones, optionally rebases, commits unsigned, and
`git push --force-with-lease` to `coverage/intel-installed`. Protect that ref
with ruleset `creation`, `update` (`update_allows_fetch_and_merge: false`) and
`deletion`, plus an admin bypass (`always`). Do not add `pull_request`,
`non_fast_forward` or `required_signatures`.

When the coverage PR falls behind `main`, maintenance validates its boundary
and reports that it is waiting for the owner, without attempting to write the
protected head. Run `brew intel sync --apply` with the owner's login to refresh
that pending PR even when the local report has no eligible additions. For an
already complete proposal, the owner client uses GitHub's branch-update API with
the exact expected head SHA. Checks must pass again on the updated head before
maintenance can merge it. No branch protection or App bypass is changed.

Five-minute coverage maintenance runs on trusted `main` with the same short-lived App
token. It accepts only the expected owner, branch, repository and base; exactly
`policy/targets.json` may change, strictly by adding canonical names. Current
official metadata must identify a stable, enabled core formula. Licensing and
source-build restrictions do not exclude monitoring. Required checks, an
up-to-date branch and the validated head commit remain
mandatory. It never approves a review or relaxes bottle publication checks.

A new target is monitoring intent, not a distribution exception. The build
planner still checks every dependency that must be compiled. For example, NumPy's
permissive license does not resolve a blocked GCC source build. Qt modules are
monitored too, while missing source-build and redistribution support is reported
by build planning. Removal or disabling upstream can stop a proposed addition.

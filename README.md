# Homebrew Intel bottles

**Preview:** bottle builds, independent verification and automated publication
have passed production tests. Coverage remains limited; see the current
[bottle registry](registry/), [validation results](docs/VALIDATION.md) and
[acceptance checklist](CONTRIBUTING.md).

Prebuilt Homebrew packages for Intel Macs running macOS Sequoia (15) or Tahoe (26).
`brew intel` uses official bottles when available and verified builds from this
repository when they are missing. Packages keep their `homebrew/core` identity;
Homebrew stays in `/usr/local`.

[Polski](README.pl.md) · [Architecture](docs/ARCHITECTURE.md) ·
[Operations](docs/OPERATIONS.md) · [Validation](docs/VALIDATION.md) ·
[Security](SECURITY.md) · [Third-party distribution](THIRD_PARTY.md)

## Install and use

```sh
brew tap adriank1410/intel
brew trust --command adriank1410/intel/intel
brew intel doctor
```

The first two commands add the tap and trust its `intel` command.
An existing `gh` installation, logged in to GitHub, is required to verify GitHub
attestations. Without a stored login (in GitHub Actions, for example), set
`HOMEBREW_GITHUB_API_TOKEN`; `brew` does not pass `GH_TOKEN` on to its commands:

```yaml
env:
  HOMEBREW_GITHUB_API_TOKEN: ${{ github.token }}
```

A stored `gh` login takes precedence over this variable.

To inspect or install one formula, pass its name. `simdutf` is only an example;
any name from the [registry](registry/) works the same way:

```sh
brew intel plan simdutf
brew intel upgrade simdutf --apply
```

`plan`, `doctor`, and `upgrade` without `--apply` are non-installing client
operations. Package changes require `--apply`. Add `-v` / `--verbose` for
detailed attestation verification diagnostics, source URLs, and transaction journal paths.

## How updates are selected

For each requested formula, the client prefers:

1. the current formula version, if already installed;
2. an official Homebrew bottle compatible with the Mac;
3. a reviewed bottle from this repository's registry.

If no usable bottle exists, the operation stops. It never compiles on the Mac.
Existing versioned kegs are preserved, and the client does not uninstall,
force-overwrite, clean up, or roll back packages. A multi-package operation is
not atomic, so a later failure can leave earlier packages installed.

Normal `brew upgrade` does not read this registry. Use `brew intel plan` and
`brew intel upgrade --apply` when this bottle service should participate in an
upgrade. An explicit package list is useful when another candidate is missing;
for example, `brew intel upgrade simdutf --apply` does not wait for Qt.

To update only packages whose entire dependency chain has a bottle:

```sh
brew update &&
brew intel upgrade --available --apply &&
brew upgrade --cask &&
brew cleanup
```

The Intel command covers official and repository bottles for `homebrew/core`.
Casks use standard Homebrew, including its dependency handling. Formulae from
other taps need separate updates. Unavailable roots are reported and skipped. Without `--available`, incomplete
coverage still stops the entire operation. Installation remains manual; no local
background service is installed. `brew cleanup` is a separate user choice and
can remove the old versions retained by this client.

For individual missing-provider details, run
`brew intel upgrade --available --json`. Diagnostics on stderr distinguish
missing published records, version or scheme mismatches, changed recipes and
runtime dependency drift; the available upgrade plan remains on stdout.
A formula that this Mac's own state blocks (pinned, installed with options or
HEAD, a foreign install, or a newer installed version) is reported the same
way, and only the roots that need it are skipped.

Every repository bottle is checked before installation for its hash, formula and
revision, recipe and dependency metadata, original core identity, and GitHub
attestation. The source-build guard is process-local and fails closed if
Homebrew tries to compile during a client operation. This is an installer
policy, not an operating-system sandbox.

Verified local bottles are loaded through a process-scoped Homebrew exception.
An explicit `HOMEBREW_FORBID_PACKAGES_FROM_PATHS` still blocks installation;
global Homebrew settings are not changed.

## Coverage and builds

### Available bottles

[The registry](registry/) lists the bottles available to the client.

[The target list](policy/targets.json) contains monitored build candidates, not
guaranteed bottles. Monitoring includes stable, correctly identified installed
`homebrew/core` formulae regardless of license or source-build feasibility.
Redistribution policy, VCS sources, blocked source builds and Qt constraints are
enforced later when planning a source build; they do not prevent use of an
available official or personal bottle.

All 36 modular Qt6 module formulas (such as `qtbase`, `qtdeclarative`,
`qttools`, and `qtsvg`) have verified bottle records in the registry.
Those records may describe older versions. When core updates Qt, modules are
rebuilt in dependency waves; a record is usable only when the client's current
formula and dependency checks accept it.

### Checking and extending coverage

`brew intel coverage` compares installed formulae with the target list locally.
`brew intel sync` additionally checks current metadata and installation state. It
excludes aliases and non-core names, disabled formulae or those without a stable
version, options or HEAD installs, foreign installs, versions newer than stable,
and missing or invalid metadata. Both are read-only without `--apply`; `--json`
includes individual reasons.

`brew intel sync --apply` publishes eligible new core names through one additive
coverage PR. It requires the repository owner's authenticated `gh` account. The owner can
insert `brew intel sync --apply &&` after `brew update &&` in the update chain
above. Other users can inspect coverage with `brew intel sync` without publishing.

The five-minute maintenance job rechecks eligibility and merges only the exact
validated head after protected checks pass. A later `brew update` brings the new
list to the Mac.

Repeated sync reuses the pending PR; uninstalling a formula does not remove
it from monitoring. External-tap names, casks, local paths and full inventory
snapshots are not uploaded. Package installation remains a separate command.

The `Coverage` summary describes monitored installed formulae and eligible
additions to the target list. Zero eligible additions does not mean that every
monitored formula has a current bottle.

### Blocked and held builds

Heavy source builds exceeding the physical limits of ephemeral GitHub-hosted runners
(`macos-15-intel`: 6-hour execution timeout, ~14 GB available SSD storage, 4 vCPUs)
are explicitly excluded via `blocked_source_builds` in `policy/config.json`.
Specifically, `qtwebengine` (Chromium engine with ~40,000 translation units,
requiring more than 35 GB disk space and 8–10 hours of CPU compilation) and
formulas requiring it (`qt`, `qtwebview`) cannot be built on standard runners.

Roots that would compile a formula whose `depends_on arch:` the Intel host
cannot meet, such as `openjdk` 27 (upstream now requires Arm on macOS) and
`epubcheck` through it, are blocked by the planner before any build starts.

`source_build_holds` still lists the earlier `openjdk` 27.0.1.1 formula file
and holds the `hashcat` 8.0.0 formula file (its Metal test
aborts on the Intel runner). It also holds the `archi-steam-farm` 6.3.11.7
formula file together with the `dotnet` 11.0.100 formula file (the .NET 11
analyzers fail the build with CA1307 errors). Each hold expires when one of
its files changes.

The Qt 6.11.2 and md4c 0.6.0 pair and the ocrmypdf 17.13.0 recipe hold were removed
after Sequoia bottles for `qtbase` 6.12.0_1 and `ocrmypdf` 17.13.0 were published.
`blocked_source_builds` still excludes `llvm`, `qt`, `qtwebengine`, and `qtwebview`.
See [build holds](docs/BUILD-HOLDS.md).

CI also applies two standing renewals so these cases do not need a manual
policy refresh on every recipe bump. Every CI `brew test` sets
`HOMEBREW_GITHUB_ACTIONS=1` and unsets `GITHUB_ACTIONS_HOMEBREW_SELF_HOSTED`,
matching official Homebrew, so formulae such as `streamlink` use their GitHub
Actions test path.

A `source_required_formula_exceptions` entry is auto-renewed
only when the new recipe's source checksum matches and the reviewed license
file is bit-identical to the hash stored in the exception; otherwise the
planner still skips the root for review.

A repeatable, allowlisted compile failure of the same root and dependency-hash pair,
seen twice in a row, holds that pair at runtime until either hash changes. The first
failure stays red as evidence; later runs skip the compile, post a notice, and leave
sibling roots green. Those runtime holds are not written to `source_build_holds` on
`main`. See [redistribution review](docs/LICENSE-REVIEW.md) and [build
holds](docs/BUILD-HOLDS.md).

### LLVM and openjdk builds

An LLVM install used only as a compiler, with no source-built formula that needs it
at runtime or during its formula test, is built from source and omitted from the
candidate set. Homebrew's `llvm` formula then skips the profile-guided bootstrap and
its `check-clang` / `check-llvm` suite.

A standalone `llvm` bottle uses the explicitly approved
`llvm-no-pgo` recipe variant, retaining both upstream and executed recipes and
the normal independent verification gates; see [BUILD-HOLDS](docs/BUILD-HOLDS.md).

The unmodified PGO bottle build exceeds the six-hour runner limit. CI does not start a
root that source-builds this LLVM and also source-builds a formula that needs
it at runtime, such as `rust` or `lld`. That closure does not finish inside
the six-hour job. A matching LLVM bottle lets the root be selected again.
Compatible official bottles and the published `llvm@22` bottle remain usable.

`openjdk` 27.x uses the explicitly approved `openjdk-intel-boot-jdk-26` recipe
variant. Upstream's macOS boot JDK for 27.x is AArch64-only, so the variant
swaps only that resource for the official x64 JDK 26.0.2.1 build, pinned by
URL and SHA-256. Any other upstream layout stops before compilation; see
[BUILD-HOLDS](docs/BUILD-HOLDS.md).

### Schedules and pin updates

Homebrew pin maintenance checks the engine and core commits together on a
schedule and after bottle runs, because GitHub delays scheduled runs, and
moves them at most once every six hours. It proposes a paired-pin PR, which merges only after native
compatibility checks pass for that exact head. A merged pin update immediately
requests a full bottle sweep; publication and dependency waves still take
time.

Set `INTELBREW_ENABLE_SCHEDULE=true` to enable hourly candidate checks and five-minute
PR maintenance. Scheduled checks inspect uncertain candidates together on one
Intel runner. Shared missing dependencies are built first. When a sweep merges
at least one bottle, it starts the next wave itself, for up to eight waves.
A sweep that publishes nothing leaves the remaining roots to the hourly
schedule. Each sweep selects up to `scheduled_batch_size` roots (currently 24),
and later candidates are reconsidered on the next wave.
Already covered roots do not receive separate build/verification runners.
Blocked roots are reported without stopping eligible siblings. Build and
verification jobs remain limited to five concurrent Intel runners per run. The
selected batch must fit GitHub's 256-job matrix limit.

### Build, verification and publication

The workflow builds and verifies on `macos-15-intel`, then publishes through a
separate validation step. It uses official core recipes, a pinned Homebrew
engine, fresh-runner bottle installation, formula tests, linkage checks, and
attestation. Each successful root can proceed even if another root fails.

Publication creates a registry PR. Automation checks its records against the
attested release manifest, dispatches tests, and merges the exact validated head
once the protected branch checks pass. It never queues GitHub auto-merge. The client
sees the records after that merge.

GPL, LGPL, AGPL and MPL packages use a source-required publication profile.
Their releases include the recipe, declared sources and patches, upstream license
notices and downloaded Go/Cargo source inputs, with a checked source index.
The client provides a link to the matching source bundle (displayed with `-v` / `--verbose`).
Git sources pinned to a full commit, including submodules pinned by that commit,
and Subversion sources pinned to an exact revision can be archived; unpinned VCS
and other VCS strategies still require further support.
See [source publication requirements](docs/LICENSE-REVIEW.md).

### Build requests and local checks

To request one reviewed target, edit `policy/build-request.json` on `main` and
increment `sequence`. See [Operations](docs/OPERATIONS.md) for the review and
failure-recovery procedure. Local checks are:

```sh
python3 -m unittest discover -s tests -v
python3 scripts/check-project.py
```

## Scope

The supported client is Intel Homebrew under `/usr/local` on Sequoia or Tahoe. The project
does not cover Apple Silicon, other prefixes, casks, foreign taps, HEAD or
custom-option builds, unattended client scheduling, paid-runner fallback, or a
general ABI-compatibility guarantee.

## License

Project code is [BSD-2-Clause](LICENSE). Homebrew recipe material retains the
license and notices in [LICENSES](LICENSES/Homebrew-BSD-2-Clause.txt) and
[THIRD_PARTY.md](THIRD_PARTY.md).
Distributed programs retain their own licenses.

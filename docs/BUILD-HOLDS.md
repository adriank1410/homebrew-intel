# Source-build holds

These holds in `policy/config.json` apply only when the planner would select
`provider=build`. They are not successful builds and do not supply missing
bottles. A hold matches one formula file when `dependencies` is empty, or an
exact set of dependency recipe files when that list is present. An empty list
matches that formula file alone.
Scheduled native preflight reports the blocked root and continues with
eligible siblings. The CI build planner enforces the same policy for manually
requested roots and for transitive build, runtime and test dependencies.

Compatible official bottles and matching personal bottles remain eligible.
Personal-bottle dependency drift still forces re-planning; a stale bottle cannot
bypass a source hold. The client still refuses an incomplete bottle graph.
No target, existing registry record, release, source guard, signature check,
license requirement or recipe is removed or weakened by these holds.

`source_build_holds` currently holds two formula files from the
26 October 2026 incident below, `openjdk` 27.0.1.1 (hash refreshed after the
19 November 2026 pin bump) and `hashcat` 8.0.0, and the
`archi-steam-farm` 6.3.11.7 / `dotnet` 11.0.100 pair from the 13 November 2026
incident. The Qt
6.11.2 pair and the ocrmypdf 17.13.0 recipe below were removed from
`source_build_holds` after publication.

## Incident: 22 September 2026

Evidence: [Sequoia Intel bottles run 35743217955](https://github.com/adriank1410/homebrew-intel/actions/runs/35743217955).
The pinned Homebrew engine was `1d86792829d8f5986edb6272fc5b36a38d055f5c`
and core was `5447a4b46cb84f266998a4e5e25e3e26941c9447`.
Both affected jobs passed runner preparation and the 16 native smoke tests.

### Qt: an upstream dependency incompatibility, not a timeout

[`qtbase` job 106810243028](https://github.com/adriank1410/homebrew-intel/actions/runs/35743217955/job/106810243028)
built Qt 6.11.2 after installing md4c 0.6.0. Compilation of
`src/gui/text/qtextmarkdownimporter.cpp` failed at the `DialectGitHub` static
assertion with `1068812 == 1593100` (false). Repeating the same pinned recipe and
dependency graph does not resolve this source incompatibility.

The hold was the pair of recipe-file hashes in `source_build_holds`: Qt 6.11.2
`77fb639065c7f11b3c9c781a38013c2172f6c1fc3e5fe58efc1af975b6f861c5` together with
md4c 0.6.0 `de1668120c0626d17e55981476fb6169f112606c43e4bc35991d50aff21666cd`.
It applied only when a published package would be built from that exact pair.
Other Qt modules are not individually excluded. A complete, matching bottle
graph is still installed.

Pin maintenance moves `core_commit` at most once every six hours
through the reviewed native gate when Homebrew's main branch moves.
The next bottle run then sees the new recipe files. If either hash differs,
the hold does not match and `qtbase` is built with the normal scheduler. No
policy edit is required for that retry. After a successful publication, delete
the stale hash entry so the policy file does not keep a pair that can no
longer occur.

That deletion is done. `qtbase` 6.12.0_1 is published as
`intel-39399228992-1-qtbase`. On core
`848bfa81ec12746fdd90a48d9bbc65e518e4cd39` the formula file SHA-256 is
`7964578a98c1d8e8d443cd2b83e1874cfecd280a5779a047f279db2321c1e97d`, which is
the bottle's `formula_sha256`. The 6.11.2 pair was removed from
`source_build_holds`.

Do not delete the assertion, patch the recipe silently, relabel an old bottle's
dependency hashes, or disable dependency drift detection to obtain a green run.

### ocrmypdf: pypdfium2 cannot fetch ctypesgen inside the sandbox

Evidence: [Sequoia Intel bottles run 36781482650](https://github.com/adriank1410/homebrew-intel/actions/runs/36781482650).
The pinned core was `c799c7ec3bc29124301389b207b3430368748fc0`.
`ocrmypdf` 17.13.0 installs `pypdfium2` 5.13.0 from
`pypdfium2-5.13.0.tar.gz`
(`7ca2d8e31bd8d0d40c496416b7d8bea423388669ffd494929f50e8c3a82326b8`).
That package's build requires `ctypesgen` from a git URL. Homebrew's isolated
pip install uses `--no-binary=:all:`, so the fetch fails and repeating the same
formula file does not succeed. The Qt hold was a pair because both recipe
files decided that failure. This one is the formula file alone:
`39b84c91d0b8af18ffcd5bddbcae49cabbac0ea6ac26e8d872083ead3f9f2499`.

The hold expired when `ocrmypdf.rb` changed. It did not publish a bottle by
itself. A manual dispatch of that exact file stopped in the planner with
`Source build excluded by policy: ocrmypdf` instead of starting the source
build. After a successful publication, delete the stale hash.

That deletion is done. `ocrmypdf` 17.13.0 is published as
`intel-39377814000-1-ocrmypdf`. On the same core pin the formula file SHA-256
is `1378b58fcd1888c0430167dc0c72a8b99202acc6667972b290e8fdb739119def`, which
matches the bottle. The previous hash was removed from `source_build_holds`.

### LLVM: bottle builds run the profile-guided suite; compiler-only installs do not

[`deno` job 106819757455](https://github.com/adriank1410/homebrew-intel/actions/runs/35743217955/job/106819757455)
was cancelled at the six-hour runner limit. Compilation of the early LLVM 23.1.1
stages had finished. At 19:35 UTC the formula started
`cmake --build . --target check-clang check-llvm`, and that command was still
running at 21:46 UTC. Deno itself had not started.

Homebrew enables that profile-guided path only for a stable macOS bottle build
of the unversioned formula. `llvm@22` 22.1.8 is already published because a
versioned formula skips the path. `--build-from-source` skips it as well.

`deno` needs `llvm` only while compiling. `lld` and `rust` need unversioned
`llvm` at runtime. The planner still classifies that LLVM and those runtime
dependents as transient when no published package needs them: the install mode
would be `--build-from-source`, and they would stay out of the candidate set.
CI does not start that combined root. The separately reviewed `llvm-no-pgo`
profile described below permits a standalone LLVM bottle build.

Skipping the profile-guided suite is not enough when another source build needs
that LLVM at runtime. On
[run 37103277240](https://github.com/adriank1410/homebrew-intel/actions/runs/37103277240)
`--build-from-source` compiled LLVM in about 3h49m (09:45–13:34 UTC) and then
`rust` in about 1h12m. `deno` reached `cargo install` at 14:58 UTC and was
cancelled at the six-hour limit. The same cancellation happened again on the
following sweep. CI now refuses that closure before compilation: a plan that
source-builds a `blocked_source_builds` formula and also source-builds a
formula that needs it at runtime or test time stops with
`Source build excluded by policy: llvm`. The schedule records the root as
blocked and continues with eligible siblings. A manual dispatch hits the same
error in the build planner. A matching LLVM bottle removes the source build,
so the root can be selected again. A build-only LLVM edge, with no source-built
runtime dependent, still uses `--build-from-source`.

### Approved LLVM recipe variant: `llvm-no-pgo`

The owner approved this explicit variant on 13 October 2026. It changes only
the upstream `pgo_build` assignment to `false`, retaining the rest of the recipe.
The PGO bootstrap and its conditional `check-clang`/`check-llvm` stage therefore
do not execute. This trades upstream PGO optimization for a build that can fit
the standard hosted runner budget; it does not claim upstream recipe identity.
An unfamiliar or ambiguous upstream assignment fails before compilation.

`policy/config.json` enables the variant only for unversioned `llvm`, now a
reviewed standalone target. The recipe is changed temporarily on the ephemeral
build runner, installed with `--build-bottle`, and restored on context exit.
The bottle record includes `build_profile: llvm-no-pgo`. Its `formula_sha256`
identifies the original pinned core recipe, while `recipe_sha256` identifies the
executed variant embedded in the bottle. The source bundle retains both
`recipe/llvm.rb` and `recipe/llvm-no-pgo.rb`, an explicit profile label and rebuild
instructions. Verification checks the exact permitted transformation and both
hashes before accepting the candidate. Clients need the updated tap to read the
new optional profile field.

The usual independent bottle pour, receipts, linkage checks, formula test,
source validation and artifact attestation remain mandatory. The raw LLVM hold
still rejects a closure that would compile LLVM and a source-built runtime
dependent in one job. A matching published LLVM bottle allows Rust and those
dependent roots to proceed in later waves. No hosted timeout is increased and
`llvm@22` is not substituted for the dependency named by core.

### Approved openjdk recipe variant: `openjdk-intel-boot-jdk-26`

The owner approved this explicit variant on 23 October 2026. Since homebrew-core
commit `a7f6b0e35d` (`openjdk 27.0.1`), the macOS `boot-jdk` resource is a single
JDK 27 AArch64 archive with no `on_intel` alternative. On the x86_64 runner
`configure` rejects it: "Potential Boot JDK ... is not a working JDK" and
"The path given by --with-boot-jdk does not contain a valid Boot JDK"
([run 39914935399](https://github.com/adriank1410/homebrew-intel/actions/runs/39914935399),
[run 39932677468](https://github.com/adriank1410/homebrew-intel/actions/runs/39932677468)).

The variant changes only the URL and SHA-256 inside the macOS block of the
`boot-jdk` resource. It uses the official macOS x64 JDK 26.0.2.1 build from
jdk.java.net, which upstream itself used as the Intel boot JDK before
`a7f6b0e35d`:

- URL: `https://download.java.net/java/GA/jdk26.0.2.1/3b8e6c7ec6274148a7aa15e7e7dfb53c/1/GPL/openjdk-26.0.2.1_macos-x64_bin.tar.gz`
- SHA-256: `5ec3817530ffa1c38f15a55609a2767335bbd0c59ea8ce41aad68d3cd620c0ae`

JDK 26 is the N-1 boot JDK that the JDK 27 build supports. The Linux block,
the source archive and every install step stay as upstream wrote them. The
variant applies only when the recipe is class `Openjdk`, its source is a `jdk27u`
`jdk-27...-ga` tag, it has exactly one `boot-jdk` resource, and that resource's
macOS block contains only a JDK 27 `_macos-aarch64_bin` URL and its checksum.
Later 27.x updates therefore keep using the pinned boot JDK. JDK 28, a restored
upstream Intel boot JDK, or any other layout stops before compilation with
"review needed".

The mechanism is the same as `llvm-no-pgo`. `policy/config.json` enables the
variant only for unversioned `openjdk`. The recipe is changed temporarily on the
ephemeral build runner and restored on context exit. The bottle record includes
`build_profile: openjdk-intel-boot-jdk-26`. Its `formula_sha256` is the pinned
core recipe and its `recipe_sha256` is the executed variant. After the variant
is applied, sources are collected again so that the source bundle contains the
JDK 26 archive that was actually used, rather than the unused AArch64 archive.
The bundle keeps `recipe/openjdk.rb`, `recipe/openjdk-intel-boot-jdk-26.rb`, a
profile label and rebuild instructions. Verification re-derives the variant and
accepts only the pinned boot JDK URL and checksum. All other verification gates
stay as they are.

To retire the variant, remove the `openjdk` entry from `build_profiles` in
`policy/config.json` and from `APPROVED_BUILD_PROFILES` in `intelbrew/core.py`.
Do this when upstream restores an Intel boot JDK or moves to JDK 28; at that
point the variant already refuses to apply.

## Incident: 26 October 2026

Evidence: [Sequoia Intel bottles run 40329905222](https://github.com/adriank1410/homebrew-intel/actions/runs/40329905222)
(head `21ffa00`) and its duplicate
[run 40333768607](https://github.com/adriank1410/homebrew-intel/actions/runs/40333768607)
(head `bde28e7`) failed for the same two reasons. Both ran with core pin
`f046c3cb8ad40f4edf8a5e5c1710615bb93a1c2f`. The owner chose to hold both
formula files rather than change either recipe.

### openjdk: upstream now requires Arm on macOS

Homebrew-core commit
[`2d52dc6671`](https://github.com/Homebrew/homebrew-core/commit/2d52dc6671cddf66a3bee75aa2b2b68236894664)
("openjdk: require Arm on macOS") added `depends_on arch: :arm64` inside
`on_macos`. [`openjdk` job 121597153023](https://github.com/adriank1410/homebrew-intel/actions/runs/40329905222/job/121597153023)
stopped with "openjdk: The arm64 architecture is required for this software."
The `openjdk-intel-boot-jdk-26` variant replaces only the boot JDK resource, so
it does not get past this requirement. A client would also reject a bottle
built from this recipe at its requirement check. The arm64 requirement is not
removed or patched: that alternative was rejected.

The hold was first recorded for the `openjdk` 27.0.1 formula file alone:
`0fea82ef0501c239c6c228105f59f9c01a4895b6c98db274955213d8c79329ad`.
On 19 November 2026 pin maintenance moved core to
`b966daf54c1c10728b976b640a1c615ada5c3e5f` (`openjdk` 27.0.1.1). That expires
the 27.0.1 hash, so the scheduler selected `openjdk` again. [Sequoia Intel
bottles run 44535018658](https://github.com/adriank1410/homebrew-intel/actions/runs/44535018658)
failed at the same requirement check: "openjdk: The arm64 architecture is
required for this software." The current hold is the `openjdk` 27.0.1.1
formula file alone:
`dd7a5484168f8af7f68b68752e9538b89258c5f1e50ce6ff71e80fb04da83ed6`.
The published `openjdk` record is not changed and remains subject to the normal
dependency drift checks.

Each new `openjdk` recipe expired the hold and turned a sweep red again: on
13 December 2026 `openjdk` (run 49109242039) and `epubcheck` through its
`openjdk` dependency (run 49135636919) failed at the same requirement check.
Native inspection now reports `arch_unsupported` for a formula with a
`depends_on arch:` requirement the Intel host cannot meet, and the planner
reports a root that would have to compile such a formula as blocked ("Requires
another CPU architecture (depends_on arch)") instead of scheduling a build that
can only fail. This follows Homebrew's own requirement metadata, so it needs
no per-version hold and lifts itself when upstream drops the requirement. It
applies only to source builds; a published or official bottle is still used.

For a maintained JDK on Intel, `openjdk@25` is a monitored target. Its formula
has no architecture requirement and its macOS `boot-jdk` resource has an
`on_intel` archive, so it builds without a variant. Formulae that depend on
unversioned `openjdk`, such as `epubcheck`, are not helped by it.

### hashcat: Metal assertion during verification

`hashcat` 8.0.0 (homebrew-core
[`e155fe6dda`](https://github.com/Homebrew/homebrew-core/commit/e155fe6dda000e1a3414a40cf4bef7e4fc0df22b))
built, but [`verify` job 121601159425](https://github.com/adriank1410/homebrew-intel/actions/runs/40329905222/job/121601159425)
aborted in the formula test with
"+[MTLLoader sliceIDForDevice:legacyDriverVersion:airntDriverVersion:]:685:
failed assertion `Target device architecture is nil'". Repeating the same recipe
on the same runner image does not change the result.

The hold is the `hashcat` 8.0.0 formula file alone:
`106cea3252302ae8e17386d19f9f025e70d0e21e7210d5d4a33f9a2dec28e797`.

### Expiry and removal

Each hold matches only that exact formula file. Any change to `openjdk.rb` or
`hashcat.rb` picked up by pin maintenance, including a bottle-block update,
expires the hold and the next run builds the root normally. For `openjdk`
no new hold is needed: while upstream keeps the arm64 requirement, the planner
blocks it, and every root that would compile it, before any build starts.
To lift a hold early, delete its entry from `source_build_holds` in
`policy/config.json` (or revert the pull request that added it). Once the
recipe file changes or a matching bottle is published, delete the stale
entry so the policy file does not keep a hash that can no longer occur.

## Incident: 13 November 2026

Evidence: [Sequoia Intel bottles run 43456114064](https://github.com/adriank1410/homebrew-intel/actions/runs/43456114064)
(head `19fdae3`, core pin `f3756358aef6cf4b82302d0efa5c68614b60661e`),
[`archi-steam-farm` job 131991822535](https://github.com/adriank1410/homebrew-intel/actions/runs/43456114064/job/131991822535).

### archi-steam-farm: .NET 11 analyzers reject the 6.3.11.7 source

Homebrew-core moved `dotnet` to 11.0.100 (`2496e00ac`) without changing
`archi-steam-farm.rb`. The published `archi-steam-farm` 6.3.11.7 bottle depends
on `dotnet` 10.0.403, so dependency drift schedules a rebuild. The recipe
publishes with `--framework net#{dotnet.version.major_minor}`, now `net11.0`,
and `dotnet publish ArchiSteamFarm` stops with nine `error CA1307`
diagnostics (`string.IndexOf(char)`, `LastIndexOf(char)` and `EndsWith(char)`
without a `StringComparison`) in `SteamUtilities.cs`, `ArchiWebHandler.cs`,
`CardsFarmer.cs` and `Commands.cs`. ArchiSteamFarm 6.3.x targets .NET 10; the
.NET 11 line is still in V7 pre-releases. Repeating the same pair of recipe
files does not change the result.

The failure needs both files, so the hold is a pair, like the Qt and md4c pair
above: `archi-steam-farm` 6.3.11.7
`1d2fba0e814e9568b49f9f2d9454eca8ed7e15b9526608c6e3019d8303facac4` together with `dotnet` 11.0.100
`1db51a4ec77fdf642aedba497bd7045af1611c1ed3ac1dc738e215f54c4136aa`. The recipe is not patched,
the analyzers are not switched off and `dotnet@10` is not substituted for the
dependency named by core. The published 6.3.11.7 record is not changed and stays
subject to the normal dependency drift checks. The scheduler reports the root as
blocked and continues with its siblings.

Any change to either file, for example a new ASF release or an upstream move to
`dotnet@10`, expires the hold and the next run builds the root normally. After a
successful publication, delete the stale entry.

## Automatic runtime holds

Writing a new `source_build_holds` entry to `main` from CI is too risky: a
misclassified flake could hide a regression until someone noticed the policy
file had changed. Runtime holds are therefore attested only by failure
artifacts, never committed automatically.

The build job classifies a compile failure against a tight allowlist
(CA1307, "The arm64 architecture is required for this software", the hashcat
Metal assertion "Target device architecture is nil", and a static assertion).
If the same log also matches a transient pattern (timeout, cancellation, disk,
TLS, HTTP 5xx, download failure), the failure stays red. The hold pair is the
root formula hash plus at most two drifted dependency hashes; a wider graph is
left unheld.
The arm64 requirement is decided by the root recipe before anything compiles,
so its pair is the root formula hash alone; a bulk homebrew-core edit that
drifts many dependency hashes cannot leave it unheld.

The first classified failure stays red and uploads
`intelbrew-failure-<root>`. The second consecutive matching record on that
exact pair converts the job to a confirmed hold: the step exits 0, no bottle
is uploaded or verified, and the job posts a `::notice` plus a step-summary
entry. Later scheduled runs that see two matching records skip the compile
before it starts. The planner lists automatically held roots in its summary
and continues with eligible siblings, so the rest of the sweep can stay
green. The hold expires when either formula hash changes.

The build step uses `continue-on-error` only so a failed first compile can
still upload its evidence artifact. The job is then failed unless
`held=true`. This is not a blanket success conversion, and it does not weaken
license, signature, or bottle-publish gates.

Setting `HOMEBREW_GITHUB_ACTIONS=1` for CI `brew test` is not a source-build
hold. It matches official Homebrew's GitHub Actions environment so formula
tests take their documented CI path.
CI `brew test` also sets `HOMEBREW_TEST_TIMEOUT_SECS=1200` (20 minutes instead
of Homebrew's 5-minute default) because Intel runners build some Python test
resources, such as `curl-impersonate`'s `curl-cffi` check, from source.

## Existing resource exclusions

`qt`, `qtwebengine` and `qtwebview` retain their existing resource-policy
exclusions. This incident does not change the supported platform or the client
installation policy. Normal source failures on otherwise eligible roots still
fail their jobs, except for the classified runtime holds above.

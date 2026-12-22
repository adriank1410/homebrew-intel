# SPDX-License-Identifier: BSD-2-Clause
"""Opt-in integration checks against a real Intel Homebrew installation."""
import json
import os
import unittest
from pathlib import Path

from intelbrew.core import ROOT, Error, Planner, brew_env, digest, native, run
from intelbrew.ci import BOTTLE_OPTIONS, transient_builds


@unittest.skipUnless(os.environ.get("INTELBREW_NATIVE_TESTS") == "1",
                     "set INTELBREW_NATIVE_TESTS=1 on Intel Sequoia or Tahoe")
class NativeTests(unittest.TestCase):
    def test_tahoe_client_accepts_the_sequoia_intel_bottle_tag(self):
        script = f'''
require "stringio"
MacOS.define_singleton_method(:version) {{ MacOSVersion.new("26.0") }}
$stdin = StringIO.new('{{"mode":"inspect","names":[]}}')
load {json.dumps(str(ROOT / "libexec/native.rb"))}
tahoe = Utils::Bottles.tag
abort "Expected the Tahoe Intel host tag" unless tahoe.to_s == "tahoe"
sequoia = Utils::Bottles.tag(:sequoia)
collector = Utils::Bottles::Collector.new
collector.add(sequoia, checksum: Checksum.new("a" * 64), cellar: :any_skip_relocation)
abort "Sequoia Intel bottle did not match Tahoe Intel" unless collector.tag?(tahoe)
'''
        run(["brew", "ruby", "-e", script], env=brew_env())

    @staticmethod
    def _planner_and_installer(name, macos=None):
        # The planner (native.rb inspect) and Homebrew's own installer, in one
        # process, optionally on a simulated macOS version.
        stub = f'MacOS.define_singleton_method(:version) {{ MacOSVersion.new("{macos}") }}\n' if macos else ""
        script = stub + f'''
require "stringio"; require "json"; require "formula_installer"
$stdout = StringIO.new
$stdin = StringIO.new(JSON.generate({{"mode" => "inspect", "names" => ["{name}"]}}))
load {json.dumps(str(ROOT / "libexec/native.rb"))}
planned = JSON.parse($stdout.string)["{name}"]
$stdout = STDOUT
installer = FormulaInstaller.new(Formulary.factory("{name}"))
installer.send(:fetch_bottle_tab)
installer.send(:determine_bottle_tab_attributes)
puts JSON.generate({{"planned" => planned, "installer" => installer.compute_dependencies.map(&:name),
                    "bottle_os" => installer.instance_variable_get(:@bottle_built_os_version)}})
'''
        return json.loads(run(["brew", "ruby", "-e", script], env=brew_env(ci=True)).strip().splitlines()[-1])

    def assert_planner_matches_installer(self, name, dependency, macos=None):
        result = self._planner_and_installer(name, macos)
        # Precondition: an official bottle built on an older macOS than the host.
        self.assertTrue(result["planned"]["official_bottle"])
        self.assertTrue((result["bottle_os"] or "").startswith("macOS 14"))
        self.assertNotIn(dependency, result["installer"], "Homebrew now resolves this for the bottle OS; the planner must follow")
        # Homebrew drops a `uses_from_macos ..., since:` dependency the host
        # provides even for an older bottle; the plan must not add it either.
        self.assertEqual(dependency in result["planned"]["runtime"], dependency in result["installer"])

    def test_official_older_bottle_since_dependency_matches_homebrew_installer(self):
        # oq: Sonoma Intel bottle, `uses_from_macos "jq", since: :sequoia`.
        self.assert_planner_matches_installer("oq", "jq")

    def test_tahoe_client_since_dependency_matches_homebrew_installer(self):
        # rnv: Sonoma Intel bottle, `uses_from_macos "expat", since: :tahoe`.
        self.assert_planner_matches_installer("rnv", "expat", macos="26.0")

    def test_verified_local_bottle_scope_uses_homebrew_opt_out(self):
        script = ('require "formulary"; require ' + json.dumps(str(ROOT / 'libexec/bottle_only.rb')) + '; '
                  'before = ENV["HOMEBREW_INTERNAL_ALLOW_PACKAGES_FROM_PATHS"]; '
                  'IntelbrewBottleOnly.with_local_bottle do; '
                  'abort "local bottles still forbidden" unless IntelbrewBottleOnly.local_bottle_loading_allowed?; '
                  'end; abort "scope leaked" unless '
                  'ENV["HOMEBREW_INTERNAL_ALLOW_PACKAGES_FROM_PATHS"] == before')
        run(["brew", "ruby", "-e", script], env=brew_env())

    def test_local_bottle_scope_preserves_explicit_deny_and_restores_on_error(self):
        script = ('require ' + json.dumps(str(ROOT / 'libexec/bottle_only.rb')) + '; '
                  'before = ENV["HOMEBREW_INTERNAL_ALLOW_PACKAGES_FROM_PATHS"]; '
                  'with_env(HOMEBREW_FORBID_PACKAGES_FROM_PATHS: "1") do; '
                  'begin; IntelbrewBottleOnly.with_local_bottle { abort "explicit deny bypassed" }; '
                  'abort "expected refusal"; rescue RuntimeError => e; '
                  'raise unless e.message.start_with?("Explicit HOMEBREW_FORBID"); end; end; '
                  'begin; IntelbrewBottleOnly.with_local_bottle { raise "test failure" }; '
                  'rescue RuntimeError => e; raise unless e.message == "test failure"; end; '
                  'abort "scope leaked" unless ENV["HOMEBREW_INTERNAL_ALLOW_PACKAGES_FROM_PATHS"] == before')
        run(["brew", "ruby", "-e", script], env=brew_env())

    def test_ci_bottle_options_are_accepted_by_homebrew(self):
        # Parse the actual CI options without running the packaging operation.
        options = json.dumps([*BOTTLE_OPTIONS, "homebrew/core/simdutf"])
        run(["brew", "ruby", "-e",
             'require "dev-cmd/bottle"; Homebrew::DevCmd::Bottle.new(' + options + ')'],
            env=brew_env())

    def test_source_collection_verifies_real_simdutf_archive(self):
        sources = native({"mode": "sources", "name": "simdutf"})
        self.assertEqual(sources["formula_sha256"], digest(Path(sources["formula_path"])))
        self.assertTrue(sources["resources"])
        for resource in sources["resources"]:
            self.assertEqual(resource["sha256"], digest(Path(resource["path"])))

    def test_ci_metadata_preserves_build_and_test_dependency_roles(self):
        # API metadata splits dual roles into separate edges; local Ruby
        # recipes used in CI keep both tags on one Dependency object.
        item = native({"mode": "inspect", "names": ["wasi-libc"]}, ci=True)["wasi-libc"]
        for name in ("lld", "llvm"):
            self.assertIn(name, item["build"])
            self.assertIn(name, item["test"])
        plan = {"roots": ["wasi-libc"], "nodes": {
            "wasi-libc": {**item, "provider": "build"},
            "llvm": {"provider": "build", "runtime": [], "test": []},
            "lld": {"provider": "build", "runtime": ["llvm"], "test": []},
        }}
        self.assertEqual(transient_builds(plan), set())

    def test_real_installer_source_guard(self):
        self.assertEqual(native({"mode": "guard-test"}), {"guard": "passed"})

    def test_real_coverage_separates_core_and_full_external_tap_names(self):
        result = native({"mode": "coverage"})
        self.assertEqual(set(result), {"core", "external_taps"})
        self.assertEqual(result["core"], sorted(set(result["core"])))
        self.assertEqual(result["external_taps"], sorted(set(result["external_taps"])))
        self.assertTrue(all("/" in name for name in result["external_taps"]))

    def test_build_context_uses_homebrew_package_manager_caches(self):
        result = native({"mode": "build-context"})
        cache = Path(result["homebrew_cache"])
        self.assertEqual(Path(result["go_mod_cache"]), cache / "go_mod_cache")
        self.assertEqual(Path(result["cargo_cache"]), cache / "cargo_cache")

    def test_arch_unsupported_reads_homebrew_arch_requirements(self):
        script = f'''
require "json"; require "stringio"
$stdin = StringIO.new('{{"mode":"inspect","names":[]}}')
load {json.dumps(str(ROOT / "libexec/native.rb"))}
fixture = Struct.new(:requirements)
puts JSON.generate([
  IntelbrewNative.arch_unsupported?(fixture.new([ArchRequirement.new([:arm64])])),
  IntelbrewNative.arch_unsupported?(fixture.new([ArchRequirement.new([:x86_64])])),
  IntelbrewNative.arch_unsupported?(fixture.new([])),
])
'''
        output = run(["brew", "ruby", "-e", script], env=brew_env())
        # The native tests run on Intel, where only the arm64 requirement is unmet.
        self.assertEqual(json.loads(output.splitlines()[-1]), [True, False, False])

    def test_installed_versions_use_homebrew_pkg_version_order(self):
        script = f'''
require "json"; require "stringio"
$stdin = StringIO.new('{{"mode":"inspect","names":[]}}')
load {json.dumps(str(ROOT / "libexec/native.rb"))}
KegFixture = Struct.new(:version)
formula = Struct.new(:installed_kegs).new([
  KegFixture.new(PkgVersion.parse("1.10")),
  KegFixture.new(PkgVersion.parse("1.9"))
])
puts JSON.generate(IntelbrewNative.installed_versions(formula))
'''
        output = run(["brew", "ruby", "-e", script], env=brew_env())
        self.assertEqual(json.loads(output.splitlines()[-1]), ["1.9", "1.10"])

    def test_real_inspect_classifies_vcs_stable_sources_without_fetching(self):
        result = native({"mode": "inspect", "names": ["aom", "archi-steam-farm", "simdutf"]})
        self.assertTrue(all(type(result[name]["vcs_source"]) is bool for name in result))
        self.assertTrue(all(type(result[name]["pinned_git_source"]) is bool for name in result))
        self.assertTrue(all(type(result[name]["pinned_svn_source"]) is bool for name in result))
        self.assertTrue(all(type(result[name]["arch_unsupported"]) is bool for name in result))
        # The planner reads these to compare recipes without their bottle blocks.
        for name, item in result.items():
            self.assertRegex(item["tap_git_head"], r"\A[0-9a-f]{40}\Z")
            self.assertRegex(item["ruby_source_path"], rf"\AFormula/[a-z0-9]+/{name}\.rb\Z")

    def test_real_vcs_roots_are_rejected_before_dependency_inspection(self):
        inspected = native({"mode": "inspect", "names": ["aom", "archi-steam-farm"]})
        for root in ("aom", "archi-steam-farm"):
            if not inspected[root]["vcs_source"] or inspected[root]["official_bottle"] or inspected[root]["pinned_git_source"] or inspected[root]["pinned_svn_source"]:
                continue
            calls = []
            def inspect(names):
                calls.append(list(names))
                return {name: inspected[name] for name in names}
            with self.subTest(root=root), self.assertRaisesRegex(Error, f"VCS source needs review: {root}"):
                Planner(inspect, {}, build=True).make([root])
            self.assertEqual(calls, [[root]])

    def test_homebrew_resource_objects_cover_main_named_and_patch_vcs_sources(self):
        script = f'''
require "json"; require "stringio"; require "resource"
$stdin = StringIO.new('{{"mode":"inspect","names":[]}}')
load {json.dumps(str(ROOT / "libexec/native.rb"))}
def resource(url, using=nil)
  Resource.new("fixture").tap {{ |r| using ? r.url(url, using: using) : r.url(url) }}
end
curl = resource("https://example.invalid/source.tar.gz")
git = resource("https://example.invalid/source.git", :git)
pinned = Resource.new("pinned"); pinned.url("https://example.invalid/source.git", using: :git, revision: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
pinned_svn = Resource.new("pinned_svn"); pinned_svn.url("https://example.invalid/source.svn", using: :svn, revision: "1234")
stable = Struct.new(:resource); patch = Struct.new(:resource)
formula = Struct.new(:stable, :resources, :patchlist)
cases = [
  formula.new(stable.new(curl), [], []),
  formula.new(stable.new(git), [], []),
  formula.new(stable.new(curl), [git], []),
  formula.new(stable.new(curl), [], [patch.new(git)])
]
pins = [formula.new(stable.new(pinned), [], []),
        formula.new(stable.new(curl), [pinned], []),
        formula.new(stable.new(curl), [], [patch.new(pinned)]),
        formula.new(stable.new(pinned), [git], [])]
svn_pins = [formula.new(stable.new(pinned_svn), [], []),
            formula.new(stable.new(curl), [pinned_svn], []),
            formula.new(stable.new(curl), [], [patch.new(pinned_svn)]),
            formula.new(stable.new(pinned_svn), [git], [])]
puts JSON.generate([cases.map {{ |item| IntelbrewNative.vcs_source?(item) }},
                    pins.map {{ |item| IntelbrewNative.pinned_git_source?(item) }},
                    svn_pins.map {{ |item| IntelbrewNative.pinned_svn_source?(item) }}])
'''
        output = run(["brew", "ruby", "-e", script], env=brew_env())
        self.assertEqual(json.loads(output.splitlines()[-1]), [
            [False, True, True, True],
            [True, True, True, False],
            [True, True, True, False]
        ])

    def test_planner_rejects_missing_or_non_boolean_source_strategy_metadata(self):
        current = native({"mode": "inspect", "names": ["simdutf"]})["simdutf"]
        for value in (None, "false"):
            item = dict(current)
            if value is None:
                item.pop("vcs_source")
            else:
                item["vcs_source"] = value
            with self.subTest(value=value), self.assertRaisesRegex(Error, "Invalid source strategy metadata"):
                Planner(lambda names: {"simdutf": item}, {}, build=True).make(["simdutf"])



class InstallConflictSourceTests(unittest.TestCase):
    def test_bottle_install_preserves_foreign_prefix_files(self):
        source = (ROOT / "libexec/native.rb").read_text()
        install = source.split("def bottle_only_install", 1)[1].split("\n  def ", 1)[0]
        self.assertIn("IntelbrewPreservePrefix", install)
        self.assertIn("prefix_link_conflicts", source)
        self.assertNotIn("--overwrite", install)

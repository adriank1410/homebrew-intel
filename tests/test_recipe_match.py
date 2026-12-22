# SPDX-License-Identifier: BSD-2-Clause
"""A change of only the official bottle block must not make a personal bottle stale."""
import copy
import hashlib
import io
import unittest
import urllib.error
from contextlib import redirect_stderr
from unittest.mock import patch

from intelbrew import cli, core
from intelbrew.core import Error, Planner, matching_record, recipe_digest, same_recipe
from helpers import G, meta, record

HEAD = "c" * 40
STANZA = '''  bottle do
    rebuild 1
    sha256 cellar: :any, arm64_tahoe: "{0}"
    sha256               x86_64_linux: "{0}"
  end

'''


def recipe(bottle="1", body='system "make"'):
    stanza = STANZA.format(bottle * 64) if bottle else ""
    return (f'class Dep < Formula\n  url "https://example.invalid/dep-1.0.tar.gz"\n\n{stanza}'
            f'  def install\n    {body}\n  end\nend\n').encode()


def sha(text):
    return hashlib.sha256(text).hexdigest()


class RecipeMatchTests(unittest.TestCase):
    def setUp(self):
        self.files = {}
        self.fetches = []
        for target, value in (("_recipe_digests", {}), ("_recipe_lookup_failure", None),
                              ("_fetch_core_recipe", self.fetch)):
            patcher = patch.object(core, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fetch(self, commit, path):
        self.fetches.append((commit, path))
        value = self.files.get((commit, path))
        if isinstance(value, Exception):
            raise value
        return value

    def publish(self, name, old, new):
        """Put `old` at the record's core commit and `new` at the current one."""
        path = f"Formula/{name[0]}/{name}.rb"
        self.files[(G, path)], self.files[(HEAD, path)] = old, new
        return {"formula_sha256": sha(new), "tap_git_head": HEAD, "ruby_source_path": path}

    def test_digest_ignores_only_the_bottle_block(self):
        self.assertEqual(recipe_digest(recipe("1")), recipe_digest(recipe("2")))
        self.assertEqual(recipe_digest(recipe("1")), recipe_digest(recipe(None)))
        self.assertNotEqual(recipe_digest(recipe("1")), recipe_digest(recipe("1", 'system "ninja"')))
        # A line added directly after or before the block is part of the recipe.
        self.assertNotEqual(recipe_digest(recipe("1")),
                            recipe_digest(recipe("1").replace(b"  def install", b"  deny_network_access!\n\n  def install")))

    def test_digest_refuses_an_ambiguous_bottle_block(self):
        self.assertIsNone(recipe_digest(recipe("1") + STANZA.format("2" * 64).encode()))
        self.assertIsNone(recipe_digest(recipe(None) + b"    bottle do\n    end\n"))
        self.assertIsNone(recipe_digest(recipe(None) + b"  bottle do # note\n    rebuild 1\n  end\n"))

    def test_own_record_survives_a_bottle_only_change(self):
        old = recipe("1")
        item = meta("dep", **self.publish("dep", old, recipe("2")))
        records = {"dep": record("dep", formula_sha256=sha(old))}
        self.assertIs(matching_record(item, records), records["dep"])
        self.assertIsNone(matching_record({**item, "pkg_version": "1.0_1"}, records))
        self.assertIsNone(matching_record({**item, "version_scheme": 1}, records))

    def test_real_recipe_change_still_differs(self):
        old = recipe("1")
        item = meta("dep", **self.publish("dep", old, recipe("2", 'system "ninja"')))
        self.assertIsNone(matching_record(item, {"dep": record("dep", formula_sha256=sha(old))}))

    def test_a_file_with_another_hash_proves_nothing(self):
        old = recipe("1")
        item = meta("dep", **self.publish("dep", old, recipe("2")))
        path = item["ruby_source_path"]
        for commit in (G, HEAD):
            with self.subTest(commit=commit), patch.object(core, "_recipe_digests", {}), \
                 patch.dict(self.files, {(commit, path): recipe("3")}):
                self.assertFalse(same_recipe(item, sha(old), G))
        with patch.object(core, "_recipe_digests", {}), patch.dict(self.files, {(G, path): None}):
            self.assertFalse(same_recipe(item, sha(old), G))

    def test_unusable_metadata_is_never_fetched(self):
        old = recipe("1")
        good = meta("dep", **self.publish("dep", old, recipe("2")))
        for extra in ({"tap_git_head": None}, {"tap_git_head": "HEAD"}, {"ruby_source_path": None},
                      {"ruby_source_path": "Formula/d/other.rb"}, {"ruby_source_path": "../dep.rb"}):
            with self.subTest(extra=extra):
                self.assertFalse(same_recipe({**good, **extra}, sha(old), G))
        self.assertEqual(self.fetches, [])

    def test_each_recipe_is_fetched_once(self):
        old = recipe("1")
        item = meta("dep", **self.publish("dep", old, recipe("2")))
        for _ in range(3):
            self.assertTrue(same_recipe(item, sha(old), G))
        self.assertEqual(len(self.fetches), 2)

    def plan(self, old, new, **options):
        nodes = {"tool": meta(runtime=["dep"], build=["cmake"]),
                 "dep": meta("dep", official=True, **self.publish("dep", old, new)),
                 "cmake": meta("cmake", official=True)}
        records = {"tool": record(runtime_dependencies=[
            {"name": "dep", "pkg_version": "1.0", "formula_sha256": sha(old)}])}
        inspect = lambda names: {name: copy.deepcopy(nodes[name]) for name in names}
        return Planner(inspect, records, **options).make(["tool"])

    def test_planner_keeps_a_bottle_whose_dependency_changed_only_its_bottle_block(self):
        for options in ({}, {"allow_drift_as_missing": True}, {"build": True}):
            with self.subTest(options=options):
                plan = self.plan(recipe("1"), recipe("2"), **options)
                self.assertEqual(plan["nodes"]["tool"]["provider"], "personal")

    def test_planner_still_rejects_a_changed_dependency_recipe(self):
        changed = recipe("2", 'system "ninja"')
        with self.assertRaisesRegex(Error, "dependency drift: tool -> dep"):
            self.plan(recipe("1"), changed)
        self.assertEqual(self.plan(recipe("1"), changed, build=True)["nodes"]["tool"]["provider"], "build")

    def test_installed_and_official_formulae_need_no_lookup(self):
        old = recipe("1")
        source = self.publish("dep", old, recipe("2"))
        records = {"dep": record("dep", formula_sha256=sha(old))}
        for extra in ({"official": True}, {"installed": True}):
            item = meta("dep", **extra, **source)
            Planner(lambda names: {"dep": copy.deepcopy(item)}, records).make(["dep"])
        self.assertEqual(self.fetches, [])

    def test_missing_provider_reason_follows_the_same_rule(self):
        old = recipe("1")
        records = {"dep": record("dep", formula_sha256=sha(old))}
        for new, reason in ((recipe("2"), "runtime_dependency_drift"),
                            (recipe("2", 'system "ninja"'), "recipe_differs")):
            item = {**meta("dep", **self.publish("dep", old, new)), "provider": "missing"}
            with self.subTest(reason=reason):
                details = cli.missing_provider_details({"order": ["dep"], "nodes": {"dep": item}}, records)
                self.assertEqual(details[0]["reason"], reason)

    def test_unreachable_github_stops_ci_but_not_the_client(self):
        def unreachable(commit, path):
            self.fetches.append((commit, path))
            raise core.RecipeUnavailable("Cannot read official recipe")

        with patch.object(core, "_fetch_core_recipe", unreachable):
            with patch.object(core, "_recipe_lookup_failure", None), \
                 self.assertRaisesRegex(Error, "Cannot read official recipe"):
                self.plan(recipe("1"), recipe("2"), build=True)
            self.fetches.clear()
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                for _ in range(3):
                    plan = self.plan(recipe("1"), recipe("2"), allow_drift_as_missing=True)
                    self.assertEqual(plan["nodes"]["tool"]["provider"], "missing")
            self.assertEqual(stderr.getvalue().count("Warning:"), 1)
            self.assertEqual(len(self.fetches), 1)


class RecipeFetchTests(unittest.TestCase):
    def fetch(self, *effects):
        with patch.object(core.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = effects
            try:
                return core._fetch_core_recipe(HEAD, "Formula/o/openssl@4.rb")
            finally:
                self.calls = opener.return_value.open.call_args_list

    @staticmethod
    def http(code):
        return urllib.error.HTTPError("https://example.invalid", code, "error", {}, io.BytesIO())

    def test_reads_the_exact_commit_and_retries_transient_errors(self):
        self.assertEqual(self.fetch(self.http(503), io.BytesIO(b"text")), b"text")
        self.assertEqual(self.calls[0].args[0],
                         f"https://raw.githubusercontent.com/Homebrew/homebrew-core/{HEAD}/Formula/o/openssl%404.rb")

    def test_missing_file_is_an_answer_and_other_failures_are_not(self):
        self.assertIsNone(self.fetch(self.http(404)))
        for effects in ([self.http(403)], [self.http(503)] * 3, [urllib.error.URLError(TimeoutError())] * 3):
            with self.subTest(effects=effects), self.assertRaises(core.RecipeUnavailable):
                self.fetch(*effects)


if __name__ == "__main__":
    unittest.main()

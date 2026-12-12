import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from intelbrew.ci import Error, _build_dependencies, _hide_undeclared_kegs


def node(runtime=(), build=(), **extra):
    return {"runtime": list(runtime), "build": list(build), "test": [],
            "dependencies": sorted(set(runtime) | set(build)), **extra}


# Mirrors run 48887074966: gettext was built for glib before python@3.15.
PLAN = {
    "order": ["pkgconf", "libunistring", "gettext", "xz", "lz4", "zstd", "sqlite", "readline", "python@3.15", "glib", "netpbm"],
    "nodes": {
        "pkgconf": node(), "libunistring": node(), "gettext": node(runtime=["libunistring"]),
        "xz": node(), "lz4": node(), "zstd": node(runtime=["lz4", "xz"]), "readline": node(),
        "sqlite": node(runtime=["readline"]),
        "python@3.15": node(runtime=["sqlite", "xz", "zstd"], build=["pkgconf"]),
        "glib": node(runtime=["gettext"], build=["pkgconf", "python@3.15"]),
        "netpbm": node(runtime=["libpng"], pinned_svn_source=True),
        "libpng": node(),
    },
}


class KegIsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.prefix = Path(self.tmp.name)
        self.records = self.prefix / "var/homebrew/linked"
        self.records.mkdir(parents=True)
        patcher = patch("intelbrew.ci.BREW_PREFIX", self.prefix)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []
        self.refuse = set()

    def link(self, *names):
        for name in names:
            os.symlink(f"../../../Cellar/{name}/1", self.records / name)

    def linked(self):
        return sorted(entry.name for entry in self.records.iterdir())

    def fake_run(self, args, **_kwargs):
        """Behave like brew link/unlink: a refused keg fails the whole call and changes nothing for it."""
        self.calls.append(args)
        verb, names = args[1], args[2:]
        for name in names:
            if (verb, name) in self.refuse:
                raise Error(f"brew failed (1): {verb} {name}")
        for name in names:
            record = self.records / name
            if verb == "unlink" and record.is_symlink():
                record.unlink()
            elif verb == "link" and not record.is_symlink():
                self.link(name)
        return ""

    @contextmanager
    def brew(self):
        with patch("intelbrew.ci.run", side_effect=self.fake_run):
            yield

    def test_build_dependencies_follow_runtime_closures_of_declared_dependencies(self):
        self.assertEqual(_build_dependencies("python@3.15", PLAN["nodes"]),
                         {"pkgconf", "sqlite", "readline", "xz", "zstd", "lz4"})
        self.assertEqual(_build_dependencies("glib", PLAN["nodes"]),
                         {"gettext", "libunistring", "pkgconf", "python@3.15", "sqlite", "readline", "xz", "zstd", "lz4"})

    def test_a_pinned_subversion_source_keeps_subversion_linked(self):
        self.assertEqual(_build_dependencies("netpbm", PLAN["nodes"]), {"libpng", "subversion"})
        self.link("subversion", "apr", "libpng", "gettext")
        with self.brew(), _hide_undeclared_kegs("netpbm", PLAN, {}) as hidden:
            self.assertEqual(hidden, ["apr", "gettext"])
            self.assertEqual(self.linked(), ["libpng", "subversion"])

    def test_undeclared_kegs_are_unlinked_in_one_call_during_the_build_and_relinked_after(self):
        self.link("pkgconf", "libunistring", "gettext", "xz", "lz4", "zstd", "sqlite", "readline")
        with self.brew(), _hide_undeclared_kegs("python@3.15", PLAN, {}) as hidden:
            self.assertEqual(hidden, ["gettext", "libunistring"])
            self.assertEqual(self.calls, [["brew", "unlink", "gettext", "libunistring"]])
            self.assertNotIn("gettext", self.linked())
        self.assertEqual(self.calls[1:], [["brew", "link", "gettext", "libunistring"]])
        self.assertIn("gettext", self.linked())

    def test_bootstrap_kegs_outside_the_plan_are_hidden_too(self):
        # subversion and apr were installed by the svn bootstrap, not by the plan.
        self.link("subversion", "apr", "xz")
        with self.brew(), _hide_undeclared_kegs("python@3.15", PLAN, {}) as hidden:
            self.assertEqual(hidden, ["apr", "subversion"])

    def test_keg_only_formulae_are_left_alone(self):
        # gettext is installed but not linked, as a keg-only formula would be.
        self.link("libunistring")
        with self.brew(), _hide_undeclared_kegs("python@3.15", PLAN, {}) as hidden:
            self.assertEqual(hidden, ["libunistring"])
        self.assertNotIn("gettext", [name for call in self.calls for name in call[2:]])

    def test_a_build_with_everything_declared_runs_no_brew_command(self):
        self.link("pkgconf", "libunistring", "gettext", "xz", "lz4", "zstd", "sqlite", "readline", "python@3.15")
        with self.brew(), _hide_undeclared_kegs("glib", PLAN, {}) as hidden:
            self.assertEqual(hidden, [])
        self.assertEqual(self.calls, [])

    def test_kegs_are_relinked_when_the_build_fails(self):
        self.link("gettext")
        with self.brew(), self.assertRaisesRegex(Error, "make failed"):
            with _hide_undeclared_kegs("python@3.15", PLAN, {}):
                raise Error("make failed")
        self.assertEqual(self.calls[-1], ["brew", "link", "gettext"])
        self.assertEqual(self.linked(), ["gettext"])

    def test_a_failed_batch_falls_back_to_one_call_per_keg(self):
        self.link("gettext", "libunistring")
        self.refuse = {("link", "gettext")}
        with self.brew(), self.assertRaisesRegex(Error, "Cannot relink kegs hidden while building python@3.15: gettext"):
            with _hide_undeclared_kegs("python@3.15", PLAN, {}):
                pass
        self.assertEqual(self.calls, [["brew", "unlink", "gettext", "libunistring"],
                                      ["brew", "link", "gettext", "libunistring"],
                                      ["brew", "link", "gettext"], ["brew", "link", "libunistring"]])
        self.assertEqual(self.linked(), ["libunistring"])

    def test_a_failed_relink_does_not_mask_the_build_error(self):
        self.link("gettext")
        self.refuse = {("link", "gettext")}
        with self.brew(), self.assertRaisesRegex(Error, "make failed"):
            with _hide_undeclared_kegs("python@3.15", PLAN, {}):
                raise Error("make failed")

    def test_a_failed_unlink_stops_before_the_build_and_relinks_the_rest(self):
        self.link("gettext", "libunistring")
        self.refuse = {("unlink", "gettext")}
        with self.brew(), self.assertRaisesRegex(Error, "Cannot unlink kegs undeclared by python@3.15: gettext"):
            with _hide_undeclared_kegs("python@3.15", PLAN, {}):
                self.fail("the build must not start")
        self.assertEqual(self.calls[-1], ["brew", "link", "libunistring"])
        self.assertEqual(self.linked(), ["gettext", "libunistring"])


class BuildWrapsInstallTest(unittest.TestCase):
    def test_build_runs_brew_install_inside_the_keg_isolation(self):
        import json
        from helpers import meta
        from intelbrew.core import ROOT
        from intelbrew.ci import build
        events = []
        env = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64", "INTELBREW_CORE_COMMIT": "a" * 40, "GITHUB_SHA": "b" * 40,
            "GITHUB_RUN_ID": "123",
        }
        metadata = {"gettext": meta("gettext", official=True), "jq": meta("jq", build=["gettext"])}

        def fake_native(request, **_kwargs):
            if request.get("mode") == "inspect":
                return {name: metadata[name] for name in request["names"]}
            return {}

        def fake_read_json(path):
            if Path(path) == ROOT / "policy/targets.json":
                return {"formulae": ["jq"]}
            return json.loads(Path(path).read_text())

        @contextmanager
        def fake_hide(name, plan, _env):
            events.append(("hide", name, plan["order"]))
            try:
                yield []
            finally:
                events.append(("restore", name))

        def fake_run(args, **_kwargs):
            if args[:2] == ["brew", "install"]:
                events.append(("install", args[-1]))
                raise Error("stop after the install")
            return ""

        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {**env, "RUNNER_TEMP": d}, clear=True), \
             patch("intelbrew.ci.sync_registry", return_value="c" * 40), \
             patch("intelbrew.ci.registry", return_value={}), \
             patch("intelbrew.ci.read_json", side_effect=fake_read_json), \
             patch("intelbrew.ci.install_binary"), \
             patch("intelbrew.ci._prepare_source_sets",
                   side_effect=lambda names, work, **_: ({n: Path(work) / f"{n}-cache" for n in names}, {n: {} for n in names})), \
             patch("intelbrew.ci._prefetch_build_inputs"), \
             patch("intelbrew.ci._maybe_convert_repeatable_hold"), \
             patch("intelbrew.ci._hide_undeclared_kegs", side_effect=fake_hide), \
             patch("intelbrew.ci.native", side_effect=fake_native), \
             patch("intelbrew.ci.run", side_effect=fake_run):
            with self.assertRaisesRegex(Error, "stop after the install"):
                build("jq", Path(d) / "candidate")
        self.assertEqual(events, [("hide", "jq", ["gettext", "jq"]), ("install", "homebrew/core/jq"), ("restore", "jq")])

if __name__ == "__main__":
    unittest.main()

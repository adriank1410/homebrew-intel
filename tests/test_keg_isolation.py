import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from intelbrew.ci import Error, _build_dependencies, _hide_undeclared_kegs


def node(runtime=(), build=()):
    return {"runtime": list(runtime), "build": list(build), "test": [],
            "dependencies": sorted(set(runtime) | set(build))}


# Mirrors run 48887074966: gettext was built for glib before python@3.15.
PLAN = {
    "order": ["pkgconf", "libunistring", "gettext", "xz", "lz4", "zstd", "sqlite", "readline", "python@3.15", "glib"],
    "nodes": {
        "pkgconf": node(), "libunistring": node(), "gettext": node(runtime=["libunistring"]),
        "xz": node(), "lz4": node(), "zstd": node(runtime=["lz4", "xz"]), "readline": node(),
        "sqlite": node(runtime=["readline"]),
        "python@3.15": node(runtime=["sqlite", "xz", "zstd"], build=["pkgconf"]),
        "glib": node(runtime=["gettext"], build=["pkgconf", "python@3.15"]),
    },
}


class KegIsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prefix = Path(self.tmp.name)
        (self.prefix / "var/homebrew/linked").mkdir(parents=True)
        patcher = patch("intelbrew.ci.BREW_PREFIX", self.prefix)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def link(self, *names):
        for name in names:
            os.symlink(f"../../../Cellar/{name}/1", self.prefix / "var/homebrew/linked" / name)

    def test_build_dependencies_follow_runtime_closures_of_declared_dependencies(self):
        self.assertEqual(_build_dependencies("python@3.15", PLAN["nodes"]),
                         {"pkgconf", "sqlite", "readline", "xz", "zstd", "lz4"})
        self.assertEqual(_build_dependencies("glib", PLAN["nodes"]),
                         {"gettext", "libunistring", "pkgconf", "python@3.15", "sqlite", "readline", "xz", "zstd", "lz4"})

    def test_undeclared_earlier_kegs_are_unlinked_during_the_build_and_relinked_after(self):
        self.link("pkgconf", "libunistring", "gettext", "xz", "lz4", "zstd", "sqlite", "readline")
        with patch("intelbrew.ci.run") as run:
            with _hide_undeclared_kegs("python@3.15", PLAN, {}) as hidden:
                self.assertEqual(hidden, ["libunistring", "gettext"])
                self.assertEqual([c.args[0] for c in run.call_args_list],
                                 [["brew", "unlink", "libunistring"], ["brew", "unlink", "gettext"]])
            self.assertEqual([c.args[0] for c in run.call_args_list[2:]],
                             [["brew", "link", "libunistring"], ["brew", "link", "gettext"]])

    def test_keg_only_and_later_packages_are_left_alone(self):
        # gettext is not linked (as for a keg-only formula); glib comes later in the order.
        self.link("libunistring", "glib")
        with patch("intelbrew.ci.run") as run:
            with _hide_undeclared_kegs("python@3.15", PLAN, {}) as hidden:
                self.assertEqual(hidden, ["libunistring"])
        self.assertNotIn(["brew", "link", "gettext"], [c.args[0] for c in run.call_args_list])

    def test_a_build_with_everything_declared_runs_no_brew_command(self):
        self.link("pkgconf", "libunistring", "gettext", "xz", "lz4", "zstd", "sqlite", "readline", "python@3.15")
        with patch("intelbrew.ci.run") as run:
            with _hide_undeclared_kegs("glib", PLAN, {}) as hidden:
                self.assertEqual(hidden, [])
        run.assert_not_called()

    def test_kegs_are_relinked_when_the_build_fails(self):
        self.link("gettext")
        with patch("intelbrew.ci.run") as run:
            with self.assertRaisesRegex(Error, "make failed"):
                with _hide_undeclared_kegs("python@3.15", PLAN, {}):
                    raise Error("make failed")
        self.assertEqual(run.call_args_list[-1].args[0], ["brew", "link", "gettext"])

    def test_a_failed_relink_fails_a_successful_build(self):
        self.link("gettext")
        def fake_run(args, **_kwargs):
            if args[1] == "link":
                raise Error("brew failed (1): conflict")
            return ""
        with patch("intelbrew.ci.run", side_effect=fake_run):
            with self.assertRaisesRegex(Error, "Cannot relink kegs hidden while building python@3.15: gettext"):
                with _hide_undeclared_kegs("python@3.15", PLAN, {}):
                    pass

    def test_a_failed_relink_does_not_mask_the_build_error(self):
        self.link("gettext")
        def fake_run(args, **_kwargs):
            if args[1] == "link":
                raise Error("brew failed (1): conflict")
            return ""
        with patch("intelbrew.ci.run", side_effect=fake_run):
            with self.assertRaisesRegex(Error, "make failed"):
                with _hide_undeclared_kegs("python@3.15", PLAN, {}):
                    raise Error("make failed")

    def test_only_kegs_actually_unlinked_are_relinked(self):
        self.link("libunistring", "gettext")
        def fake_run(args, **_kwargs):
            if args == ["brew", "unlink", "gettext"]:
                raise Error("brew failed (1): unlink")
            return ""
        with patch("intelbrew.ci.run", side_effect=fake_run) as run:
            with self.assertRaisesRegex(Error, "unlink"):
                with _hide_undeclared_kegs("python@3.15", PLAN, {}):
                    self.fail("the build must not start")
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [["brew", "unlink", "libunistring"], ["brew", "unlink", "gettext"], ["brew", "link", "libunistring"]])


if __name__ == "__main__":
    unittest.main()

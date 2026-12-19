#!/usr/bin/python3
# SPDX-License-Identifier: BSD-2-Clause
"""Move known conflicting tool links on ephemeral GitHub Intel runners."""
import os
import pwd
import sys
from pathlib import Path


class Error(RuntimeError):
    pass


def require_ci_runner():
    expected = {
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "macOS",
        "RUNNER_ARCH": "X64",
    }
    if any(os.environ.get(key) != value for key, value in expected.items()):
        raise Error("Refusing link quarantine outside GitHub-hosted macOS Intel")


def quarantine_links(bin_dir, backup_dir, *, framework_root=Path(
        "/Library/Frameworks/Python.framework"), runner_home=None):
    bin_dir = Path(bin_dir)
    backup_dir = Path(backup_dir)
    framework_root = Path(os.path.abspath(str(framework_root)))
    if runner_home is None:
        runner_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    runner_dotnet = Path(os.path.abspath(str(Path(runner_home) / ".dotnet/dotnet")))
    if backup_dir.is_symlink() or not backup_dir.is_dir():
        raise Error("Invalid runner backup directory")
    destination = backup_dir / "runner-links"
    if destination.is_symlink():
        raise Error("Invalid runner link backup directory")

    candidates = []
    for entry in sorted(bin_dir.iterdir(), key=lambda item: item.name):
        if not entry.is_symlink():
            continue
        raw_target = os.readlink(entry)
        target = Path(raw_target)
        if not target.is_absolute():
            target = bin_dir / target
        target = Path(os.path.abspath(str(target)))
        is_framework_python = False
        try:
            parts = target.relative_to(framework_root).parts
            is_framework_python = (
                len(parts) == 4 and parts[0] == "Versions" and parts[2] == "bin")
        except ValueError:
            pass
        if is_framework_python or (entry.name == "dotnet" and target == runner_dotnet):
            candidates.append(entry)

    for entry in candidates:
        target = destination / entry.name
        if target.exists() or target.is_symlink():
            raise Error(f"Runner link backup destination exists: {entry.name}")
    if candidates:
        destination.mkdir()
        for entry in candidates:
            os.rename(entry, destination / entry.name)
    return [entry.name for entry in candidates]


def quarantine_opt_links(lib_dir, backup_dir, *, opt_root=Path("/usr/local/opt")):
    """Move links in the prefix's lib that point through Homebrew's opt directory.

    Homebrew links keg files into lib through the Cellar, never through opt, so
    such a link was made outside Homebrew. The macOS Intel runner images make
    two for the preinstalled tcl-tk@8 (actions/runner-images#11074:
    libtcl8.6.dylib and libtk8.6.dylib). They outlive the keg unlinking in
    prepare-runner.sh, and once tcl-tk@8 is installed again `brew link` stops on
    them as conflicts (Sequoia Intel bottles run 50404533504).
    """
    lib_dir = Path(lib_dir)
    backup_dir = Path(backup_dir)
    opt_root = Path(os.path.abspath(str(opt_root)))
    if backup_dir.is_symlink() or not backup_dir.is_dir():
        raise Error("Invalid runner backup directory")
    destination = backup_dir / "runner-lib-links"
    if destination.is_symlink():
        raise Error("Invalid runner lib link backup directory")
    if lib_dir.is_symlink() or not lib_dir.is_dir():
        return []

    candidates = []
    for entry in sorted(lib_dir.iterdir(), key=lambda item: item.name):
        if not entry.is_symlink():
            continue
        target = Path(os.readlink(entry))
        if not target.is_absolute():
            target = lib_dir / target
        target = Path(os.path.abspath(str(target)))
        try:
            parts = target.relative_to(opt_root).parts
        except ValueError:
            continue
        if len(parts) >= 2:
            candidates.append(entry)

    for entry in candidates:
        target = destination / entry.name
        if target.exists() or target.is_symlink():
            raise Error(f"Runner lib link backup destination exists: {entry.name}")
    if candidates:
        destination.mkdir(exist_ok=True)
        for entry in candidates:
            os.rename(entry, destination / entry.name)
    return [entry.name for entry in candidates]


def main():
    try:
        require_ci_runner()
        if len(sys.argv) != 2:
            raise Error("Expected runner backup directory")
        moved = quarantine_links(Path("/usr/local/bin"), Path(sys.argv[1]))
        print("Runner tool links retained: " + (", ".join(moved) if moved else "none"))
        moved = quarantine_opt_links(Path("/usr/local/lib"), Path(sys.argv[1]))
        print("Runner lib links retained: " + (", ".join(moved) if moved else "none"))
        return 0
    except (Error, OSError, KeyError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

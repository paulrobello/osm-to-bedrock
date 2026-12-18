#!/usr/bin/env python3
"""Classify the working directory's packaged crate against crates.io.

The release workflow publishes only a version crates.io does not hold yet.
A checkout that had moved on without a version bump used to skip that
publish and still report success, while the GitHub release was rebuilt from
the newer source: the binaries and crates.io disagreed at one version. This
gate packages the crate, fetches the crate of the same version from
crates.io, and compares the files.

  NEW        the version is not on crates.io; the release publishes it
  IDENTICAL  the published crate matches; the release skips the publish
  STALE      the version is on crates.io but the package differs; bump first

Exit status: 0 for NEW and IDENTICAL, 1 for STALE, 2 when cargo or the
network failed (a failed probe is never NEW). With GITHUB_OUTPUT set, the
class is appended to that file as `state=<class>`.

Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import difflib
import http.client
import io
import json
import os
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

# Cargo writes these into every package; they describe the packaging, not the crate.
IGNORED_FILES = frozenset({"Cargo.lock", "Cargo.toml.orig", ".cargo_vcs_info.json"})
CRATE_URL = "https://static.crates.io/crates/{name}/{name}-{version}.crate"
USER_AGENT = "osm-to-bedrock-check-published-crate"
DOWNLOAD_TIMEOUT_SECONDS = 60
MANIFEST_DIFF_LINES = 40

NEW = "NEW"
IDENTICAL = "IDENTICAL"
STALE = "STALE"


class ToolFailure(RuntimeError):
    """A cargo or network failure that says nothing about the crate."""


def run_cargo(args: list) -> str:
    """Run cargo in the working directory and return its stdout."""
    try:
        result = subprocess.run(["cargo", *args], capture_output=True, encoding="utf-8")
    except FileNotFoundError as error:
        raise ToolFailure("cargo not found on PATH") from error
    if result.returncode != 0:
        lines = (result.stdout + result.stderr).strip().splitlines()
        tail = "\n".join(lines[-15:])
        raise ToolFailure(f"`cargo {' '.join(args)}` exited {result.returncode}:\n{tail}")
    return result.stdout


def package_crate(allow_dirty: bool) -> tuple:
    """(name, version, path of the .crate) for the package just written by cargo.

    --no-verify skips the build: the comparison reads the package, and
    `cargo publish` verifies the crate it uploads.
    """
    metadata = json.loads(run_cargo(["metadata", "--no-deps", "--format-version", "1"]))
    packages = metadata["packages"]
    if len(packages) != 1:
        raise ToolFailure(f"expected one package in the working directory, found {len(packages)}")
    name = packages[0]["name"]
    version = packages[0]["version"]
    args = ["package", "--no-verify"]
    if allow_dirty:
        args.append("--allow-dirty")
    run_cargo(args)
    crate = Path(metadata["target_directory"]) / "package" / f"{name}-{version}.crate"
    if not crate.is_file():
        raise ToolFailure(f"cargo package wrote no {crate}")
    return name, version, crate


def crate_files(data: bytes) -> dict:
    """Relative path -> content for every file in a .crate tarball."""
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            # Every member sits under one <name>-<version>/ root.
            parts = member.name.split("/", 1)
            if len(parts) == 2 and parts[1] not in IGNORED_FILES:
                stream = tar.extractfile(member)
                assert stream is not None  # every isfile() member carries a stream
                files[parts[1]] = stream.read()
    return files


def download(url: str) -> Optional[bytes]:
    """The body at url, or None when it answers 404."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise ToolFailure(f"crates.io answered HTTP {error.code} for {url}") from error
    # URLError, refused connections and socket timeouts are all OSError subclasses.
    except (OSError, http.client.HTTPException) as error:
        raise ToolFailure(f"could not download {url}: {error}") from error


def table_header(lines: list, index: int) -> str:
    """The nearest table header at or above lines[index]."""
    for candidate in range(index, -1, -1):
        if lines[candidate].startswith("["):
            return lines[candidate]
    return ""


def manifest_changes(published: bytes, packaged: bytes) -> list:
    """Changed manifest lines under their table header: `-` published, `+` packaged.

    Cargo writes each dependency as its own `[dependencies.<name>]` table with
    the version on the next line, so a bare changed line would not name the
    dependency it moved.
    """
    before = published.decode("utf-8", errors="replace").splitlines()
    after = packaged.decode("utf-8", errors="replace").splitlines()
    changes = []
    section = ""
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        for sign, lines, start, stop in (("-", before, i1, i2), ("+", after, j1, j2)):
            for index in range(start, stop):
                header = table_header(lines, index)
                if header != section:
                    changes.append(header)
                    section = header
                changes.append(f"{sign} {lines[index]}")
    return changes


def report_differences(packaged: dict, published: dict) -> list:
    """Report lines for a STALE crate: every differing path, how it differs, and the manifest changes."""
    lines = []
    for path in sorted(packaged.keys() | published.keys()):
        if path in packaged and path not in published:
            lines.append(f"  {path} (only in this checkout)")
        elif path in published and path not in packaged:
            lines.append(f"  {path} (only in the published crate)")
        elif packaged[path] != published[path]:
            lines.append(f"  {path} (content differs)")
            if path == "Cargo.toml":
                changes = manifest_changes(published[path], packaged[path])
                if len(changes) > MANIFEST_DIFF_LINES:
                    changes = changes[:MANIFEST_DIFF_LINES] + [f"    ... {len(changes) - MANIFEST_DIFF_LINES} more"]
                lines.extend(f"    {change}" for change in changes)
    return lines


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="let cargo package a tree with uncommitted changes (for local runs)",
    )
    args = parser.parse_args(argv)

    try:
        name, version, crate = package_crate(args.allow_dirty)
        published_crate = download(CRATE_URL.format(name=name, version=version))
        packaged = crate_files(crate.read_bytes())
        if published_crate is None:
            state = NEW
            print(f"{name} {version}: NEW (not on crates.io; the release will publish it)")
        else:
            differing = report_differences(packaged, crate_files(published_crate))
            if not differing:
                state = IDENTICAL
                print(f"{name} {version}: IDENTICAL to the crate on crates.io")
            else:
                state = STALE
                print(
                    f"{name} {version}: STALE (on crates.io, but this checkout packages "
                    "different files); bump the version before releasing:"
                )
                print("\n".join(differing))
    except (ToolFailure, OSError, tarfile.TarError, ValueError) as failure:
        print(f"error: {failure}", file=sys.stderr)
        return 2

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"state={state}\n")
    return 1 if state == STALE else 0


if __name__ == "__main__":
    sys.exit(main())

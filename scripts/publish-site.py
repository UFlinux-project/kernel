#!/usr/bin/env python3
"""Verify and forward immutable APKv3 kernel release assets."""
import argparse
import shutil
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from nvdriver import PACKAGES

PROJECT = Path(__file__).resolve().parents[1]
TARGETS = json.loads((PROJECT / "targets.json").read_text())
PUBLIC_KEY = "uflinux-2026.ec384.pub"
def check_release(release):
    """Check the release's files against the checksums published with them.

    The manifest names everything the release carries, which is also what says the
    download is complete: a site missing a flavour would be a smaller site rather
    than an error, and an installed system that stops seeing a kernel it can boot is
    worse than a slow job. Only the packages are downloaded, so only they are asked
    for; the manifest is checked for whatever was fetched.
    """
    listed = {}
    for line in (release / "SHA256SUMS").read_text().splitlines():
        digest, _, name = line.partition("  ")
        name = name.strip()
        if not name or Path(name).name != name or name in listed or len(digest) != 64:
            raise ValueError("Invalid kernel release manifest entry")
        listed[name] = digest
    for name, digest in listed.items():
        path = release / name
        if not path.is_file():
            continue
        if hashlib.file_digest(path.open("rb"), "sha256").hexdigest() != digest:
            raise SystemExit(f"{name}: digest differs from the release manifest")
    for name in listed:
        if name.endswith(".apk") and not (release / name).is_file():
            raise SystemExit(f"{name}: the release publishes it, the download lacks it")
    return listed


def packages_by_arch(release):
    """Group the release's packages by the architecture apk names them."""
    groups = {}
    for target in TARGETS:
        prefix = f"linux-uflinux-{target}-"
        kernels = [path for path in release.glob(f"{prefix}[0-9]*.apk")
                   if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*(?:_rc[0-9]+)?-r[0-9]+\.apk",
                                   path.name.removeprefix(prefix))]
        modules = list(release.glob(f"{prefix}modules-[0-9]*.apk"))
        if target == "nvdriver" and not kernels and not modules:
            continue
        if len(kernels) != 1 or len(modules) != 1 or modules[0].name != (
                f"{prefix}modules-" + kernels[0].name.removeprefix(prefix)):
            raise SystemExit(f"{target}: missing or mismatched kernel release package pair")
    for path in sorted(release.glob("linux-uflinux-*.apk")):
        # Every package a target publishes starts with the target's name, including
        # the driver package, which is versioned by the driver rather than by the
        # kernel. No target name is a prefix of another, so the match is exact.
        target = max((name for name in TARGETS if path.name.startswith(f"linux-uflinux-{name}-")),
                     key=len, default=None)
        if target is None:
            raise SystemExit(f"{path.name}: names no configured kernel target")
        groups.setdefault(TARGETS[target]["apk"], []).append(path)
    stack = {name: list(release.glob(f"{name}-[0-9]*.apk")) for name in PACKAGES}
    if any(stack.values()):
        if (not all(len(paths) == 1 for paths in stack.values())
                or len({paths[0].name.removeprefix(name + "-") for name, paths in stack.items()}) != 1
                or not list(release.glob("linux-uflinux-nvdriver-[0-9]*.apk"))):
            raise SystemExit("Incomplete or mismatched NVDRIVER runtime package set")
        groups["x86_64"].extend(stack[name][0] for name in PACKAGES if not name.startswith("linux-"))
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path,
                        help="Directory holding one kernel release's files")
    parser.add_argument("--tag", required=True, help="The release's tag, as published")
    parser.add_argument("--out", required=True, type=Path, help="Site root to write")
    parser.add_argument("--apk", default="apk",
                        help="apk-tools 3 binary used for verification; the release's "
                             "apk-zstd-x86_64 is the one the workflow passes, since a "
                             "runner has no apk and Alpine's own cannot read Zstandard")
    args = parser.parse_args()
    release, out = args.release.resolve(), args.out.resolve()
    listed = check_release(release)
    if not {PUBLIC_KEY, "input-fingerprint.txt"} <= listed.keys():
        raise ValueError("Incomplete kernel release manifest")
    for path in release.glob("*.apk"):
        if path.name not in listed:
            raise SystemExit(f"{path.name}: APK missing from the release checksum list")
    public = release / PUBLIC_KEY
    # The index is built with an architecture directory as the working directory, so a
    # tool given as a relative path would no longer be found by then.
    apk = str(Path(args.apk).absolute()) if "/" in args.apk else args.apk
    total = 0
    if public.read_bytes() != (PROJECT / PUBLIC_KEY).read_bytes():
        raise ValueError("Unexpected release key")
    with tempfile.TemporaryDirectory() as temp:
        shutil.copyfile(public, Path(temp) / PUBLIC_KEY)
        for arch, packages in sorted(packages_by_arch(release).items()):
            directory = out / arch
            directory.mkdir(parents=True, exist_ok=True)
            for package in packages:
                with package.open('rb') as f:
                    if f.read(10) != b"ADBc\x02\x09\x28\xb5\x2f\xfd":
                        raise ValueError("Expected APKv3 with Zstandard level 9")
                subprocess.run([apk, "--keys-dir", temp, "verify", package], check=True)
                shutil.copyfile(package, directory / package.name)
                total += package.stat().st_size
        fingerprint = (release / "input-fingerprint.txt").read_text().strip()
        if "kernels-" + fingerprint[:24] != args.tag:
            raise SystemExit("The release files are not the release the tag names")
        (out / "release.txt").write_text(args.tag + "\n")
    print(f"site: {total / 2 ** 20:.0f} MiB of packages in {out}")


if __name__ == "__main__":
    main()

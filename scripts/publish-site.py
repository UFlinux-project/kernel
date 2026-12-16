#!/usr/bin/env python3
"""Verify and forward immutable APKv3 kernel release assets."""
import argparse
import shutil
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parents[1]
TARGETS = json.loads((PROJECT / "targets.json").read_text())
PUBLIC_KEY = "uflinux-2026.ec384.pub"
# apk looks for a repository under the series directory its client belongs to, and
# the kernels are built against one Alpine release, so the site has one. A client on
# another series finds no index rather than packages built for the wrong libc. The
# distribution repository names this URL in its own config/kernels.json, so the two
# move together when the kernels move to another Alpine release.
SERIES = "v3.25"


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
        listed[name.strip()] = digest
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
    for path in sorted(release.glob("linux-uflinux-*.apk")):
        # Every package a target publishes starts with the target's name, including
        # the driver package, which is versioned by the driver rather than by the
        # kernel. No target name is a prefix of another, so the match is exact.
        target = max((name for name in TARGETS if path.name.startswith(f"linux-uflinux-{name}-")),
                     key=len, default=None)
        if target is None:
            raise SystemExit(f"{path.name}: names no configured kernel target")
        groups.setdefault(TARGETS[target]["apk"], []).append(path)
    if not groups:
        raise SystemExit("The release carries no kernel packages")
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path,
                        help="Directory holding one kernel release's files")
    parser.add_argument("--tag", required=True, help="The release's tag, as published")
    parser.add_argument("--out", required=True, type=Path, help="Site root to write")
    parser.add_argument("--apk", default="apk",
                        help="apk-tools 3 binary used to sign and index; the release's "
                             "apk-zstd-x86_64 is the one the workflow passes, since a "
                             "runner has no apk and Alpine's own cannot read Zstandard")
    args = parser.parse_args()
    release, out = args.release.resolve(), args.out.resolve()
    listed = {}
    for line in (release / "SHA256SUMS").read_text().splitlines():
        digest, _, name = line.partition("  ")
        listed[name.strip()] = digest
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
    for path in sorted(release.glob("linux-uflinux-*.apk")):
        # Every package a target publishes starts with the target's name, including
        # the driver package, which is versioned by the driver rather than by the
        # kernel. No target name is a prefix of another, so the match is exact.
        target = max((name for name in TARGETS if path.name.startswith(f"linux-uflinux-{name}-")),
                     key=len, default=None)
        if target is None:
            raise SystemExit(f"{path.name}: names no configured kernel target")
        groups.setdefault(TARGETS[target]["apk"], []).append(path)
    if not groups:
        raise SystemExit("The release carries no kernel packages")
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path,
                        help="Directory holding one kernel release's files")
    parser.add_argument("--tag", required=True, help="The release's tag, as published")
    parser.add_argument("--out", required=True, type=Path, help="Site root to write")
    parser.add_argument("--apk", default="apk",
                        help="apk-tools 3 binary used to sign and index; the release's "
                             "apk-zstd-x86_64 is the one the workflow passes, since a "
                             "runner has no apk and Alpine's own cannot read Zstandard")
    args = parser.parse_args()
    release, out = args.release.resolve(), args.out.resolve()
    secret = os.environ.pop("UFLINUX_APK_SIGNING_KEY", "").strip()
    if not secret:
        raise SystemExit("Missing UFLINUX_APK_SIGNING_KEY")
    listed = check_release(release)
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
                    if f.read(6) != b"ADBc\x02\x09":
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

#!/usr/bin/env python3
"""Publish a kernel release as an apk repository, so an installed system can upgrade its kernel.

The release carries signed packages and no index, so apk cannot treat it as a
repository. This assembles one directory per architecture out of a release and indexes
it as <arch>/Packages.adb, the index of an apk repository, which a client reaches by
writing “v3 <site>/<series>” in /etc/apk/repositories: the keyword is what asks for
that index rather than the older APKINDEX.tar.gz.

Two things happen to a release package on the way there, and both are what the
distro repository already does with these same packages:

* It records its files as nobody:nobody, because mkpkg takes ownership from a tree
  an unprivileged job unpacked, and apk calls a package broken whose owner it
  cannot restore: /boot is the vfat ESP on a UEFI system, which has no owners to
  restore. The owner is named once, in the string table of the descriptor block, so
  the fix is a length preserving replacement of that one name.
* Alpine's stock apk-tools has no Zstandard support and the release packages are
  Zstandard-compressed, so the outer framing becomes Deflate.

Both change the bytes the release signature covers, so the site signs with the
release's own key, which a client already trusts: the public half is in the release
and in every installed system's /etc/apk/keys.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from urllib.parse import urlsplit

PROJECT = Path(__file__).resolve().parents[1]
TARGETS = json.loads((PROJECT / "targets.json").read_text())
PUBLIC_KEY = "uflinux-kernel.ec.pem.pub"
# apk looks for a repository under the series directory its client belongs to, and
# the kernels are built against one Alpine release, so the site has one. A client on
# another series finds no index rather than packages built for the wrong libc. The
# distribution repository names this URL in its own config/kernels.json, so the two
# move together when the kernels move to another Alpine release.
SERIES = "v3.25"


def _read(stream, count):
    """Read exactly count bytes, or everything a closed stream still holds."""
    chunks = []
    while count > 0:
        chunk = stream.read(count)
        if not chunk:
            break
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)


def _ownership_header(stream, name):
    """Return the leading ADB block with the package owner changed to root."""
    header = _read(stream, 16)
    magic, field = struct.unpack_from("<8sI", header, 0)
    if magic != b"ADB.pckg" or field >> 30 or not 16 <= field <= 16 * 1024 * 1024:
        raise SystemExit(f"{name}: unexpected kernel APK descriptor")
    block = header + _read(stream, field - 8)
    if len(block) != field + 8 or block.count(b"\x06nobody\x00") != 1:
        raise SystemExit(f"{name}: unexpected kernel APK ownership")
    return block.replace(b"\x06nobody\x00", b"\x04root\x00\x00\x00")


def deflated(path):
    """Whether a file is an ADB stream a client without Zstandard support can read.

    apk names the algorithm in the header: 'ADBd' is Deflate at the default level, and
    'ADBc' is followed by the algorithm and its level, so Deflate is 'ADBc\\x01'.
    """
    head = path.open("rb").read(5)
    return head in (b"ADBd", b"ADBn") or head[:4] == b"ADBc" and head[4] == 1


def deflate_package(source, destination):
    """Rewrap the signed ADB stream, changing only the package ownership."""
    with source.open("rb", buffering=0) as original, destination.open("wb") as output:
        header = original.read(6)
        if header[:5] != b"ADBc\x02":
            raise SystemExit(f"{source.name}: expected a Zstandard-compressed APKv3 package")
        compressor = zlib.compressobj(level=6, wbits=-15)
        output.write(b"ADBd")
        with subprocess.Popen(["zstd", "-dc"], stdin=original, stdout=subprocess.PIPE) as decoder:
            output.write(compressor.compress(_ownership_header(decoder.stdout, source.name)))
            while chunk := decoder.stdout.read(1024 * 1024):
                output.write(compressor.compress(chunk))
            if decoder.wait():
                raise SystemExit(f"{source.name}: could not decompress")
        output.write(compressor.flush())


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


def sign(apk, key, root, directory, paths):
    """Re-sign the converted packages and index them, both in Deflate.

    The release signature covers the bytes the conversion changed, and the client that
    fetches these files is Alpine's own apk, which reads Deflate and not Zstandard, so
    both the packages and their index are signed and compressed as Deflate. The key is
    the release's own, which the client already trusts for these packages.

    root is a directory holding the public half under etc/apk/keys: apk verifies against
    the keys of a system root rather than a key directory it is handed, so the check is
    made as though the packages were being installed into that root. mkndx verifies each
    package as it indexes it and reads trust the same way, so it is told to accept what
    was verified a moment earlier.
    """
    verify = [apk, "-p", str(root), "verify"]
    for path in paths:
        # One invocation per package: adbsign writes its signatures once per run, so a
        # second package in the same command would be written back unsigned.
        subprocess.run([apk, "adbsign", "--allow-untrusted", "--reset-signatures",
                        "--compression", "deflate:6", "--sign-key", str(key), str(path)],
                       check=True)
        if not deflated(path):
            raise SystemExit(f"{path.name}: signing changed the package framing")
        subprocess.run([*verify, str(path)], check=True)
    # The index names its packages as the directory serves them, so it is built with
    # that directory as the working directory and the names alone as the arguments.
    index = directory / "Packages.adb"
    subprocess.run([apk, "mkndx", "--allow-untrusted", "--compression", "deflate:6",
                    "--sign-key", str(key), "--output", "Packages.adb",
                    *sorted(path.name for path in paths)], check=True, cwd=directory)
    if not deflated(index):
        raise SystemExit("The index is not Deflate-compressed, so stock apk cannot read it")
    subprocess.run([*verify, str(index)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path,
                        help="Directory holding one kernel release's files")
    parser.add_argument("--tag", required=True, help="The release's tag, as published")
    parser.add_argument("--out", required=True, type=Path, help="Site root to write")
    parser.add_argument("--url", required=True, help="URL the site is served from")
    parser.add_argument("--apk", default="apk",
                        help="apk-tools 3 binary used to sign and index; the release's "
                             "apk-zstd-x86_64 is the one the workflow passes, since a "
                             "runner has no apk and Alpine's own cannot read Zstandard")
    args = parser.parse_args()
    release, out, url = args.release.resolve(), args.out.resolve(), args.url.rstrip("/")
    secret = os.environ.pop("UFLINUX_APK_SIGNING_KEY", "").strip()
    if not secret:
        raise SystemExit("Missing UFLINUX_APK_SIGNING_KEY")
    check_release(release)
    public = release / PUBLIC_KEY
    # The index is built with an architecture directory as the working directory, so a
    # tool given as a relative path would no longer be found by then.
    apk = str(Path(args.apk).absolute()) if "/" in args.apk else args.apk
    total = 0
    lines = []
    with tempfile.TemporaryDirectory() as temp:
        key = Path(temp) / "uflinux-kernel.ec.pem"
        root = Path(temp) / "trust"
        keys = root / "etc/apk/keys"
        keys.mkdir(parents=True)
        key.write_text(secret + "\n")
        derived = keys / PUBLIC_KEY
        subprocess.run(["openssl", "ec", "-in", str(key), "-check", "-param_enc", "named_curve",
                        "-pubout", "-out", str(derived)], check=True)
        if derived.read_bytes() != public.read_bytes():
            raise SystemExit("The signing key is not the key the release was signed with")
        for arch, packages in sorted(packages_by_arch(release).items()):
            directory = out / SERIES / arch
            directory.mkdir(parents=True, exist_ok=True)
            staged = []
            for package in packages:
                destination = directory / package.name
                deflate_package(package, destination)
                destination.chmod(0o644)
                staged.append(destination)
                total += destination.stat().st_size
            sign(apk, key, root, directory, staged)
            lines.append(f"<li><code>{arch}</code> — {len(staged)} packages, "
                         f"{', '.join(sorted(p.name for p in staged))}</li>")
            print(f"{arch:8} {SERIES} {len(staged)} packages "
                  f"{sum(p.stat().st_size for p in staged) / 2 ** 20:.0f} MiB")
        (out / ".nojekyll").touch()
        # The domain is a setting on a site that a workflow deploys, and the artifact's CNAME
        # file is served rather than read, so this names the domain where a reader of this
        # repository can see it and where a site that is switched to branch deployment would
        # find it. Settings, Pages is what makes the site answer to the name.
        (out / "CNAME").write_text(urlsplit(url).hostname + "\n")
        shutil.copyfile(public, out / PUBLIC_KEY)
        fingerprint = (release / "input-fingerprint.txt").read_text().strip()
        if "kernels-" + fingerprint[:24] != args.tag:
            raise SystemExit("The release files are not the release the tag names")
        (out / "release.txt").write_text(args.tag + "\n")
        (out / "index.html").write_text(
            "<!doctype html><html lang=en><meta charset=utf-8><title>UFLinux kernel packages</title>"
            "<h1>UFLinux kernel packages</h1><p>Kernel packages built by "
            "<a href=https://github.com/UFlinux-project/kernel/releases>" + args.tag + "</a>. "
            f"<p>Add one line to <code>/etc/apk/repositories</code>, on any architecture:</p>"
            f"<pre>v3 {url}/{SERIES}</pre>"
            "<p>It offers:</p><ul>" + "".join(lines) + "</ul>\n")
    print(f"site: {total / 2 ** 20:.0f} MiB of packages in {out}")


if __name__ == "__main__":
    main()

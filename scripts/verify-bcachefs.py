#!/usr/bin/env python3
"""Verify the required Bcachefs module in a kernel modules APK."""

import argparse
import json
from pathlib import Path
import subprocess
import tempfile


MODULE = "kernel/fs/bcachefs/bcachefs.ko.zst"


def field(command, name, path):
    return subprocess.check_output([*command, name, str(path)], text=True).strip()


def verify(root, metadata, source, certificate, signed=False):
    name = metadata["target"]
    abi = metadata["abi"]
    modules = root / "lib/modules" / abi
    expected = modules / MODULE
    if metadata.get("bcachefs") != {**source, "module": MODULE}:
        raise SystemExit(f"{name}: Bcachefs build metadata differs from the resolved source")
    if sorted(root.glob("lib/modules/*/**/bcachefs.ko*")) != [expected] or not expected.is_file():
        raise SystemExit(f"{name}: expected exactly one {MODULE} for {abi}")
    modinfo = ["modinfo", "-F"]
    if field(modinfo, "version", expected) != source["version"]:
        raise SystemExit(f"{name}: Bcachefs module version differs from {source['version']}")
    if field(modinfo, "vermagic", expected).split()[:1] != [abi]:
        raise SystemExit(f"{name}: Bcachefs module ABI differs from {abi}")
    entries = [line.partition(": ")[2] for line in (modules / "modules.dep").read_text().splitlines()
               if line.startswith(f"{MODULE}:")]
    if len(entries) != 1 or any(not (modules / dep).is_file() for dep in entries[0].split()):
        raise SystemExit(f"{name}: Bcachefs module dependencies are incomplete")
    if signed or metadata.get("module_signing_key"):
        subject = subprocess.check_output(
            ["openssl", "x509", "-inform", "DER", "-in", str(certificate),
             "-noout", "-subject", "-nameopt", "multiline,utf8"], text=True)
        signer = next((line.partition("=")[2].strip() for line in subject.splitlines()
                       if line.strip().startswith("commonName")), "")
        if not signer or field(modinfo, "signer", expected) != signer:
            raise SystemExit(f"{name}: Bcachefs module has the wrong signer")


def verify_release(directory, resolved, apk):
    for name in sorted(resolved["targets"]):
        metadata = json.loads((directory / f"build-{name}.json").read_text())
        packages = list(directory.glob(f"linux-uflinux-{name}-modules-[0-9]*.apk"))
        if len(packages) != 1 or metadata["target"] != name:
            raise SystemExit(f"{name}: missing or ambiguous release modules package")
        with tempfile.TemporaryDirectory() as work:
            subprocess.run([apk, "--allow-untrusted", "extract", "--destination", work, str(packages[0])],
                           check=True)
            verify(Path(work), metadata, resolved["bcachefs"],
                   directory / "uflinux-module-cert.x509", signed=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--root", type=Path)
    mode.add_argument("--release", type=Path)
    parser.add_argument("--resolved", type=Path, required=True)
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--apk", default="apk")
    args = parser.parse_args()
    resolved = json.loads(args.resolved.read_text())
    if args.release:
        verify_release(args.release, resolved, args.apk)
    else:
        if args.metadata is None:
            parser.error("--root requires --metadata")
        metadata = json.loads(args.metadata.read_text())
        certificate = args.root / "boot" / f"module-cert-uflinux-{metadata['target']}.x509"
        verify(args.root, metadata, resolved["bcachefs"], certificate)


if __name__ == "__main__":
    main()

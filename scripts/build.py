#!/usr/bin/env python3
"""Fetch, patch, configure, and stage one kernel for Alpine packaging."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import kernel_pgo
import nvdriver
from resolve import RAW, ROOT, fetch, make_variables


def run(*args, cwd=None, capture=False):
    return subprocess.run(args, cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def values(config):
    return dict(re.findall(r"^CONFIG_(\w+)=(.*)$", config.read_text(), re.M))


# Every MODULE_SIG hash choice member across the supported sources. Older trees have no
# SHA-3 members; scripts/config writes them anyway and olddefconfig drops the unknown names.
MODULE_SIG_HASHES = ("MODULE_SIG_SHA1", "MODULE_SIG_SHA224", "MODULE_SIG_SHA256",
                     "MODULE_SIG_SHA384", "MODULE_SIG_SHA512", "MODULE_SIG_SHA3_256",
                     "MODULE_SIG_SHA3_384", "MODULE_SIG_SHA3_512")


def get(url, dest):
    # Patient on purpose. A source that is not kernel.org's own CDN can answer a build with a
    # throttling status for minutes at a time, and a kernel build has the time to wait it out.
    run("curl", "--fail", "--location", "--retry", "8", "--retry-max-time", "900",
        "--silent", "--show-error", "--output", str(dest), url)


BCACHEFS_SOURCE = Path("modules/bcachefs")
BCACHEFS_KBUILD = Path("src/fs/bcachefs")
BCACHEFS_MODULE = Path("kernel/fs/bcachefs/bcachefs.ko.zst")


def prepare_bcachefs(kernel, source, target, records):
    """Keep the original external module sources alongside the configured kernel tree."""
    with tempfile.TemporaryDirectory(dir=kernel.parent) as scratch:
        work = Path(scratch)
        archive = work / "bcachefs.tar.zst"
        get(source["url"], archive)
        if kernel_pgo.checksum(archive) != source["sha256"]:
            raise SystemExit("Bcachefs source archive checksum mismatch")
        run("tar", "-xf", str(archive), "-C", str(work), "--strip-components=1")
        run("env", "CARGO_NET_OFFLINE=true", "make", "install_dkms", f"DESTDIR={kernel}",
            f"DKMSDIR=/{BCACHEFS_SOURCE}", f"VERSION={source['version']}", cwd=work)

    if target["arch"] == "powerpc":
        tree = kernel / BCACHEFS_SOURCE / "src/fs/os/linux_kernel"
        header = tree / "codegen.h"
        codegen = tree / "codegen.rs"
        bug = tree / "vendor/kernel/bug.rs"
        powerpc_bug = kernel / "arch/powerpc/include/asm/bug.h"
        patches = []
        if header.is_file() and "RUST_CONST_HELPER_MAX_PAGECACHE_ORDER" in header.read_text():
            patches.append("0001-Read-the-PowerPC-page-cache-order-at-runtime.patch")
        if (bug.is_file() and "not(CONFIG_PPC)" not in bug.read_text()
                and "ARCH_WARN_ASM" not in powerpc_bug.read_text()):
            patches.append("0002-Use-the-kernel-C-warning-path-on-PowerPC.patch")
        if codegen.is_file() and 'const OPAQUE_TYPE: &[&str] = &["fid"];' in codegen.read_text():
            patches.append("0003-Keep-unused-compat-futex-types-opaque.patch")
        # Bcachefs still uses libclang to read GCC's headers. The Ubuntu
        # builder's Rust compiler also gates inline asm on PowerPC.
        rust_makefile = kernel / BCACHEFS_SOURCE / BCACHEFS_KBUILD / "Makefile.rust"
        vendor_lib = tree / "vendor/kernel/lib.rs"
        if rust_makefile.is_file() and "-fpatchable-function-entry=" not in rust_makefile.read_text():
            patches.append("0004-Skip-GCC-patchable-entry-for-bindgen.patch")
        if vendor_lib.is_file() and "asm_experimental_arch" not in vendor_lib.read_text():
            patches.append("0005-Enable-POWER-inline-assembly-for-vendored-kernel.patch")
        for name in patches:
            patch = ROOT / "patches/bcachefs" / name
            run("git", "apply", f"--directory={BCACHEFS_SOURCE}", str(patch), cwd=kernel)
            records[name] = {"sha256": kernel_pgo.checksum(patch)}

    relative = BCACHEFS_SOURCE / BCACHEFS_KBUILD / "Kconfig"
    kconfig = kernel / "fs/Kconfig"
    contents = kconfig.read_text()
    if "fs/bcachefs/Kconfig" in contents or (kernel / "fs/bcachefs").exists():
        raise SystemExit("Kernel already contains an in-tree Bcachefs")
    if contents.count("endif # BLOCK") < 1:
        raise SystemExit("Could not locate the kernel's block filesystem Kconfig")
    kconfig.write_text(contents.replace("endif # BLOCK", f'source "{relative}"\n\nendif # BLOCK', 1))
    # These are promptless library symbols. The upstream Kconfig selects them with the
    # right tristate semantics, so scripts/config does not have to force hidden options.
    _, declaration, definition = (kernel / relative).read_text().partition("config BCACHEFS_FS\n")
    if not declaration:
        raise SystemExit("Bcachefs source did not define CONFIG_BCACHEFS_FS")
    dependencies = re.findall(r"^\s*select (\w+)\s*$", definition.split("\nconfig ", 1)[0], re.M)
    return sorted(set(dependencies) | {"CRC64", "LZ4_COMPRESS", "LZ4HC_COMPRESS", "LZ4_DECOMPRESS"})


def build_bcachefs(kernel, obj, stage_dir, source, kbuild, abi, jobs):
    with tempfile.TemporaryDirectory(dir=kernel.parent) as scratch:
        tree = Path(scratch) / "bcachefs"
        shutil.copytree(kernel / BCACHEFS_SOURCE, tree)
        # Compile from source while retaining the upstream version in modinfo.
        build = ["env", "CARGO_NET_OFFLINE=true", "BCACHEFS_MODULE_URL=file:///nonexistent",
                 *kbuild, f"M={tree / BCACHEFS_KBUILD}", f"BCACHEFS_VERSION={source['version']}", jobs]
        run(*build, "modules")
        run(*build, "modules_install", f"INSTALL_MOD_PATH={stage_dir}", "INSTALL_MOD_STRIP=1",
            f"INSTALL_MOD_DIR={BCACHEFS_MODULE.parent}")
    path = stage_dir / "lib/modules" / abi / BCACHEFS_MODULE
    if not path.is_file():
        raise SystemExit(f"Bcachefs {source['version']} did not install {path.name}")
    run("depmod", "-ae", "-F", str(obj / "System.map"), "-b", str(stage_dir), abi)
    return {**source, "module": str(BCACHEFS_MODULE)}


def kernel_version(makefile):
    """The version a kernel Makefile declares, written the way kernel.org writes it.

    A release candidate's Makefile still carries the zero sublevel of the release it previews, but
    the candidate is named after that release without it, everywhere a version is read.
    """
    parts = [re.search(rf"^{name}\s*=\s*(\d+)\s*$", makefile, re.M)[1]
             for name in ("VERSION", "PATCHLEVEL", "SUBLEVEL")]
    extra = re.search(r"^EXTRAVERSION\s*=([^\n]*)", makefile, re.M)[1].strip()
    if extra.startswith("-rc") and parts[2] == "0":
        parts = parts[:2]
    return ".".join(parts) + extra


def get_tree(target, kernel):
    """Fetch one tag of a git tree as the source, shallow, with the objects dropped afterwards.

    A release candidate arrives this way, because it has no tarball to fetch: see `rc` in
    resolve.py. The clone is shallow and single-ref since the tree is hundreds of megabytes of
    objects for a build that reads the files once, and the objects go once the files are on disk, so
    that what the patches are applied to is the same untracked directory a tarball extraction leaves.
    The Makefile has to declare the version the resolver resolved: a ref that is not the release
    kernel.org lists would otherwise build a kernel the feed mislabels.
    """
    run("git", "clone", "--quiet", "--depth", "1", "--branch", target["ref"], "--no-tags",
        target["url"], str(kernel))
    if f"v{kernel_version((kernel / 'Makefile').read_text())}" != target["ref"]:
        raise SystemExit(f"{target['url']} {target['ref']} is not the kernel the resolver resolved")
    shutil.rmtree(kernel / ".git")


# A GitHub compare diff names the one revision it was generated against, so the pre-image of
# every file it changes is reachable by URL. A patch file kept in a repository does not say
# what it was made against, so those candidates keep the plain apply path.
COMPARE = re.compile(r"https://github\.com/([^/]+/[^/]+)/compare/([0-9a-f]{40})\.\.\.[0-9a-f]{40}\.diff")


def block_files(patch):
    """The diff of each file a patch changes, in order, as a path and its own diff block."""
    files = []
    for block in re.split(rb"(?m)^(?=diff --git a/)", patch):
        header = re.match(rb"diff --git a/(\S+) b/(\S+)", block)
        if header:
            files.append((header.group(2).decode(), block))
    return files


def applied_digest(kernel, patch):
    """A digest of what a fetched patch leaves in the tree, not of the bytes it arrived in.

    A GitHub compare diff is re-rendered: the same two pinned commits have been served to one build
    with different hunk context than to another, so a digest of the response makes what a build was
    made from depend on how GitHub happened to answer. The files the patch touches are what the
    compiler reads, so those say what was built, and they change only when the applied change does.
    Listing them sorted also means a response that carries the same files in another order, or
    splits a hunk at another line, still says the same thing.
    """
    digest = hashlib.sha256()
    for relative in sorted({name for name, _ in block_files(patch)}):
        path = kernel / relative
        digest.update(relative.encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).hexdigest().encode()
                      if path.is_file() else b"absent")
    return digest.hexdigest()


def applies(kernel, block):
    """Whether one file's diff still matches the tree, checked without touching it."""
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "block.patch"
        path.write_bytes(block)
        quiet = subprocess.run(["git", "apply", "--check", str(path)], cwd=kernel,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return quiet.returncode == 0


def patched_base(block, relative, preimage):
    """One file as the patch wants it: its pre-image with that file's own diff applied."""
    with tempfile.TemporaryDirectory() as scratch:
        tree = Path(scratch)
        if preimage:
            (tree / relative).parent.mkdir(parents=True, exist_ok=True)
            (tree / relative).write_bytes(preimage)
        (tree / "block.patch").write_bytes(block)
        applied = subprocess.run(["git", "apply", "block.patch"], cwd=tree, stderr=subprocess.DEVNULL)
        if applied.returncode:
            return None
        return (tree / relative).read_bytes()


def union_merge(ours, base, theirs):
    """Both sides of a file combined, and whether the two sides touched the same lines.

    The plain merge says where they overlap; the union merge then keeps both halves of every
    region where they do, which is what a stable update that adds a line beside a patched
    line calls for. None means the versions cannot be reconciled.
    """
    with tempfile.TemporaryDirectory() as scratch:
        versions = []
        for stage, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            path = Path(scratch) / stage
            path.write_bytes(content)
            versions.append(str(path))
        clean = subprocess.run(["git", "merge-file", "-p", *versions], stdout=subprocess.PIPE)
        if clean.returncode == 0:
            return clean.stdout, False
        merged = subprocess.run(["git", "merge-file", "-p", "--union", *versions],
                                stdout=subprocess.PIPE)
        if merged.returncode or any(line.startswith(b"<<<<<<<") for line in merged.stdout.splitlines()):
            return None
        return merged.stdout, True


def merge_apply(kernel, name, patch, url):
    """Apply a patch by merging the files whose context the source has moved past.

    A topic branch is pinned to a release tag, so one stable update that touches a context
    line is enough for `git apply` to refuse the whole patch. Each file that no longer matches
    is taken on its own instead: the compare diff names the revision it was made against, so
    fetching that one file there gives git the pre-image it needs to merge the change into the
    newer source rather than match context lines, and a union merge keeps both sides where the
    stable update and the patch add a line in the same place. Every other file still applies
    as it is, so a patch that drifted in one place costs one request rather than one per file.
    Returns whether the patch is applied, which is false exactly where the patch simply does
    not fit and the next candidate should be tried.
    """
    match = COMPARE.fullmatch(url)
    if not match:
        return False
    repo, base = match.groups()
    files = block_files(patch)
    merged, overlapped = {}, []
    for relative, block in files:
        if applies(kernel, block):
            continue
        # A deletion has no post-image to merge the tree's version of the file into.
        if b"\n+++ /dev/null\n" in block:
            return False
        preimage = b"" if b"\n--- /dev/null\n" in block else \
            fetch(f"{RAW}/{repo}/{base}/{relative}", missing=True)
        if preimage is None:
            return False
        theirs = patched_base(block, relative, preimage)
        if theirs is None:
            print(f"{name}: {relative} does not apply to its own base {repo}@{base[:12]}", flush=True)
            return False
        ours = (kernel / relative).read_bytes() if (kernel / relative).is_file() else None
        if ours is None or ours == preimage:
            merged[relative] = theirs
            continue
        reconciled = union_merge(ours, preimage, theirs)
        if reconciled is None:
            print(f"{name}: {relative} cannot be merged against {repo}@{base[:12]}", flush=True)
            return False
        merged[relative], conflict = reconciled
        if conflict:
            overlapped.append(relative)
    with tempfile.TemporaryDirectory() as scratch:
        for relative, block in files:
            if relative in merged:
                continue
            path = Path(scratch) / "block.patch"
            path.write_bytes(block)
            run("git", "apply", str(path), cwd=kernel)
        for relative, content in merged.items():
            (kernel / relative).write_bytes(content)
    report = f"{name}: merged against {repo}@{base[:12]}"
    if merged:
        report += (f", which the source has moved on from in {len(merged)} of {len(files)} files")
        if overlapped:
            report += f", keeping both sides where they meet in {', '.join(overlapped)}"
    print(report, flush=True)
    return True


def apply_candidates(kernel, name, urls, records, required=False):
    for url in urls:
        patch = fetch(url, missing=True)
        if not patch:
            continue
        path = kernel.parent / f"{name}.patch"
        path.write_bytes(patch)
        check = subprocess.run(["git", "apply", "--check", str(path)], cwd=kernel,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if check.returncode == 0:
            run("git", "apply", str(path), cwd=kernel)
            records[name] = {"source": url, "sha256": applied_digest(kernel, patch)}
            return True
        print(f"{name}: {url}: {check.stderr.strip()}", flush=True)
        if merge_apply(kernel, name, patch, url):
            records[name] = {"source": url, "sha256": applied_digest(kernel, patch),
                             "merged": True}
            return True
    if required:
        raise SystemExit(f"{name}: no patch applies to this kernel")
    records[name] = {"omitted": "No compatible patch for this source"}
    return False


def bbr_implementation(kernel):
    for path in sorted((kernel / "net/ipv4").glob("tcp_bbr*.c"), reverse=True):
        text = path.read_text()
        if not re.search(r"^\s*#\s*define\s+BBR_VERSION\s+3\b", text, re.M):
            continue
        name = re.search(r'\.name\s*=\s*"(bbr3?)"', text)
        if name:
            return name[1], "TCP_CONG_" + path.stem.removeprefix("tcp_").upper()
    return None


def bbr_default(kernel, name, symbol):
    kconfig = kernel / "net/ipv4/Kconfig"
    text = kconfig.read_text()
    choice = re.search(r"^\s*config DEFAULT_\w+\n\s+bool \"[^\"]+\" if " + symbol + "=y", text, re.M)
    if choice:
        selector = choice[0].strip().splitlines()[0].split()[1]
        if re.search(rf'default "{name}" if {selector}\b', text):
            return selector
    marker = re.search(r"^([ \t]*)config DEFAULT_CUBIC$", text, re.M)
    if not marker or "config DEFAULT_TCP_CONG\n" not in text:
        raise SystemExit("TCP congestion-control Kconfig layout changed")
    selector = "DEFAULT_UFLINUX_BBR"
    indent = marker[1]
    option = f'{indent}config {selector}\n{indent}\tbool "BBRv3" if {symbol}=y\n\n'
    text = text[:marker.start()] + option + text[marker.start():]
    text = text.replace("config DEFAULT_TCP_CONG\n\tstring",
                        f'config DEFAULT_TCP_CONG\n\tstring\n\tdefault "{name}" if {selector}')
    kconfig.write_text(text)
    return selector


def module_signing_key(kernel, obj, target, name):
    """Install the release module-signing key and return its in-tree path.

    The secret arrives as base64-encoded PEM in UFLINUX_MODULE_SIGNING_KEY, or as
    a file holding that same value in UFLINUX_MODULE_SIGNING_KEY_FILE. The value is
    the same combined PEM the kernel generates for itself: a PKCS#8 private key and
    the matching self-signed X.509 certificate. Kbuild needs both in one file,
    because `extract-cert` reads the certificate out of it to embed in the kernel
    while `sign-file` reads the private key out of it to sign modules.
    The key is written into the object tree under a name that is not the kernel
    default, so `certs/Makefile` never falls back to generating a random key: every
    release and debug build of a target then signs modules with the same identity,
    with the same embedded certificate bytes.
    """
    encoded = os.environ.get("UFLINUX_MODULE_SIGNING_KEY", "")
    if not encoded:
        path = os.environ.get("UFLINUX_MODULE_SIGNING_KEY_FILE", "")
        if path:
            source = Path(path)
            if source.is_file():
                encoded = source.read_text().strip()
    if not encoded:
        if target.get("module_signing"):
            # Fork pull requests have no repository secrets. Skip signing instead of
            # generating a random per-build key, which would be useless downstream; the
            # release workflow refuses to build without the key.
            print(f"{name}: no module signing key available, building unsigned", flush=True)
        return None
    try:
        key = base64.b64decode(encoded, validate=True)
    except Exception:
        raise SystemExit("UFLINUX_MODULE_SIGNING_KEY is not base64-encoded PEM")
    if b"-----BEGIN PRIVATE KEY-----" not in key or b"-----END PRIVATE KEY-----" not in key:
        raise SystemExit("UFLINUX_MODULE_SIGNING_KEY must hold a PKCS#8 private key in PEM form")
    if b"-----BEGIN CERTIFICATE-----" not in key:
        raise SystemExit("UFLINUX_MODULE_SIGNING_KEY must also hold the matching X.509 "
                         "certificate, as a combined key and certificate PEM")
    openssl = shutil.which("openssl")
    if openssl is None:
        raise SystemExit("openssl is required to validate the module signing key")
    relative = "certs/uflinux-signing_key.pem"
    dest = obj / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(key)
    dest.chmod(0o600)
    # Pin the timestamp so a later repack that re-materialises the key does not make
    # the already extracted certificate look stale and relink the kernel.
    os.utime(dest, (0, 0))
    # The key is EC NIST P-384 by default, so check it through the algorithm agnostic
    # `pkey` interface; `rsa -check` and `-modulus` both fail on an elliptic curve key.
    run(openssl, "pkey", "-in", str(dest), "-check", "-noout")
    run(openssl, "pkey", "-in", str(dest), "-pubout", "-out", "/dev/null")
    # Reject a certificate that does not belong to the key, and one that Kbuild would
    # refuse to extract or that the kernel could not use for the whole release window.
    run(openssl, "x509", "-in", str(dest), "-noout", "-checkend", "315360000")
    # Compare the public part as PEM text. DER would not work: the two commands emit the
    # key with different surrounding structures. This holds for RSA and EC alike.
    key_public = run(openssl, "pkey", "-in", str(dest), "-pubout", capture=True)
    cert_public = run(openssl, "x509", "-in", str(dest), "-noout", "-pubkey", capture=True)
    if key_public.strip() != cert_public.strip():
        raise SystemExit("the certificate in UFLINUX_MODULE_SIGNING_KEY does not match its key")
    return relative


POWER_DRIVERS = ROOT / "configs/ppc64le-drivers.config"

# Check both Kconfig and modules_install. Some options (for example
# USB_RTL8153_ECM) can produce a related driver without the one we need.
POWER_MODULES = {
    "DRM_AMDGPU": "amdgpu", "DRM_RADEON": "radeon", "DRM_XE": "xe",
    "DRM_NOUVEAU": "nouveau", "DRM_VIRTIO_GPU": "virtio-gpu", "DRM_MGAG200": "mgag200",
    "I2C_DESIGNWARE_PCI": "i2c-designware-pci", "I2C_NVIDIA_GPU": "i2c-nvidia-gpu",
    "UCSI_CCG": "ucsi_ccg",
    "SCSI_IPR": "ipr", "BLK_DEV_NVME": "nvme", "USB_UAS": "uas", "MMC_BLOCK": "mmc_block",
    "R8169": "r8169", "REALTEK_PHY": "realtek", "USB_RTL8152": "r8152", "IGB": "igb", "IGC": "igc",
    "IXGBE": "ixgbe", "BNXT": "bnxt_en", "AQTION": "atlantic",
    "NET_SCH_FQ_CODEL": "sch_fq_codel", "RFKILL": "rfkill", "CFG80211": "cfg80211",
    "MAC80211": "mac80211", "IWLWIFI": "iwlwifi", "ATH9K": "ath9k",
    "BT": "bluetooth", "BT_HCIBTUSB": "btusb", "USB_SERIAL": "usbserial",
    "USB_SERIAL_FTDI_SIO": "ftdi_sio", "USB_SERIAL_CH341": "ch341",
    "USB_SERIAL_CP210X": "cp210x", "USB_SERIAL_PL2303": "pl2303",
    "USB_VIDEO_CLASS": "uvcvideo", "USB_PRINTER": "usblp", "SND_USB_AUDIO": "snd-usb-audio",
    "HID_MULTITOUCH": "hid-multitouch", "HID_WACOM": "wacom", "JOYSTICK_XPAD": "xpad",
}


def check_power_drivers(effective):
    required = ("CC_IS_GCC", "PPC_4K_PAGES", "DRM_AMD_DC", "DRM_AMD_DC_FP",
                "DRM_AMDGPU_SI", "DRM_AMDGPU_CIK", "DRM_AMD_DC_SI", "HSA_AMD",
                "DRM_XE_DISPLAY", "DRM_VIRTIO_GPU_KMS", "DRM_FBDEV_EMULATION", "VT", "VT_CONSOLE",
                "HVC_CONSOLE", "HVC_OPAL", "WLAN", "NET_SCHED", "HIDRAW")
    missing = [key for key in required if effective.get(key) != "y"]
    if missing:
        raise SystemExit(f"ppc64le: missing built-in features: {', '.join(missing)}")
    if effective.get("HSA_AMD_SVM") == "y":
        raise SystemExit("ppc64le: HSA_AMD_SVM triggers a POWER8 hash MMU warning")
    # A stable kernel update can rename optional symbols. Surface those changes
    # even when none of the required drivers above have disappeared.
    dropped = sorted(key for key in values(POWER_DRIVERS) if effective.get(key) not in {"y", "m"})
    if dropped:
        print(f"ppc64le: Kconfig dropped optional driver settings: {', '.join(dropped)}", flush=True)


def check_power_modules(modules):
    # modules.order records uncompressed paths even for zstd-compressed builds.
    # Check every in-tree module as well as the required driver names.
    installed = {str(path.relative_to(modules)).removesuffix(".zst")
                 for path in (modules / "kernel").rglob("*.ko*") if path.is_file()}
    missing = set((modules / "modules.order").read_text().splitlines()) - installed
    missing.update(set(POWER_MODULES.values()) - {Path(path).stem for path in installed})
    if missing:
        raise SystemExit(f"ppc64le: missing installed modules: {', '.join(sorted(missing))}")


def configure(kernel, obj, target, name, kbuild, bbr, bcachefs_dependencies, gcc=False):
    config = obj / ".config"
    if "config_url" in target:
        get(target["config_url"], config)
    else:
        run(*kbuild, *target["defconfig"])
    if target["arch"] == "powerpc":
        run("sh", str(kernel / "scripts/kconfig/merge_config.sh"), "-m", "-Q", "-O", str(obj),
            str(config), str(POWER_DRIVERS), cwd=obj)
    config_tool = [str(kernel / "scripts/config"), "--file", str(config)]

    def set_config(*options):
        run(*config_tool, *options)

    def normalize():
        run(*kbuild, "olddefconfig")
        return values(config)

    algorithm, symbol = bbr
    selector = bbr_default(kernel, algorithm, symbol)
    crypto = ("CRYPTO", "CRYPTO_HMAC", "CRYPTO_MD5", "CRYPTO_SHA3", "CRYPTO_ECDSA", "CRYPTO_CRC32C",
              "CRYPTO_BLAKE2B")
    if re.search(r"^config CRYPTO_MLDSA\b", (kernel / "crypto/Kconfig").read_text(), re.M):
        crypto += ("CRYPTO_MLDSA",)
    # Lockdown can select MODULE_SIG. Clear the key too so Kbuild does not
    # embed a random certificate and change the ELF build ID between builds.
    # Signing is switched back on below when a release signing key is available.
    set_config("--set-str", "LOCALVERSION", f"-uflinux-{name}", "-d", "LOCALVERSION_AUTO",
               "-e", "MODULES", "-d", "MODULE_SIG", "-d", "MODULE_SIG_ALL", "--set-str", "MODULE_SIG_KEY", "",
               "--set-str", "SYSTEM_TRUSTED_KEYS", "",
               "--set-str", "SYSTEM_REVOCATION_KEYS", "", "-d", "WERROR", "-d", "RUST",
               "-d", "GCC_PLUGINS", "-e", "DEBUG_INFO_NONE", "-d", "DEBUG_INFO_BTF", "-d", "DEBUG_INFO_BTF_MODULES",
               # DEBUG_INFO_NONE is a choice member: clear the DWARF options the vendor configs
               # enable, or olddefconfig keeps DEBUG_INFO (and its debug sections) switched on.
               "-d", "DEBUG_INFO_DWARF5", "-d", "DEBUG_INFO_DWARF4",
               "-d", "DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT",
               "-e", "TCP_CONG_ADVANCED", "-e", "TCP_CONG_CUBIC", "-e", symbol, "-e", selector,
               # Clear the vendor choice before selecting opt-in anonymous huge pages.
               "-e", "TRANSPARENT_HUGEPAGE", "-d", "TRANSPARENT_HUGEPAGE_ALWAYS",
               "-d", "TRANSPARENT_HUGEPAGE_NEVER", "-e", "TRANSPARENT_HUGEPAGE_MADVISE",
               "-e", "LRU_GEN", "-e", "LRU_GEN_ENABLED", "-e", "SWAP", "-e", "ZSWAP", "-d", "ZSWAP_DEFAULT_ON",
               "-e", "ZSWAP_COMPRESSOR_DEFAULT_ZSTD", "-e", "ZSWAP_SHRINKER_DEFAULT_ON",
               "-e", "CRYPTO_LZ4", "-e", "CRYPTO_ZSTD",
               "-m", "ZRAM", "-e", "ZRAM_WRITEBACK", "-e", "ZRAM_BACKEND_LZ4", "-e", "ZRAM_BACKEND_ZSTD",
               "-e", "ZRAM_DEF_COMP_ZSTD", "-e", "MD", "-m", "BLK_DEV_DM",
               "-m", "DM_THIN_PROVISIONING", "-m", "XFS_FS", "-m", "FUSE_FS",
               *(option for key in crypto for option in ("-e", key)))
    set_config("-m", "BCACHEFS_FS", "-e", "QUOTA", "-e", "BCACHEFS_QUOTA",
               "-e", "CRC_OPTIMIZATIONS", "-d", "BCACHEFS_NO_LATENCY_ACCT",
               "-d", "BCACHEFS_DEBUG", "-d", "BCACHEFS_INJECT_TRANSACTION_RESTARTS",
               "-d", "BCACHEFS_TESTS", "-d", "BCACHEFS_LOCK_TIME_STATS",
               "-d", "BCACHEFS_PATH_TRACEPOINTS", "-d", "BCACHEFS_TRANS_KMALLOC_TRACE")
    # Valve's TTM eviction policy is upstream on current stable kernels.
    # Older vendor kernels may lack the controller or the TTM integration.
    set_config("-e", "CGROUPS", "-e", "CGROUP_SCHED", "-e", "FAIR_GROUP_SCHED")
    has_dmem = bool(re.search(r"^config CGROUP_DMEM\b", (kernel / "init/Kconfig").read_text(), re.M))
    if has_dmem:
        set_config("-e", "CGROUP_DMEM")
    set_config("-e", "BLK_CGROUP", "-e", "BLK_DEV_THROTTLING", "-e", "BPF_SYSCALL", "-e", "BPF_JIT",
               "-e", "VIRTUALIZATION")
    # The Raspberry Pi 6.18 tree predates the new ntfs driver.
    ntfs, other_ntfs = "NTFS_FS", "NTFS3_FS"
    if name == "rpi" and not (kernel / "fs/ntfs/Kconfig").is_file():
        ntfs, other_ntfs = other_ntfs, ntfs
    set_config("-d", other_ntfs)
    required_modules = ["FUSE_FS", "BTRFS_FS", "NFS_FS", "NFS_V3", "NFS_V4", ntfs]
    if name == "orangepi-rv2":
        required_modules.extend(("TUN", "EROFS_FS", "NFSD", "SMB_SERVER"))
        set_config("-e", "FS_ENCRYPTION", "-e", "FS_VERITY", "-e", "NFSD_V4")
    if target["arch"] == "arm64":
        set_config("-e", "KVM")
    elif target["arch"] == "powerpc":
        # Xe requires 4 KiB pages. AMD Display Core requires GCC on POWER.
        # Keep both the local VT and the firmware console available at boot.
        set_config("-d", "PPC_64K_PAGES", "-e", "PPC_4K_PAGES", "-e", "PCI",
                   "-e", "NET_VENDOR_REALTEK", "-m", "R8169",
                   "-m", "DRM", "-e", "DRM_AMD_DC", "-e", "DRM_XE_DISPLAY",
                   "-e", "DRM_FBDEV_EMULATION", "-e", "DRM_VIRTIO_GPU_KMS",
                   "-e", "VT", "-e", "VT_CONSOLE", "-e", "HVC_OPAL")
        required_modules.extend(POWER_MODULES)
        # KVM is a bool on PowerPC. The Book3S options control the modules.
        required_modules.extend(("KVM_BOOK3S_64", "KVM_BOOK3S_64_HV"))
    else:
        required_modules.append("KVM")
        if target["arch"] == "x86":
            required_modules.extend(("KVM_INTEL", "KVM_AMD"))
    set_config(*(flag for module in required_modules for flag in ("-m", module)))
    if target["arch"] == "powerpc":
        set_config("-e", "PPC64", "-e", "CPU_LITTLE_ENDIAN", "-e", "PPC_PSERIES",
                   "-e", "PPC_POWERNV", "-e", "HVC_CONSOLE", "-e", "VIRTIO_PCI",
                   "-e", "VIRTIO_BLK", "-e", "VIRTIO_NET", "-e", "DEVTMPFS",
                   "-e", "BLK_DEV_INITRD", "-e", "EXT4_FS")
    if name == "rpi":
        set_config("-e", "ARM64_4K_PAGES")
    virt = name.startswith("virt-")
    # The nvidia flavor ships the out-of-tree open kernel modules instead of nouveau, and
    # keeping nouveau built-in would let it claim the GPU before nvidia.ko is loaded.
    for driver in ("DRM_AMDGPU", "DRM_RADEON", "DRM_NOUVEAU", "DRM_XE"):
        drop = virt or (driver == "DRM_NOUVEAU" and (target.get("nvidia_open") or target.get("nvdriver_modules")))
        set_config("-d" if drop else "-m", driver)
    if target.get("nvdriver_modules"):
        set_config("-d", "NOVA_CORE", "-d", "DRM_NOVA", "-d", "NOVA_DRM")
    pc = name in ("x86_64", "nvidia", "nvdriver")
    set_config("-m" if pc else "-d", "DRM_I915")
    firmware_display = ("SYSFB_SIMPLEFB", "DRM_SIMPLEDRM", "ACPI_BGRT", "FRAMEBUFFER_CONSOLE_DEFERRED_TAKEOVER")
    if pc:
        set_config(*(flag for option in firmware_display for flag in ("-e", option)), "-d", "LOGO")
    if virt:
        set_config("-e", "PCI", "-e", "EFI", "-e", "EFI_STUB", "-e", "VIRTIO_PCI",
                   "-e", "VIRTIO_MMIO", "-e", "VIRTIO_BLK", "-e", "SCSI", "-e", "BLK_DEV_SD",
                   "-e", "SCSI_VIRTIO", "-e", "VIRTIO_NET", "-e", "VIRTIO_CONSOLE",
                   "-e", "DRM", "-m", "DRM_VIRTIO_GPU", "-e", "DEVTMPFS", "-e", "BLK_DEV_INITRD",
                   "-e", "EXT4_FS", "-e", "SERIAL_8250_CONSOLE" if target["arch"] == "x86"
                   else "SERIAL_AMBA_PL011_CONSOLE")
    set_config("-d", "AUTOFDO_CLANG", "-d", "LTO_CLANG_FULL")
    # Resident-footprint policy. Everything here is data in targets.json so a flavor can
    # opt back in without touching code. See README "Memory footprint policy".
    set_config("-d", "LATENCYTOP", "-d", "KALLSYMS_ALL", "-d", "LIVEPATCH",
               "-d", "PRINTK_INDEX", "-d", "BOOT_PRINTK_DELAY")
    # LATENCYTOP selects KALLSYMS_ALL and SCHEDSTATS, so it has to be cleared in the same
    # pass; KALLSYMS_ALL is what makes perf lose data symbols, and it is the single largest
    # saving available (1.4 MiB of .rodata on virt-x86_64).
    if not target.get("schedstats", False):
        set_config("-d", "SCHEDSTATS")
    else:
        set_config("-e", "SCHEDSTATS")
    if not target.get("dynamic_debug", False):
        set_config("-d", "DYNAMIC_DEBUG")
    if not target.get("ikconfig", True):
        set_config("-d", "IKCONFIG", "-d", "IKCONFIG_PROC")
    if not target.get("init_on_alloc", True):
        set_config("-d", "INIT_ON_ALLOC_DEFAULT_ON")
    for option, key in (("LOG_BUF_SHIFT", "log_buf_shift"), ("NR_CPUS", "nr_cpus")):
        if key in target:
            set_config("--set-val", option, str(target[key]))
    if "hz" in target:
        set_config(*[flag for hz in (100, 250, 300, 1000)
                     for flag in ("-e" if hz == target["hz"] else "-d", f"HZ_{hz}")])
    set_config("-d", "HZ_PERIODIC", "-d", "NO_HZ_FULL", "-e", "NO_HZ_IDLE")
    # Bridge uses rootless OCI namespaces and a private ELF interpreter table.
    set_config("-e", "NAMESPACES", "-e", "USER_NS", "-e", "PID_NS", "-e", "NET_NS",
               "-e", "IPC_NS", "-e", "UTS_NS", "-e", "SECCOMP", "-e", "SECCOMP_FILTER",
               "-e", "FUTEX", "-e", "BINFMT_MISC", "-m", "NTSYNC")
    set_config("-e", "KSM", "-e", "PSI", "-d", "PSI_DEFAULT_DISABLED")
    set_config("-d", "PREEMPT_NONE", "-d", "PREEMPT_VOLUNTARY", "-d", "PREEMPT_LAZY",
               "-d", "PREEMPT_RT", "-e", "PREEMPT", "-e", "SCHED_AUTOGROUP")
    if target["arch"] == "x86":
        set_config("-e", "IA32_EMULATION", "-d", "IA32_EMULATION_DEFAULT_DISABLED")
        set_config("-d", "UNWINDER_FRAME_POINTER", "-d", "UNWINDER_GUESS", "-e", "UNWINDER_ORC")
    # Module loading: sign every module with the release key and store them zstd-compressed.
    # ZSTD_DECOMPRESS is already built in everywhere, so in-kernel decompression is free and
    # keeps initramfs generators from needing their own zstd support.
    signing_key = module_signing_key(kernel, obj, target, name) if target.get("module_signing") else None
    # EC NIST P-384 with sha384 by default: the signature trailer is ~380 B smaller per
    # module than RSA-4096/sha256 once zstd-compressed, and verifying an ECDSA-P384 signature
    # is cheaper at load than an RSA-4096 one. CRYPTO_RSA stays resident regardless, because
    # MODULE_SIG selects SYSTEM_DATA_VERIFICATION, which selects it.
    # sha384 is the only hash every supported source allows next to an EC key: 6.50 onwards
    # MODULE_SIG_KEY_TYPE_ECDSA depends on !(MODULE_SIG_SHA256 || MODULE_SIG_SHA3_256), and
    # Kconfig would silently fall back to RSA. A flavor can still pick rsa/sha256.
    signing_type = target.get("module_sig_key_type", "ECDSA")
    signing_hash = target.get("module_sig_hash", "sha384")
    if signing_key:
        # MODULE_SIG_FORCE stays off: out-of-tree modules built locally (DKMS) are unsigned,
        # and lockdown integrity already requires a valid signature when it is active.
        # The hashes are a choice, so clear the alternatives: scripts/config writes the lines
        # and olddefconfig would otherwise keep whichever member the base config selected.
        wanted_hash = f"MODULE_SIG_{signing_hash.upper()}"
        set_config("-e", "MODULE_SIG", "-e", "MODULE_SIG_ALL", "-d", "MODULE_SIG_FORCE",
                   "-e", f"MODULE_SIG_KEY_TYPE_{signing_type}",
                   *(option for option in MODULE_SIG_HASHES
                     for option in ("-e" if option == wanted_hash else "-d", option)),
                   "--set-str", "MODULE_SIG_KEY", signing_key)
    else:
        set_config("-d", "MODULE_SIG", "-d", "MODULE_SIG_ALL", "--set-str", "MODULE_SIG_KEY", "")
    # Module unload stays on everywhere: it is the only way a rarely used driver gives its
    # memory back at runtime. TRIM_UNUSED_KSYMS is deliberately never enabled because it
    # breaks out-of-tree (DKMS) modules, which are built against the full export table.
    set_config("-e", "MODULE_UNLOAD", "-d", "TRIM_UNUSED_KSYMS")
    if target.get("module_compression", "zstd") == "zstd":
        options = ["-d", "MODULE_COMPRESS_NONE", "-d", "MODULE_COMPRESS_GZIP",
                   "-d", "MODULE_COMPRESS_XZ", "-e", "MODULE_COMPRESS_ZSTD",
                   "-e", "MODULE_DECOMPRESS"]
        if re.search(r"^config MODULE_COMPRESS_ALL\b", (kernel / "kernel/module/Kconfig").read_text(), re.M):
            # Compressed module installation is gated on this option from 6.7 onwards.
            options += ["-e", "MODULE_COMPRESS", "-e", "MODULE_COMPRESS_ALL"]
        set_config(*options)
    # Boot-image compression: the zstd decompressor is already resident on every target that
    # can select an image compressor, so this only changes the on-disk image and the boot path.
    if target.get("kernel_compression") == "zstd":
        set_config("-d", "KERNEL_GZIP", "-d", "KERNEL_LZ4", "-d", "KERNEL_LZMA", "-d", "KERNEL_XZ",
                   "-e", "KERNEL_ZSTD")
    if re.search(r"^config SCHED_BORE\b", (kernel / "init/Kconfig").read_text(), re.M):
        set_config("-e", "SCHED_BORE")
    if not gcc:
        set_config("-e", "LTO_CLANG_THIN_DIST", "-d", "LTO_NONE")
        effective = normalize()
        if effective.get("LTO_CLANG_THIN_DIST") != "y":
            set_config("-e", "LTO_CLANG_THIN", "-d", "LTO_NONE")
    else:
        set_config("-e", "LTO_NONE", "-d", "LTO_CLANG_THIN", "-d", "LTO_CLANG_THIN_DIST")
    effective = normalize()
    if effective.get("BCACHEFS_FS") != "m" or effective.get("BCACHEFS_QUOTA") != "y":
        raise SystemExit(f"{name}: Bcachefs and its quota support are required")
    for module in required_modules:
        if effective.get(module) != "m":
            raise SystemExit(f"{name}: CONFIG_{module}=m is required")
    if effective.get(other_ntfs) in {"y", "m"}:
        raise SystemExit(f"{name}: CONFIG_{other_ntfs} must be disabled")
    if target["arch"] == "arm64" and effective.get("KVM") != "y":
        raise SystemExit(f"{name}: CONFIG_KVM=y is required")
    if name == "orangepi-rv2" and any(effective.get(key) != "y" for key in ("FS_ENCRYPTION", "FS_VERITY", "NFSD_V4")):
        raise SystemExit(f"{name}: fscrypt, fs-verity and NFSv4 server support are required")
    missing = [key for key in bcachefs_dependencies if effective.get(key) not in {"y", "m"}]
    if missing:
        raise SystemExit(f"{name}: missing Bcachefs kernel features: {', '.join(missing)}")
    if effective.get("TRANSPARENT_HUGEPAGE") != "y" or effective.get("TRANSPARENT_HUGEPAGE_MADVISE") != "y":
        raise SystemExit(f"{name}: transparent huge pages must default to madvise")
    if effective.get("NO_HZ_IDLE") != "y":
        raise SystemExit(f"{name}: tickless idle is required (CONFIG_NO_HZ_IDLE=y)")
    if has_dmem and effective.get("CGROUP_DMEM") != "y":
        raise SystemExit(f"{name}: CONFIG_CGROUP_DMEM=y is required")
    for option in ("CGROUPS", "CGROUP_SCHED", "FAIR_GROUP_SCHED", "KSM", "PSI", "PREEMPT", "SCHED_AUTOGROUP", "BLK_CGROUP", "BLK_DEV_THROTTLING",
                   "BPF_SYSCALL", "BPF_JIT", "ZRAM_WRITEBACK", "ZSWAP_SHRINKER_DEFAULT_ON"):
        if effective.get(option) != "y":
            raise SystemExit(f"{name}: CONFIG_{option}=y is required")
    if effective.get("PSI_DEFAULT_DISABLED") == "y":
        raise SystemExit(f"{name}: pressure stall accounting must be active by default")
    if target["arch"] == "x86" and effective.get("UNWINDER_ORC") != "y":
        raise SystemExit(f"{name}: CONFIG_UNWINDER_ORC=y is required")
    if effective.get(symbol) != "y" or effective.get("DEFAULT_TCP_CONG") != f'"{algorithm}"':
        raise SystemExit("BBRv3 was not built in as the default TCP congestion control")
    for option in ("USER_NS", "PID_NS", "NET_NS", "IPC_NS", "UTS_NS", "SECCOMP_FILTER",
                   "FUTEX", "BINFMT_MISC"):
        if effective.get(option) != "y":
            raise SystemExit(f"{name}: CONFIG_{option}=y is required for rootless containers")
    if target["arch"] == "x86" and effective.get("IA32_EMULATION") != "y":
        raise SystemExit(f"{name}: 32-bit x86 compatibility missing")
    if effective.get("NTSYNC") not in ("m", "y"):
        raise SystemExit(f"{name}: NTSYNC support missing")
    missing_crypto = [f"CONFIG_{key}" for key in crypto if effective.get(key) != "y"]
    if missing_crypto:
        raise SystemExit(f"{name}: required crypto options are not built in: {', '.join(missing_crypto)}")
    # Footprint invariants: catch a vendor or upstream config that re-enables a dropped
    # option through a select, and make sure the compression codecs stay in the kernel.
    forbidden = ["LATENCYTOP", "KALLSYMS_ALL", "TRIM_UNUSED_KSYMS", "DEBUG_INFO"]
    if not target.get("schedstats", False):
        forbidden.append("SCHEDSTATS")
    if not target.get("dynamic_debug", False):
        forbidden.append("DYNAMIC_DEBUG")
    if not target.get("ikconfig", True):
        forbidden.append("IKCONFIG")
    if not target.get("init_on_alloc", True):
        forbidden.append("INIT_ON_ALLOC_DEFAULT_ON")
    unexpected = [option for option in forbidden if effective.get(option) in {"y", "m"}]
    for option, key in (("LOG_BUF_SHIFT", "log_buf_shift"), ("NR_CPUS", "nr_cpus"), ("HZ", "hz")):
        if key in target and effective.get(option) != str(target[key]):
            unexpected.append(f"{option}={target[key]}")
    if unexpected:
        raise SystemExit(f"{name}: footprint policy violated by {', '.join(unexpected)}")
    if signing_key and (effective.get("MODULE_SIG_ALL") != "y"
                        or effective.get("MODULE_SIG_KEY") != f'"{signing_key}"'):
        raise SystemExit(f"{name}: module signing is not using {signing_key}")
    if signing_key:
        # A base config that keeps MODULE_SIG_SHA256 selected silently voids the ECDSA
        # choice, and Kbuild then builds an RSA key into the kernel while the modules are
        # signed with the EC one. Check the effective values, not the requested ones.
        if effective.get(f"MODULE_SIG_KEY_TYPE_{signing_type}") != "y":
            raise SystemExit(f"{name}: module signing key type is not {signing_type}")
        if effective.get("MODULE_SIG_HASH") != f'"{signing_hash}"':
            raise SystemExit(f"{name}: modules are not signed with {signing_hash}")
    # Codecs are additive here: dropping one saves ~37 KiB and breaks formats users rely on.
    for option in ("ZLIB_INFLATE", "XZ_DEC", "LZ4_DECOMPRESS", "LZO_DECOMPRESS", "ZSTD_DECOMPRESS",
                   "DECOMPRESS_GZIP", "DECOMPRESS_ZSTD", "RD_ZSTD", "SQUASHFS_ZSTD"):
        if option in effective and effective[option] not in {"y", "m"}:
            raise SystemExit(f"{name}: compression codec CONFIG_{option} disappeared")
    if target.get("module_compression", "zstd") == "zstd" and effective.get("MODULE_COMPRESS_ZSTD") != "y":
        raise SystemExit(f"{name}: modules are not configured for zstd compression")
    if target.get("kernel_compression") == "zstd" and effective.get("KERNEL_ZSTD") != "y":
        raise SystemExit(f"{name}: the kernel image is not configured for zstd compression")
    if pc:
        for option in firmware_display:
            if effective.get(option) != "y":
                raise SystemExit(f"{name}: CONFIG_{option}=y is required for firmware display handoff")
        if effective.get("LOGO") == "y":
            raise SystemExit(f"{name}: disable CONFIG_LOGO to preserve the firmware splash")
    if (pc and effective.get("DRM_I915") != "m") or (
            not pc and effective.get("DRM_I915") in {"y", "m"}):
        raise SystemExit("Unexpected i915 configuration")
    if target["arch"] == "powerpc":
        check_power_drivers(effective)
    if name == "rpi" and effective.get("ARM64_4K_PAGES") != "y":
        raise SystemExit("Raspberry Pi needs a 4 KiB kernel")
    return effective


def profile(name, kind, target):
    if not target.get("profiles", True):
        return None, {}
    folder = Path(os.environ.get("UFLINUX_PROFILE_DIR", ROOT / "profiles" / name))
    path = folder / ("kernel.profdata" if kind == "pgo" else "kernel.fdata")
    metadata = folder / f"{kind}.json"
    if not path.is_file() or not metadata.is_file():
        return None, {}
    data = json.loads(metadata.read_text())
    with path.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    if data.get("source") != target["ref"] or data.get("sha256") != checksum:
        return None, {}
    return path, data


def pgo_flags(path):
    return f"UFLINUX_PGO_FLAGS=-fprofile-use={path} {kernel_pgo.COUNTER_FLAGS} -Werror=profile-instr-out-of-date"


def bolt_hook(kernel, x86, *, reuse_link=False):
    script = kernel / "scripts/link-vmlinux.sh"
    text = script.read_text()
    marker = "# For fixdep"
    if text.count(marker) != 1 or "mksysmap()" not in text:
        return False
    if reuse_link:
        link_start = '${MAKE} -f "${srctree}/scripts/Makefile.build" obj=init init/version-timestamp.o'
        if text.count(link_start) != 1:
            return False
        # The repack target reruns the image recipes against the profiled ELF.
        text = text.replace(link_start, 'if [ -z "${UFLINUX_BOLT_REPACK:-}" ]; then\n' + link_start)
        text = text.replace(marker, "fi\n\n" + marker)
    if x86:
        recipe = kernel / "arch/x86/boot/compressed/Makefile"
        recipe_text = recipe.read_text()
        relocs = "$(CMD_RELOCS) $< > $@;$(CMD_RELOCS) --abs-relocs $<"
        if recipe_text.count(relocs) != 1:
            return False
        # BOLT drops static relocations. The patched x86 rewriter leaves
        # the runtime relocation sites at their original addresses.
        recipe.write_text(recipe_text.replace(
            relocs,
            'input="$<"; if [ -f "$<.pre-bolt" ]; then input="$<.pre-bolt"; fi; '
            '$(CMD_RELOCS) "$$input" > $@;$(CMD_RELOCS) --abs-relocs "$$input"'))
    block = r'''
if [ -n "${UFLINUX_BOLT_PROFILE:-}" ]; then
    bolt_input=${VMLINUX:-vmlinux}
    rm -f "$bolt_input.pre-bolt" .uflinux-bolt-applied
    build_id=$(readelf -n "$bolt_input" | awk '/Build ID:/ {print $3; exit}')
    if [ -n "$build_id" ] && [ "$build_id" = "$UFLINUX_BOLT_BUILD_ID" ]; then
        bolt_log="$bolt_input.bolt.log"
        if llvm-bolt "$bolt_input" -o "$bolt_input.bolt" --data "$UFLINUX_BOLT_PROFILE" \
            ${UFLINUX_BOLT_X86_BUG_SIZE:+--linux-bug-entry-size="$UFLINUX_BOLT_X86_BUG_SIZE"} \
            --relocs=0 --eliminate-unreachable=0 --reorder-blocks=ext-tsp \
            --simplify-conditional-tail-calls=0 --skip-funcs=__entry_text_start,irq_entries_start \
            >"$bolt_log" 2>&1 && [ -s "$bolt_input.bolt" ] &&
            grep -Fxq 'BOLT-INFO: Linux kernel binary detected' "$bolt_log" &&
            readelf -SW "$bolt_input.bolt" | grep -F '.note.bolt_info' >/dev/null; then
            if [ -n "${UFLINUX_BOLT_X86_BUG_SIZE:-}" ]; then
                mv "$bolt_input" "$bolt_input.pre-bolt"
            fi
            mv "$bolt_input.bolt" "$bolt_input"
            # The original map was generated before BOLT moved symbols.
            mksysmap "$bolt_input" System.map
            touch .uflinux-bolt-applied
        else
            rm -f "$bolt_input.bolt"
            echo "BOLT could not optimize this Linux kernel, using the linked vmlinux" >&2
        fi
        cat "$bolt_log"
        rm -f "$bolt_log"
    else
        echo "BOLT profile build ID $UFLINUX_BOLT_BUILD_ID does not match $bolt_input (${build_id:-no build ID})" >&2
    fi
fi
'''
    script.write_text(text.replace(marker, block + "\n" + marker))
    return True


def x86_bug_entry_size(kernel, settings):
    # The x86 kernel uses relative pointers and aligns the entry to 4 bytes.
    size = 12 if settings.get("DEBUG_BUGVERBOSE") == "y" else 8
    if "#define HAVE_ARCH_BUG_FORMAT\n" in (kernel / "arch/x86/include/asm/bug.h").read_text():
        size += 4
    return size


def nvidia_modules(kernel, obj, stage_dir, output, name, target, abi, jobs):
    """Build NVIDIA's out-of-tree open kernel modules against this kernel and install them into the staged module tree.

    The install goes through the kernel's own modules_install rules, so the driver modules are
    stripped, signed with the flavor's signing key, compressed and covered by depmod exactly like
    an in-tree module. It must therefore run while the private signing key is still present.

    NVIDIA supports "the current kernel series or older", so a kernel newer than the driver shows
    up as an ordinary compile error rather than a clean refusal. The driver is a separate optional
    package, so that failure costs only this flavor's driver APK: the reason is recorded in the
    returned metadata and the staged tree is left as if the flavor had no driver, so the kernel and
    modules APKs still get packaged and published.
    """
    info = target.get("nvidia") or {}
    modules = target.get("nvidia_modules") or []
    if not modules:
        raise SystemExit(f"{name}: nvidia target lists no modules")
    url = info.get("url")
    if not url:
        # The resolver could not read the newest release, so there is nothing to build. Report the
        # reason instead of failing: the flavor still publishes its kernel and modules packages.
        reason = info.get("error") or "the flavor had no resolved NVIDIA driver release"
        return {"version": None, "ref": "", "url": None, "sha256": None, "modules": [],
                "error": f"NVIDIA open kernel modules did not build against {abi}, so {name} "
                         f"publishes without a driver package ({reason})"}
    version = str(info.get("version", "")).strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit(f"{name}: unexpected nvidia driver version {version!r}")
    record = {"version": version, "ref": info.get("ref", ""), "url": url, "sha256": None, "modules": []}
    source = output / "nvidia-open"
    if source.exists():
        shutil.rmtree(source)
    source.mkdir(parents=True)
    archive = output / "nvidia-open.tar.gz"
    directory = stage_dir / "lib/modules" / abi / "kernel/drivers/video"
    try:
        get(url, archive)
        digest = hashlib.sha256()
        with archive.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        record["sha256"] = digest.hexdigest()
        run("tar", "-xf", archive, "-C", source, "--strip-components=1", "--no-same-owner")
        if not (source / "kernel-open/Makefile").is_file():
            raise RuntimeError("NVIDIA sources have no kernel-open directory")
        # Build from the top of the tree: the source package ships no prebuilt object for the OS
        # agnostic core, so its top level Makefile has to compile src/nvidia and src/nvidia-modeset
        # and link them into kernel-open before Kbuild can build the modules themselves. The driver
        # wants the uname machine name rather than Kbuild's ARCH and maps it itself, and it falls
        # back to the first word of CONFIG_CC_VERSION_TEXT for the compiler, which for our kernel is
        # "Alpine" rather than a command, so hand it the kernel's own toolchain. Command line
        # variables are forwarded to the recursive make invocations, so kernel-open sees all of them.
        uname_arch = {"x86_64": "x86_64", "aarch64": "arm64", "riscv64": "riscv"}[target["apk"]]
        build = ["make", "-C", source, f"SYSSRC={kernel}", f"SYSOUT={obj}", f"ARCH={uname_arch}",
                 f"NV_KERNEL_MODULES={' '.join(modules)}", "INSTALL_MOD_DIR=kernel/drivers/video",
                 "CC=clang", "LD=ld.lld", "OBJDUMP=llvm-objdump", "LLVM=1", "LLVM_IAS=1", jobs]
        run(*build, "modules")
        run(*build, "modules_install", f"INSTALL_MOD_PATH={stage_dir}", "INSTALL_MOD_STRIP=1")
        for module in modules:
            # The driver splits each module into a stripped .ko and a .ko.debug holding the
            # remaining symbols; drop the debug copy (the flavor is built with
            # CONFIG_DEBUG_INFO_NONE) and keep the name and compression that module loading expects.
            (directory / f"{module}.ko.debug").unlink(missing_ok=True)
            if not (directory / f"{module}.ko.zst").is_file():
                raise RuntimeError(f"missing nvidia module {module}")
        record["modules"] = modules
    except (subprocess.CalledProcessError, OSError, RuntimeError) as error:
        reason = (f"exit status {error.returncode}" if isinstance(error, subprocess.CalledProcessError)
                  else str(error))
        record["error"] = (f"NVIDIA open kernel modules {version} did not build against {abi}, so "
                           f"{name} publishes without a driver package ({reason})")
        print(f"{name}: {record['error']}", flush=True)
        # A failed install can leave a half-populated tree behind, and modules.dep would still name
        # modules that are gone. Drop whatever was installed and have depmod rebuild the dependency
        # files from the in-tree modules alone, exactly as an in-tree modules_install would.
        if directory.is_dir():
            for leftover in directory.glob("nvidia*.ko*"):
                leftover.unlink(missing_ok=True)
        run("depmod", "-ae", "-F", str(obj / "System.map"), "-b", str(stage_dir), abi)
    finally:
        archive.unlink(missing_ok=True)
    return record


def gpu_unlock_module(kernel, obj, stage_dir, output, name, target, abi, jobs, driver):
    """Build the gpu-unlock module and generate the firmware it loads into the staged tree.

    gpu-unlock unlocks the NVIDIA boards the open driver refuses to initialise outside the datacentre
    SKUs. It is its own module, but it is only useful beside the driver and its firmware is carved out
    of one pinned driver release, so it shares the driver package and is skipped whenever the driver
    itself did not build.

    The firmware is not in the source archive: it is extracted from NVIDIA's source tarball and .run
    installer at build time, which is why those inputs and the result are cached under the output
    directory. Nothing here is fatal, either: the module is an optional extra, so a failure costs only
    the driver package and the reason is recorded in the build metadata.
    """
    info = target.get("gpu_unlock") or {}

    def skipped(reason):
        return {"version": None, "ref": "", "url": None, "sha256": None, "nvidia": None,
                "firmware": [], "error": f"gpu-unlock is missing from {name}, since {reason}"}

    if driver and driver.get("error"):
        return skipped("the NVIDIA open kernel modules did not build")
    url = info.get("url")
    if not url:
        return skipped(info.get("error") or "the flavor had no resolved gpu-unlock commit")
    version = str(info.get("version", "")).strip()
    driver_version = str(info.get("nvidia", "")).strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(r"\d+\.\d+\.\d+", driver_version):
        raise SystemExit(f"{name}: unexpected gpu-unlock record {info!r}")
    record = {"version": version, "ref": info.get("ref", ""), "url": url, "sha256": None,
              "nvidia": driver_version, "firmware": []}
    source = output / "gpu-unlock"
    if source.exists():
        shutil.rmtree(source)
    source.mkdir(parents=True)
    archive = output / "gpu-unlock.tar.gz"
    cache = output / "gpu-unlock-cache"
    inputs, assets = cache / "inputs", cache / "assets"
    # The module asks for its firmware under the driver release it was generated from, so the
    # firmware directory is named after that version rather than after gpu-unlock itself.
    firmware = stage_dir / "lib/firmware/gpu-unlock"
    licenses = stage_dir / "usr/share/licenses"
    module_dir = stage_dir / "lib/modules" / abi / "kernel/drivers/video"
    features = stage_dir / "etc/mkinitfs/features.d"
    try:
        get(url, archive)
        digest = hashlib.sha256()
        with archive.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        record["sha256"] = digest.hexdigest()
        run("tar", "-xf", archive, "-C", source, "--strip-components=1", "--no-same-owner")
        # Which files the extraction has to produce is upstream's list, not ours to duplicate.
        makefile = make_variables((source / "Makefile").read_text())
        listed = re.search(r"^FIRMWARE_FILES\s*:=\s*(.*)$", makefile, re.M)
        firmware_files = listed[1].split() if listed else []
        if not firmware_files:
            raise RuntimeError("the gpu-unlock Makefile lists no firmware files")
        inputs.mkdir(parents=True, exist_ok=True)
        for entry in info.get("inputs") or []:
            local = inputs / str(entry["filename"])
            if not local.is_file():
                get(entry["url"], local)
        # Extraction reads a 344 MB installer, so only redo it when the cache is not what this
        # commit and driver release would have produced.
        stamp = cache / ".generated"
        wanted = [assets / "NVIDIA-LICENSE"] + [assets / item for item in firmware_files]
        if (not stamp.is_file() or stamp.read_text() != f"{record['ref']} {driver_version}"
                or not all(item.is_file() for item in wanted)):
            run("make", "-C", str(source), f"INPUTS={inputs}", f"ASSETS={assets}", "firmware")
            for item in wanted:
                if not item.is_file():
                    raise RuntimeError(f"gpu-unlock generated no {item.name}")
            stamp.write_text(f"{record['ref']} {driver_version}")
        # The module's own Makefile is a wrapper around an installed kernel tree, which is what a
        # dkms build has; here the kernel rules are invoked directly, with the flavor's toolchain,
        # and its modules_install goes through them so the module is stripped, signed, compressed
        # and covered by depmod exactly like the driver and the in-tree modules.
        build = ["make", "-C", str(kernel), f"O={obj}", f"ARCH={target['arch']}", "LOCALVERSION=",
                 "CC=clang", "LD=ld.lld", "OBJDUMP=llvm-objdump", "LLVM=1", "LLVM_IAS=1",
                 f"M={source / 'kernel/gpu_unlock'}", jobs]
        run(*build, "modules")
        run(*build, "modules_install", f"INSTALL_MOD_PATH={stage_dir}", "INSTALL_MOD_STRIP=1",
            "INSTALL_MOD_DIR=kernel/drivers/video")
        if not list(module_dir.glob("gpu_unlock.ko*")):
            raise RuntimeError("gpu-unlock installed no module")
        (firmware / driver_version).mkdir(parents=True, exist_ok=True)
        for item in firmware_files:
            installed = firmware / driver_version / item
            shutil.copy2(assets / item, installed)
            os.chmod(installed, 0o644)
        record["firmware"] = firmware_files
        # mkinitfs has no nvidia feature, and it only copies firmware that belongs to a module some
        # feature pulled in, so the firmware reaches an initramfs through a feature file of its own.
        # Enabling the feature stays the administrator's choice, since the driver is usually loaded
        # later.
        features.mkdir(parents=True, exist_ok=True)
        (features / "gpu-unlock.modules").write_text("kernel/drivers/video/gpu_unlock.ko*\n")
        (features / "gpu-unlock.files").write_text("lib/firmware/gpu-unlock\n")
        for directory, files in ((licenses / "gpu-unlock", sorted((source / "licenses").glob("*.txt"))),
                                 (licenses / "gpu-unlock-firmware", [assets / "NVIDIA-LICENSE",
                                                                     source / "firmware/NOTICE.md"])):
            directory.mkdir(parents=True, exist_ok=True)
            for item in files:
                shutil.copy2(item, directory / item.name)
                os.chmod(directory / item.name, 0o644)
    except (subprocess.CalledProcessError, OSError, RuntimeError) as error:
        reason = (f"exit status {error.returncode}" if isinstance(error, subprocess.CalledProcessError)
                  else str(error))
        record["error"] = (f"gpu-unlock {version} did not build against {abi}, so {name} publishes "
                           f"without it ({reason})")
        record["firmware"] = []
        print(f"{name}: {record['error']}", flush=True)
        # Ship nothing half-built: the driver package is only made when its modules are there, and
        # firmware or feature files without the module would end up in the base kernel package.
        if module_dir.is_dir():
            for leftover in module_dir.glob("gpu_unlock.ko*"):
                leftover.unlink(missing_ok=True)
        shutil.rmtree(firmware, ignore_errors=True)
        shutil.rmtree(licenses / "gpu-unlock", ignore_errors=True)
        shutil.rmtree(licenses / "gpu-unlock-firmware", ignore_errors=True)
        for feature in ("gpu-unlock.modules", "gpu-unlock.files"):
            (features / feature).unlink(missing_ok=True)
        run("depmod", "-ae", "-F", str(obj / "System.map"), "-b", str(stage_dir), abi)
    finally:
        archive.unlink(missing_ok=True)
    return record


def external_modules(kernel, obj, stage_dir, name, target, kbuild, abi, jobs):
    """Build the out-of-tree module packages the target ships and install them into the staged tree.

    A package lives in the repository under modules/<directory> and is a normal Kbuild package: it
    is built with M= against the object tree and installed through the kernel's own modules_install
    rules, so each module is stripped, signed with the flavor's key, compressed and covered by
    depmod exactly like an in-tree module, and lands in the same package as one.

    The reason a package is out of tree at all is recorded in its README. EtherCAT is the current
    case: the IgH master is a standalone project whose natural home is not drivers/net/, so the
    tree stays free of it while the flavor still ships it.

    A failure is not fatal, the same way the NVIDIA modules are not: the kernel is still worth
    publishing, so the reason is recorded in the metadata and the omission is reported.
    """
    packages = target.get("external_modules") or []
    records = []
    for package in packages:
        directory = str(package["dir"])
        source = kernel / directory
        install_dir = str(package["install_dir"])
        module_dir = stage_dir / "lib" / "modules" / abi / install_dir
        record = {"dir": directory, "install_dir": install_dir, "modules": []}
        try:
            upstream = ROOT / directory
            if not (upstream / "Kbuild").is_file() and not (upstream / "Makefile").is_file():
                raise RuntimeError(f"{directory} holds no Kbuild package")
            # The package is part of this repository, not of the upstream archive the object tree was
            # configured from, so it goes into the kernel copy the build already made. That keeps the
            # published source archive complete and leaves the checkout free of build artifacts.
            shutil.copytree(upstream, source, dirs_exist_ok=True)
            build = [*kbuild, f"M={source}", jobs]
            run(*build, "modules")
            run(*build, "modules_install", f"INSTALL_MOD_PATH={stage_dir}", "INSTALL_MOD_STRIP=1",
                f"INSTALL_MOD_DIR={install_dir}")
            # The package keeps its own layout under the install directory, and the kernel's
            # modules_install rules rename what they sign and compress, so look for whatever arrived.
            installed = sorted(str(item.relative_to(module_dir)) for item in module_dir.rglob("*.ko*"))
            if not installed:
                raise RuntimeError("the package installed no module")
            record["modules"] = installed
            run("depmod", "-ae", "-F", str(obj / "System.map"), "-b", str(stage_dir), abi)
            run(*build, "clean")
        except (subprocess.CalledProcessError, OSError, RuntimeError) as error:
            reason = (f"exit status {error.returncode}" if isinstance(error, subprocess.CalledProcessError)
                      else str(error))
            record["error"] = (f"{directory} did not build against {abi}, so {name} publishes "
                               f"without it ({reason})")
            print(f"{name}: {record['error']}", flush=True)
            # Ship nothing half-built: a package that installed some of its modules would otherwise
            # leave a module whose partner is missing, which modprobe reports as a bad dependency.
            shutil.rmtree(module_dir, ignore_errors=True)
            run("depmod", "-ae", "-F", str(obj / "System.map"), "-b", str(stage_dir), abi)
        records.append(record)
    return records


def stage(kernel, obj, dest, name, target, kbuild, image, abi):
    boot = dest / "boot"
    boot.mkdir(parents=True)
    shutil.copy2(image, boot / f"vmlinuz-uflinux-{name}")
    shutil.copy2(obj / ".config", boot / f"config-uflinux-{name}")
    shutil.copy2(obj / "System.map", boot / f"System.map-uflinux-{name}")
    run(*kbuild, f"INSTALL_MOD_PATH={dest}", "INSTALL_MOD_STRIP=1", "modules_install")
    modules = dest / "lib/modules" / abi
    for link in ("build", "source"):
        (modules / link).unlink(missing_ok=True)
    (modules / "kernel-suffix").write_text(f"-uflinux-{name}\n")
    (modules / "vmlinuz").symlink_to(f"../../../boot/vmlinuz-uflinux-{name}")
    if name in ("x86_64", "nvidia", "nvdriver") and not list(modules.rglob("i915.ko*")):
        raise SystemExit("Missing i915 module")
    if target["arch"] == "powerpc":
        check_power_modules(modules)
    if target["arch"] not in {"x86", "powerpc"}:
        dtbs = boot / f"dtbs-uflinux-{name}"
        if not name.startswith("virt-"):
            run(*kbuild, f"INSTALL_DTBS_PATH={dtbs}", "dtbs_install")
        for pattern in target.get("dtbs", []):
            if not list(dtbs.glob(pattern)):
                raise SystemExit(f"Missing device tree: {pattern}")
        if name == "rpi":
            overlays = obj / "arch/arm64/boot/dts/overlays"
            overlay_dest = dtbs / "overlays"
            overlay_dest.mkdir(exist_ok=True)
            files = list(overlays.glob("*.dtbo"))
            if not files:
                raise SystemExit("Missing Raspberry Pi overlays")
            for overlay in files:
                shutil.copy2(overlay, overlay_dest / overlay.name)
            if (overlays / "overlay_map.dtb").exists():
                shutil.copy2(overlays / "overlay_map.dtb", overlay_dest / "overlay_map.dtb")
            readme = kernel / "arch/arm/boot/dts/overlays/README"
            if readme.exists():
                shutil.copy2(readme, overlay_dest / "README")
            shutil.copy2(image, boot / "kernel8.img")


def write_build_metadata(output, name, metadata):
    (output / "build.json").write_text(json.dumps(metadata, indent=2) + "\n")
    run("tar", "--exclude=.git", "-I", "zstd -T2", "-cf", str(output / f"source-{name}.tar.zst"),
        "-C", str(output), "kernel", "kernel.config", "build.json")


def apply_collected_bolt(output, name, target, kbuild):
    kernel, obj = output / "kernel", output / "obj"
    metadata = json.loads((output / "build.json").read_text())
    pgo, pgo_data = profile(name, "pgo", target)
    bolt, bolt_data = profile(name, "bolt", target)
    module_key = (metadata.get("module_signing_key") or "").strip('"')
    if module_key:
        # The repack relinks vmlinux, and `certs/signing_key.x509` lists the private key as a
        # prerequisite, so the key has to exist again even though it is never published.
        module_signing_key(kernel, obj, target, name)
    optimizer = shutil.which("llvm-bolt")
    if (metadata["target"] != name or metadata["source"] != target["ref"] or not metadata["pgo"]
            or not pgo or pgo_data.get("identity") != metadata["pgo_identity"]
            or pgo_data.get("sha256") != metadata.get("pgo_sha256")
            or not bolt or not bolt_data.get("build_id") or not optimizer):
        raise SystemExit(f"{name}: missing PGO build or matching BOLT inputs")
    bundled_optimizer = Path(optimizer).parent / "lib/optimizer"
    with (bundled_optimizer if bundled_optimizer.is_file() else Path(optimizer)).open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != bolt_data.get("rewriter_sha256"):
            raise SystemExit(f"{name}: llvm-bolt differs from the rewriter used to convert the trace")
    with (obj / "vmlinux.unstripped").open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != bolt_data.get("input_sha256"):
            raise SystemExit(f"{name}: the linked ELF differs from the profiled ELF")
    notes = run("readelf", "-n", str(obj / "vmlinux.unstripped"), capture=True)
    build_id = re.search(r"Build ID: ([0-9a-f]+)", notes)
    if not build_id or build_id[1] != bolt_data["build_id"]:
        raise SystemExit(f"{name}: the linked ELF build ID differs from the profiled ELF")
    if kernel_pgo.checksum(obj / ".config") != metadata["config_sha256"]:
        raise SystemExit(f"{name}: the kernel configuration changed before BOLT repack")

    x86 = target["arch"] == "x86"
    if not bolt_hook(kernel, x86, reuse_link=True):
        raise SystemExit(f"{name}: Kbuild layout changed, cannot repack the profiled kernel")
    os.environ.update(UFLINUX_BOLT_PROFILE=str(bolt), UFLINUX_BOLT_BUILD_ID=bolt_data["build_id"],
                      UFLINUX_BOLT_REPACK="1")
    if x86:
        os.environ["UFLINUX_BOLT_X86_BUG_SIZE"] = str(metadata["bolt_bug_entry_size"])
    flags = ["KCFLAGS=-O3"] if metadata["optimization"] == "-O3" else []
    image = obj / target["image"]
    jobs = f"-j{min(4, os.cpu_count() or 1)}"
    run(*kbuild, pgo_flags(pgo), *flags, jobs, image.name)
    if not (obj / ".uflinux-bolt-applied").is_file():
        raise SystemExit(f"{name}: BOLT did not rewrite the profiled kernel")

    sections = run("readelf", "-SW", str(obj / "vmlinux.unstripped"), capture=True)
    if ".note.bolt_info" not in sections:
        raise SystemExit(f"{name}: missing BOLT note after boot image regeneration")

    boot = output / "stage" / "boot"
    shutil.copy2(image, boot / f"vmlinuz-uflinux-{name}")
    shutil.copy2(obj / "System.map", boot / f"System.map-uflinux-{name}")
    module_key = (metadata.get("module_signing_key") or "").strip('"')
    if module_key:
        (obj / module_key).unlink(missing_ok=True)
    metadata["bolt"] = True
    metadata["bolt_input_sha256"] = bolt_data["input_sha256"]
    metadata["bolt_profile_sha256"] = bolt_data["sha256"]
    metadata["bolt_rewriter_sha256"] = bolt_data["rewriter_sha256"]
    metadata["omissions"].pop("BOLT", None)
    write_build_metadata(output, name, metadata)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=json.loads((ROOT / "targets.json").read_text()))
    parser.add_argument("resolved", type=Path)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--profile-build", action="store_true")
    mode.add_argument("--bolt-baseline", action="store_true")
    mode.add_argument("--pgo-build", action="store_true")
    mode.add_argument("--prepare-only", action="store_true")
    mode.add_argument("--apply-collected-bolt", action="store_true")
    args = parser.parse_args()
    name = args.target
    resolved = json.loads(args.resolved.read_text())
    target = resolved["targets"][name]
    if not target.get("profiles", True) and (args.profile_build or args.pgo_build or
                                           args.bolt_baseline or args.apply_collected_bolt):
        parser.error(f"{name} builds without PGO and BOLT")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    kernel, obj = output / "kernel", output / "obj"
    os.environ.update(KBUILD_BUILD_USER="uflinux", KBUILD_BUILD_HOST="kernel",
                      KBUILD_BUILD_TIMESTAMP="Thu Jan  1 00:00:00 UTC 1970", KBUILD_BUILD_VERSION="1",
                      SOURCE_DATE_EPOCH="0", KCONFIG_NOTIMESTAMP="1", LC_ALL="C")
    gcc = target.get("compiler") == "gcc"
    prefix = target.get("cross_compile", "")
    cc = prefix + "gcc" if gcc else "clang"
    toolchain = ([f"CROSS_COMPILE={prefix}", f"CC={cc}", "HOSTCC=gcc", "HOSTCXX=g++"]
                 if gcc else ["LLVM=1", "LLVM_IAS=1"])
    kbuild = ["make", "-C", str(kernel), f"O={obj}", f"ARCH={target['arch']}", "LOCALVERSION=", *toolchain]
    if args.apply_collected_bolt:
        apply_collected_bolt(output, name, target, kbuild)
        return
    kernel.mkdir()
    obj.mkdir()
    if target.get("checkout") == "git":
        get_tree(target, kernel)
    else:
        archive = output / "upstream.tar"
        get(target["url"], archive)
        run("tar", "-xf", str(archive), "-C", str(kernel), "--strip-components=1")
        archive.unlink()
    run("git", "init", "--quiet", cwd=kernel)

    records = {}
    for index, url in enumerate(target.get("vendor_patches", [])):
        apply_candidates(kernel, f"vendor-{index}", [url], records, required=True)
    patch_root = ROOT / "patches"
    source_patches = patch_root / f"{target['source']}-{target['arch']}"
    target_patches = patch_root / name
    for patch in sorted(source_patches.glob("*.patch")) + sorted(target_patches.glob("*.patch")):
        run("git", "apply", str(patch), cwd=kernel)
        records[patch.name] = {"sha256": hashlib.sha256(patch.read_bytes()).hexdigest()}
    if bbr_implementation(kernel) is None:
        apply_candidates(kernel, "bbrv3", target["bbr"], records, required=True)
    else:
        records["bbrv3"] = {"source": target["ref"]}
    bbr = bbr_implementation(kernel)
    if bbr is None:
        raise SystemExit("Patch did not install a verifiable BBRv3 implementation")
    apply_candidates(kernel, "bore", target["bore"], records)
    apply_candidates(kernel, "le9uo", target["le9uo"], records)
    bcachefs_source = resolved["bcachefs"]
    bcachefs_dependencies = prepare_bcachefs(kernel, bcachefs_source, target, records)
    if args.prepare_only:
        print(json.dumps(records, indent=2))
        return

    pgo, pgo_data = profile(name, "pgo", target)
    bolt, bolt_data = profile(name, "bolt", target)
    settings = configure(kernel, obj, target, name, kbuild, bbr, bcachefs_dependencies, gcc)
    flags = ["KCFLAGS=-O3"] if not target.get("disable_o3") else []
    compiler = run(cc, "--version", capture=True).splitlines()[0]
    identity = {
        "target": name, "source": target["ref"], "patches": records,
        "instrumentation_sha256": kernel_pgo.checksum(Path(kernel_pgo.__file__)),
        "exporter_sha256": kernel_pgo.checksum(Path(kernel_pgo.__file__).with_name("kernel-pgo.c")),
        "config_sha256": kernel_pgo.checksum(obj / ".config"), "compiler": compiler,
        "optimization": flags,
    }
    stale = []
    if pgo and not args.profile_build:
        recorded = pgo_data.get("identity") or {}
        stale = [key for key, value in sorted(identity.items()) if recorded.get(key) != value]
        if stale:
            print(f"{name}: the collected profile was built from another tree:", flush=True)
            for key in stale:
                print(f"  {key}: profiled {json.dumps(recorded.get(key))[:160]}\n"
                      f"  {' ' * len(key)}built    {json.dumps(identity[key])[:160]}", flush=True)
    if stale or args.profile_build:
        pgo = None
    if (args.pgo_build or args.bolt_baseline) and not pgo:
        raise SystemExit(f"{name}: the requested build requires a matching PGO profile"
                         + (f", the collected one differs in {', '.join(stale)}" if stale else ""))
    if args.profile_build or pgo:
        version = re.search(r"clang version (\d+)\.", compiler)
        if not version or int(version[1]) not in kernel_pgo.RAW_FORMATS:
            raise SystemExit(f"{name}: unsupported compiler for kernel instrumentation PGO: {compiler}")
        kernel_pgo.install(kernel, args.profile_build)
        if args.profile_build:
            if settings.get("PROC_FS") != "y":
                raise SystemExit(f"{name}: PGO collection requires PROC_FS")
            kbuild.append(f"UFLINUX_PGO_FLAGS={kernel_pgo.COLLECTION_FLAGS}")
        else:
            kbuild.append(pgo_flags(pgo))
    x86 = target["apk"] == "x86_64"
    if x86:
        bug_entry_size = x86_bug_entry_size(kernel, settings)
    if (bolt and not (args.profile_build or args.bolt_baseline) and target["apk"] in {"x86_64", "aarch64"}
            and bolt_data.get("build_id") and shutil.which("llvm-bolt") and bolt_hook(kernel, x86)):
        os.environ.update(UFLINUX_BOLT_PROFILE=str(bolt), UFLINUX_BOLT_BUILD_ID=bolt_data["build_id"])
        if x86:
            os.environ["UFLINUX_BOLT_X86_BUG_SIZE"] = str(bug_entry_size)
    for feature in ("XFS_FS", "BLK_DEV_DM", "DM_THIN_PROVISIONING"):
        if settings.get(feature) not in ("m", "y"):
            raise SystemExit(f"{name}: required storage feature {feature} is unavailable")
    compression = {
        "zram": ("ZRAM", "ZRAM_DEF_COMP", "CRYPTO_LZ4", "CRYPTO_ZSTD"),
        "zswap": ("ZSWAP", "ZSWAP_COMPRESSOR_DEFAULT", "CRYPTO_LZ4", "CRYPTO_ZSTD"),
    }
    for feature, symbols in compression.items():
        if any(key not in settings for key in symbols):
            raise SystemExit(f"{feature}: compression settings did not survive Kconfig")
    if settings["ZRAM_DEF_COMP"] != '"zstd"' or settings["ZSWAP_COMPRESSOR_DEFAULT"] != '"zstd"':
        raise SystemExit("zram and zswap must default to Zstandard")
    if "ZRAM_BACKEND_LZ4" in settings and "ZRAM_BACKEND_ZSTD" not in settings:
        raise SystemExit("Missing zram Zstandard backend")
    image = obj / target["image"]
    goals = [image.name, "modules"]
    if target["arch"] not in {"x86", "powerpc"} and not name.startswith("virt-"):
        goals.append("dtbs")
    jobs = f"-j{min(4, os.cpu_count() or 1)}"
    omissions = {}
    try:
        run(*kbuild, *flags, jobs, *goals)
    except subprocess.CalledProcessError:
        if not flags or pgo or args.profile_build:
            raise
        print("Build failed at -O3, retrying with Kbuild's optimization level", flush=True)
        (obj / ".uflinux-bolt-applied").unlink(missing_ok=True)
        run(*kbuild, jobs, *goals)
        flags = []
        omissions["O3"] = "Build succeeded only with Kbuild's optimization level"
    machine = {
        "x86_64": r"Advanced Micro Devices X86-64",
        "aarch64": r"AArch64", "riscv64": r"RISC-V", "ppc64le": r"PowerPC64",
    }[target["apk"]]
    header = run("readelf", "-h", str(obj / "vmlinux"), capture=True)
    if not re.search(rf"^\s*Machine:\s*{machine}\s*$", header, re.M):
        raise SystemExit(f"Unexpected kernel ELF machine for {target['apk']}")
    if target["apk"] == "ppc64le" and not re.search(r"^\s*Data:.*little endian", header, re.M):
        raise SystemExit("PPC64LE kernel ELF is not little-endian")
    abi = run(*kbuild, "-s", "kernelrelease", capture=True).strip()
    stage(kernel, obj, output / "stage", name, target, kbuild, image, abi)
    bcachefs = build_bcachefs(kernel, obj, output / "stage", bcachefs_source, kbuild, abi, jobs)
    driver = nvidia_modules(kernel, obj, output / "stage", output, name, target, abi, jobs) if target.get("nvidia_open") else None
    nvdriver_record = (nvdriver.build_modules(kernel, obj, output / "stage", output, target, abi, jobs)
                       if target.get("nvdriver_modules") else None)
    unlock = (gpu_unlock_module(kernel, obj, output / "stage", output, name, target, abi, jobs, driver)
              if target.get("gpu_unlock") else None)
    external = (external_modules(kernel, obj, output / "stage", name, target, kbuild, abi, jobs)
                if target.get("external_modules") else None)
    module_key = (settings.get("MODULE_SIG_KEY") or '""').strip('"')
    if settings.get("MODULE_SIG_ALL") == "y" and module_key:
        # Publish the certificate modules are signed against. The private key stays in the
        # object tree only while a BOLT repack still needs it, so it never reaches an artifact.
        # The per-flavor name keeps the file out of apk's way when two kernels share a root.
        certificate = obj / "certs" / "signing_key.x509"
        if not certificate.is_file():
            raise SystemExit(f"{name}: module signing produced no certificate")
        shutil.copy2(certificate, output / "stage" / "boot" / f"module-cert-uflinux-{name}.x509")
        (obj / module_key).unlink(missing_ok=True)
    shutil.copy2(obj / ".config", output / "kernel.config")
    if args.profile_build or args.bolt_baseline:
        unstripped = obj / "vmlinux.unstripped"
        if args.bolt_baseline and not unstripped.is_file():
            raise SystemExit(f"{name}: missing the unstripped ELF needed for BOLT")
        shutil.copy2(unstripped if unstripped.is_file() else obj / "vmlinux", output / "vmlinux")
        if args.profile_build:
            kernel_pgo.elf_regions(output / "vmlinux")
    bolt_applied = (obj / ".uflinux-bolt-applied").exists()
    if not pgo:
        omissions["PGO"] = ("Collected profile built from another tree: " + ", ".join(stale)
                            if stale else "No matching UFlinux instrumentation profile")
    if not bolt_applied:
        omissions["BOLT"] = "No compatible Linux kernel rewriter or exact matching profile, or BOLT failed"
    if settings.get("LTO_CLANG_THIN_DIST") != "y":
        omissions["Distributed ThinLTO"] = "Unavailable in the effective Kconfig"
    if settings.get("LRU_GEN_ENABLED") != "y":
        omissions["MGLRU"] = "No MGLRU boot-default support in the effective Kconfig"
    if driver and driver.get("error"):
        omissions["NVIDIA open driver"] = driver["error"]
    if nvdriver_record and nvdriver_record.get("error"):
        omissions["NVDRIVER"] = nvdriver_record["error"]
    if unlock and unlock.get("error"):
        omissions["NVIDIA gpu-unlock"] = unlock["error"]
    for package in external or []:
        if package.get("error"):
            omissions[package["dir"]] = package["error"]
    ttm_source = kernel / "drivers/gpu/drm/ttm/ttm_bo.c"
    ttm = ttm_source.read_text() if ttm_source.is_file() else ""
    dmem = settings.get("CGROUP_DMEM") == "y"
    metadata = {"target": name, "dmem": dmem,
                "ttm_vram_protection": dmem and "dmem_cgroup_below_low" in ttm and
                    "dmem_cgroup_get_common_ancestor" in ttm, "arch": target["apk"], "version": target["version"],
                "source": target["ref"], "source_url": target["url"], "abi": abi, "patches": records,
                "pgo": bool(pgo), "pgo_instrumented": args.profile_build, "bolt": bolt_applied, "omissions": omissions,
                "bbrv3": bbr[0], "mglru": settings.get("LRU_GEN_ENABLED") == "y",
                "lto": next((key for key in ("LTO_CLANG_THIN_DIST", "LTO_CLANG_THIN") if settings.get(key) == "y"), "none"),
                "optimization": "-O3" if flags else "Kbuild default",
                "config_sha256": hashlib.sha256((obj / ".config").read_bytes()).hexdigest(),
                "module_signing_key": module_key,
                "compiler": compiler, "pgo_identity": identity, "bcachefs": bcachefs,
                "pgo_sha256": pgo_data["sha256"] if pgo else None}
    if driver:
        metadata["nvidia"] = driver
    if nvdriver_record:
        metadata["nvdriver"] = nvdriver_record
    if unlock:
        metadata["gpu_unlock"] = unlock
    if args.bolt_baseline and x86:
        metadata["bolt_bug_entry_size"] = bug_entry_size
    write_build_metadata(output, name, metadata)


if __name__ == "__main__":
    main()

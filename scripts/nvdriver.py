#!/usr/bin/env python3
"""Build and package NVDRIVER without running the vendor's system installer."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tempfile

ROOT = Path(__file__).resolve().parents[1]
INSTALL_DIR = Path("kernel/drivers/video")
PROJECT = "https://github.com/nvdriver/nvdriver"
PRE_GSP = ("gm20x", "gp100", "gp10x", "gv100")
PACKAGES = ("linux-uflinux-nvdriver-driver", "uflinux-nvdriver", "uflinux-nvdriver-firmware-pre-gsp")
CONFLICTS = ("uflinux-nvidia", "uflinux-nvidia-libs", "uflinux-nvidia-utils",
             "uflinux-nvidia-firmware", "uflinux-nvidia-opencl")


def run(*args, **kwargs):
    return sp.run(args, check=True, text=True, **kwargs)


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download(source, dest):
    run("curl", "--fail", "--location", "--retry", "4", "--silent", "--show-error",
        "--output", dest, source["url"])
    if checksum(dest) != source["sha256"]:
        raise ValueError(f"NVDRIVER input checksum differs for {dest.name}")


def unpack(record, work, name):
    archive = work / f"{name}.tar"
    tree = work / name
    tree.mkdir()
    download(record, archive)
    run("tar", "-xf", archive, "-C", tree, "--strip-components=1", "--no-same-owner")
    archive.unlink()
    return tree


def build_modules(kernel, obj, stage, output, target, abi, jobs):
    info = target["nvdriver"]
    if "error" in info:
        return info
    destination = stage / "lib/modules" / abi / INSTALL_DIR
    try:
        with tempfile.TemporaryDirectory(dir=output, prefix="nvdriver-") as temporary:
            work = Path(temporary)
            source = unpack(info, work, "source")
            sysroot = work / "rust"
            for name, artifact in info["toolchain"].items():
                tree = unpack(artifact, work, name)
                run("sh", tree / "install.sh", f"--prefix={sysroot}", "--disable-ldconfig")
                shutil.rmtree(tree)
            make = ["make", "-C", source, jobs, "LLVM=1", "NV_RS_ARCH=x86_64",
                    f"RUSTC={sysroot}/bin/rustc", f"KERNEL_UNAME={abi}",
                    f"KERNEL_SOURCES={kernel}", f"KERNEL_OUTPUT={obj}"]
            run(*make, "modules_install", f"INSTALL_MOD_PATH={work / 'staging'}",
                f"INSTALL_MOD_DIR={INSTALL_DIR}", "INSTALL_MOD_STRIP=1")
            installed = work / "staging/lib/modules" / abi / INSTALL_DIR
            modules = target["nvdriver_modules"]
            files = [installed / f"{name}.ko.zst" for name in modules]
            for path in files:
                if not path.is_file():
                    raise ValueError(f"the build did not install {path.name}")
            destination.mkdir(parents=True, exist_ok=True)
            for path in files:
                shutil.copy2(path, destination / path.name)
            run("depmod", "-ae", "-F", obj / "System.map", "-b", stage, abi)
        return {key: info[key] for key in ("version", "ref", "sha256", "rust", "userspace_version")} | {
            "modules": modules, "firmware_ref": info["firmware"]["ref"],
        }
    except (OSError, ValueError, sp.CalledProcessError) as error:
        for path in destination.glob("nvidia_rs*.ko*"):
            path.unlink()
        run("depmod", "-ae", "-F", obj / "System.map", "-b", stage, abi)
        return {"error": f"NVDRIVER did not build against {abi} ({error})"}


def install_file(source, destination, mode=0o644):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(mode)


def library(source, destination):
    install_file(source, destination, 0o755)
    dynamic = run("readelf", "-d", source, stdout=sp.PIPE).stdout
    soname = re.search(r"\(SONAME\).*\[([a-zA-Z0-9._+-]+)\]", dynamic)
    if soname and soname[1] != source.name:
        alias = destination.with_name(soname[1])
        alias.symlink_to(source.name)


def stage_userspace(work, upstream, vendor, info, root, pre_gsp):
    version = info["userspace_version"]
    lib = root / "usr/lib"
    required = ("cuda", "nvidia-ml", "nvidia-ptxjitcompiler", "nvidia-glcore", "nvidia-eglcore",
                "nvidia-glsi", "EGL_nvidia", "GLX_nvidia", "GLESv2_nvidia", "nvidia-allocator",
                "nvidia-encode", "nvcuvid", "nvidia-opencl")
    for name in required:
        if not (vendor / f"lib{name}.so.{version}").is_file():
            raise ValueError(f"NVIDIA {version} is missing the required lib{name} library")
    # The vendor archive is flat. Copy its driver libraries, leaving Mesa, system
    # GL dispatch files, and the stock NVIDIA driver utilities to their owners.
    for source in sorted(vendor.glob("lib*.so.*")):
        if source.name.startswith(("libnvidia-", "libcuda.", "libnvcuvid.", "libnvoptix.",
                                   "libEGL_nvidia.", "libGLX_nvidia.", "libGLESv1_CM_nvidia.",
                                   "libGLESv2_nvidia.")) and not source.name.startswith(
                                       ("libnvidia-pkcs11.so", "libnvidia-gtk", "libnvidia-sandboxutils")):
            library(source, lib / source.name)
    aliases = {"cuda": 1, "nvidia-ml": 1, "nvidia-encode": 1, "nvcuvid": 1,
               "nvidia-ptxjitcompiler": 1, "nvidia-nvvm": 4}
    for name, major in aliases.items():
        (lib / f"lib{name}.so").symlink_to(f"lib{name}.so.{major}")
    library(vendor / f"libvdpau_nvidia.so.{version}", lib / "vdpau" / f"libvdpau_nvidia.so.{version}")
    (lib / "gbm").mkdir()
    (lib / "gbm/nvidia-drm_gbm.so").symlink_to("../libnvidia-allocator.so.1")
    for name in ("nvidia-smi", "nvidia-cuda-mps-control", "nvidia-cuda-mps-server"):
        install_file(vendor / name, root / "usr/bin" / name, 0o755)
    if (vendor / "nvoptix.bin").is_file():
        install_file(vendor / "nvoptix.bin", root / "usr/share/nvidia/nvoptix.bin")
    for name, destination in {
        "10_nvidia.json": "usr/share/glvnd/egl_vendor.d/10_nvidia.json",
        "nvidia_icd.json": "usr/share/vulkan/icd.d/nvidia_icd.json",
        "nvidia_layers.json": "usr/share/vulkan/implicit_layer.d/nvidia_layers.json",
        "nvidia.icd": "etc/OpenCL/vendors/nvidia.icd",
    }.items():
        install_file(vendor / name, root / destination)
    for pattern in ("*_nvidia_wayland*.json", "*_nvidia_gbm.json", "*_nvidia_xcb.json", "*_nvidia_xlib.json"):
        for source in vendor.glob(pattern):
            install_file(source, root / "usr/share/egl/egl_external_platform.d" / source.name)
    licenses = root / "usr/share/licenses/uflinux-nvdriver"
    install_file(vendor / "LICENSE", licenses / "NVIDIA-LICENSE")
    install_file(upstream / "LICENSE", licenses / "NVDRIVER-LICENSE")
    install_file(work / "COPYING.chimera", licenses / "COPYING.chimera")
    run("cc", "-fPIC", "-shared", "-nodefaultlibs", "-Wl,-soname,libnvcompat.so.0",
        "-Wl,--no-as-needed", "-o", lib / "libnvcompat.so.0", work / "libnvcompat.c", "-l:libgcompat.so.0")
    # Keep the R580 nvidia-smi executable on gcompat's loader. Its ELF layout
    # makes patchelf abort when reshaping its program headers.
    binaries = [path for path in sorted((*lib.rglob("*.so*"), *(root / "usr/bin").iterdir()))
                if not path.is_symlink() and path.name not in {"libnvcompat.so.0", "nvidia-smi"}]
    run("sh", "-ec", '. "$srcdir/build-gl"; for file; do adapt_elf "$file"; done; build_dispatch; package_dispatch',
        "sh", *binaries, cwd=work, env={**os.environ, "srcdir": str(work),
                                        "builddir": str(work), "pkgdir": str(root)})

    for name, digest in info["firmware"]["images"].items():
        source = vendor / "firmware" / name
        if checksum(source) != digest:
            raise ValueError(f"{name} does not match the published firmware manifest")
        install_file(source, root / "lib/firmware/nvdriver" / version / name)
    run("python3", upstream / "tools/extract_gsp_boot_ucode.py", "--chip", "all",
        "--rm-object", vendor / "kernel-open/nvidia/nv-kernel.o_binary",
        "--out-dir", root / "lib/firmware/nvidia", cwd=upstream)
    for family in PRE_GSP:
        pack = pre_gsp / "lib/firmware/nvidia-rs" / version / f"{family}.fw"
        pack.parent.mkdir(parents=True, exist_ok=True)
        run("python3", upstream / "tools/extract_gv100_firmware.py", "--family", family,
            "--rm-object", vendor / "kernel/nvidia/nv-kernel.o_binary", "--out", pack, cwd=upstream)
        if not pack.is_file() or not pack.stat().st_size:
            raise ValueError(f"The upstream extractor produced no {family} firmware pack")
    install_file(vendor / "LICENSE", pre_gsp / "usr/share/licenses/uflinux-nvdriver-firmware-pre-gsp/NVIDIA-LICENSE")
    assets = ROOT / "scripts/nvdriver"
    install_file(assets / "70-uflinux-nvdriver.rules", root / "usr/lib/udev/rules.d/70-uflinux-nvdriver.rules")
    install_file(assets / "load", root / "usr/libexec/uflinux-nvdriver-load", 0o755)
    options = root / "usr/lib/modprobe.d/uflinux-nvdriver.conf"
    options.parent.mkdir(parents=True)
    options.write_text(f"options nvidia_rs pci_target=* runtime_engines=1 compat_chardev_major=1 uvm_sysfs_compat=1 "
                       f"gsp_abi=580 driver_version={version} unlock_nvenc_sessions=0\n"
                       "options nvidia_rs_drm modeset=1 compat_drm_name=1\n")


def package(output, abi, release, revision, key):
    target = json.loads((output / "resolved.json").read_text())["targets"]["nvdriver"]
    info = target["nvdriver"]
    metadata_path = output / "build.json"
    metadata = json.loads(metadata_path.read_text())
    driver = metadata["nvdriver"]
    if "error" in driver:
        return
    version = f"{driver['version']}-r{revision}"
    prefix = "linux-uflinux-nvdriver"
    driver_package = f"{prefix}-driver"
    firmware_package = "uflinux-nvdriver-firmware-pre-gsp"
    apk = output / "apk-zstd"
    try:
        if "vaapi" not in info:
            raise ValueError("resolve NVDRIVER inputs again to include the VA-API sources")
        with tempfile.TemporaryDirectory(dir=output, prefix="nvdriver-packaging-") as temporary:
            work = Path(temporary)
            run("apk", "add", "--no-progress", "alpine-sdk", "gcompat", "libx11-dev", "libxext-dev",
                "meson", "patchelf", "samurai", "curl", "clang23", "compiler-rt", "lld23", "llvm23",
                "gst-plugins-bad-dev", "libdrm-dev", "libva-dev", "mesa-dev")
            upstream = unpack(info, work, "source")
            unpack(info["glvnd"], work, "libglvnd-1.7.0")
            vaapi = unpack(info["vaapi"]["driver"], work, "nvidia-vaapi-driver")
            headers = unpack(info["vaapi"]["headers"], work, "nv-codec-headers")
            for name, helper in info["compatibility"].items():
                download(helper, work / name)
            installer = work / "NVIDIA.run"
            download(info["installer"], installer)
            vendor = work / "vendor"
            run("sh", installer, "--extract-only", "--target", vendor, cwd=work)
            installer.unlink()
            root, pre_gsp, modules = (work / name for name in ("userspace", "pre-gsp", "modules"))
            stage_userspace(work, upstream, vendor, info, root, pre_gsp)
            run("sh", "-ec", '''
                . "$1/build-vaapi"
                build_vaapi "$2" "$3" "$1/vaapi-build"
                package_vaapi "$2" "$3" "$1/vaapi-build" "$4" uflinux-nvdriver
            ''', "sh", work, vaapi, headers, root)
            for module in driver["modules"]:
                relative = Path("lib/modules") / abi / INSTALL_DIR / f"{module}.ko.zst"
                install_file(output / "stage" / relative, modules / relative)
            install_file(upstream / "LICENSE", modules / f"usr/share/licenses/{driver_package}/LICENSE")
            if (upstream / "NOTICE.txt").is_file():
                install_file(upstream / "NOTICE.txt", modules / f"usr/share/licenses/{driver_package}/NOTICE.txt")
            packages = (
                (driver_package, modules, "MIT", f"kmod {prefix}-modules={release}", "NVDRIVER kernel modules"),
                (firmware_package, pre_gsp, "LicenseRef-NVIDIA", "", "NVDRIVER Maxwell, Pascal and Volta firmware"),
                ("uflinux-nvdriver", root, "LicenseRef-NVIDIA AND MIT AND BSD-2-Clause",
                 " ".join((f"{prefix}={release}", f"{driver_package}={version}", f"{firmware_package}={version}",
                           "gcompat", "eudev", "libx11", "libxext", "libxcb", "libdrm", "mesa-gbm",
                           "wayland-libs-client", "wayland-libs-server", "libcrypto3", "libgcc",
                           "libva", "mesa-egl", "so:libgstcodecparsers-1.0.so.0",
                           *(f"!{name}" for name in CONFLICTS))), "NVDRIVER userspace and GSP firmware"),
            )
            files = []
            for name, tree, license_name, dependencies, description in packages:
                path = work / f"{name}-{version}.apk"
                command = [apk, "mkpkg", "--xattrs=no", "--files", tree, "--compression", "zstd:9",
                           "--sign-key", key, "--info", f"name:{name}", "--info", f"version:{version}",
                           "--info", "arch:x86_64", "--info", f"description:{description}",
                           "--info", f"url:{PROJECT}", "--info", f"license:{license_name}"]
                if dependencies:
                    command.extend(("--info", f"depends:{dependencies}"))
                if name == "uflinux-nvdriver":
                    command.extend(("--info", "replaces:libva-vdpau-driver"))
                run(*command, "--output", path)
                files.append(path)
            run(apk, "verify", *files)
            for path in files:
                path.replace(output / path.name)
    except (OSError, ValueError, sp.CalledProcessError) as error:
        omit(output, metadata, version, f"NVDRIVER packages could not be built ({error})")


def omit(output, metadata, version, error):
    for name in PACKAGES:
        (output / f"{name}-{version}.apk").unlink(missing_ok=True)
    metadata["nvdriver"]["error"] = error
    metadata["omissions"]["NVDRIVER"] = error
    (output / "build.json").write_text(json.dumps(metadata, indent=2) + "\n")
    print(error, flush=True)


def verify_guest(output, abi, revision, guest, signer):
    metadata = json.loads((output / "build.json").read_text())
    driver = metadata["nvdriver"]
    if "error" in driver:
        return
    version = f"{driver['version']}-r{revision}"
    names = [f"{name}-{version}.apk" for name in PACKAGES]
    try:
        install_file(output / "apk-zstd", guest / "tmp/apk-zstd", 0o755)
        for name in names:
            install_file(output / name, guest / name)
        run("chroot", guest, "/tmp/apk-zstd", "add", *(f"/{name}" for name in names))
        run("chroot", guest, "depmod", "-a", abi)
        base = guest / "lib/modules" / abi
        dependencies = (base / "modules.dep").read_text().splitlines()
        for module in driver["modules"]:
            relative = INSTALL_DIR / f"{module}.ko.zst"
            path = base / relative
            vermagic = run("modinfo", "-F", "vermagic", path, stdout=sp.PIPE).stdout.split()
            signed_by = run("modinfo", "-F", "signer", path, stdout=sp.PIPE).stdout.strip()
            if not vermagic or vermagic[0] != abi or (signer and signed_by != signer):
                raise ValueError(f"{module} does not match the kernel ABI and signing key")
            if not any(line.startswith(f"{relative}:") for line in dependencies):
                raise ValueError(f"depmod did not find {module}")
        vendor = driver["userspace_version"]
        for relative in (
            *(f"nvidia-rs/{vendor}/{family}.fw" for family in PRE_GSP),
            *(f"nvdriver/{vendor}/gsp_{chip}.bin" for chip in ("ga10x", "tu10x")),
            *(f"nvidia/{chip}/gsp/bootloader-580.bin" for chip in ("ga102", "ad102", "gb202")),
        ):
            if not (guest / "lib/firmware" / relative).stat().st_size:
                raise ValueError(f"empty firmware {relative}")
        for relative in ("usr/lib/libcuda.so.1", "usr/lib/libnvcuvid.so.1", "usr/lib/libnvidia-ml.so.1", "usr/lib/libva.so.2",
                         "usr/lib/libEGL_nvidia.so.0", "usr/lib/gbm/nvidia-drm_gbm.so",
                         "usr/lib/uflinux-nvidia/libEGL.so.1"):
            if not (guest / relative).is_file():
                raise ValueError(f"unresolved userspace file {relative}")
        vaapi = Path("usr/lib/dri/nvidia_drv_video.so")
        installed = guest / vaapi
        if not installed.is_file() or installed.is_symlink():
            raise ValueError(f"missing native VA-API driver {vaapi}")
        symbols = run("readelf", "--dyn-syms", "--wide", installed, stdout=sp.PIPE).stdout
        if not any(line.endswith(" __vaDriverInit_1_0") for line in symbols.splitlines()):
            raise ValueError(f"missing libva entry point in {vaapi}")
        run("chroot", guest, "/lib/ld-musl-x86_64.so.1", "--list", f"/{vaapi}")
        # gcompat needs /proc/self/exe. Run the command in the boot test.
        if not os.access(guest / "usr/bin/nvidia-smi", os.X_OK):
            raise ValueError("missing executable nvidia-smi")
    except (OSError, ValueError, sp.CalledProcessError) as error:
        omit(output, metadata, version, f"NVDRIVER failed the package installation check ({error})")
    finally:
        for name in (*names, "tmp/apk-zstd"):
            (guest / name).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("package", "verify"):
        command = commands.add_parser(name)
        command.add_argument("output", type=Path)
        command.add_argument("abi")
        command.add_argument("revision")
        if name == "package":
            command.add_argument("release")
            command.add_argument("key", type=Path)
        else:
            command.add_argument("guest", type=Path)
            command.add_argument("signer")
    arguments = vars(parser.parse_args())
    action = arguments.pop("command")
    (package if action == "package" else verify_guest)(**arguments)

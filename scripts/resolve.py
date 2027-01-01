#!/usr/bin/env python3
"""Resolve moving upstream inputs once for the entire release matrix."""

import argparse
import gzip
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import tarfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
ALPINE = "https://cdn.alpinelinux.org"
API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
KERNEL_GIT = "https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git"
PLATFORMS = {"x86_64": "amd64", "aarch64": "arm64", "ppc64le": "ppc64le", "riscv64": "riscv64"}
LLVM_APT_CODENAME = "resolute"
BCACHEFS_RELEASES = "https://evilpiepirate.org/bcachefs-tools/"


RETRYABLE = (408, 429, 500, 502, 503, 504)


def contents_url(url):
    """The authenticated API address for one raw-host file, or None when no token can serve it.

    The raw host answers an anonymous reader out of the connection budget of the
    runner's shared IP, so it returns `503 Backend.max_conn reached` for as long
    as the whole matrix is asking, and no backoff we can afford outlasts that.
    The contents endpoint serves the same bytes against the token's own quota,
    which is the one a run of this size is provisioned for.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname != "raw.githubusercontent.com" or not os.getenv("GH_TOKEN"):
        return None
    parts = parsed.path.split("/", 4)
    if len(parts) != 5:
        return None
    return (f"{API}/repos/{parts[1]}/{parts[2]}/contents/{urllib.parse.quote(parts[4], safe='/')}"
            f"?ref={urllib.parse.quote(parts[3], safe='')}")


def fetch(url, *, missing=False, accept=None):
    """Read a URL, riding out the throttling and flakes a matrix run hits on shared runners."""
    headers = {"User-Agent": "uflinux-kernel-builder"}
    if accept:
        headers["Accept"] = accept
    token = os.getenv("GH_TOKEN")
    if token and urllib.parse.urlparse(url).hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if missing and error.code == 404:
                return None
            if error.code not in RETRYABLE or attempt == 4:
                mirror = contents_url(url)
                if mirror is None or error.code not in RETRYABLE:
                    raise
                return fetch(mirror, missing=missing, accept="application/vnd.github.raw")
            # A throttle says how long to wait; anything else backs off on our own.
            asked = error.headers.get("Retry-After")
            delay = int(asked) if asked and asked.isdigit() else 2 ** attempt
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead):
            if attempt == 4:
                raise
            delay = 2 ** attempt
        time.sleep(min(delay, 60))


def github(path, *, missing=False):
    data = fetch(f"{API}/repos/{path}", missing=missing)
    return json.loads(data) if data is not None else None


def commit(repo, ref):
    return github(f"{repo}/commits/{urllib.parse.quote(ref, safe='')}")["sha"]


def raw(repo, ref, path):
    return f"{RAW}/{repo}/{ref}/{path}"


def tree(repo, ref, recursive=False):
    suffix = "?recursive=1" if recursive else ""
    return github(f"{repo}/git/trees/{ref}{suffix}")["tree"]


def gh_source(repo, ref):
    """Version, ref and tarball URL for a ref on GitHub, with the version read from its Makefile.

    A release candidate is a mistake for a flavor that ships a released kernel.
    """
    makefile = fetch(raw(repo, ref, "Makefile")).decode()
    parts = [re.search(rf"^{name}\s*=\s*(\d+)\s*$", makefile, re.M)[1]
             for name in ("VERSION", "PATCHLEVEL", "SUBLEVEL")]
    extra = re.search(r"^EXTRAVERSION\s*=([^\n]*)", makefile, re.M)[1].strip()
    if extra.startswith("-rc"):
        raise ValueError(f"Release candidate selected for {repo}: {ref}")
    return {"version": ".".join(parts), "ref": ref,
            "url": f"https://codeload.github.com/{repo}/tar.gz/{ref}"}


def stable():
    data = json.loads(fetch("https://www.kernel.org/releases.json"))
    version = data["latest_stable"]["version"]
    release = next(item for item in data["releases"] if item["version"] == version)
    return {"version": version, "ref": f"v{version}", "url": release["source"]}


def kernel_series(version):
    """The series a version belongs to, which is the first two numbers of it.

    A release candidate has no third number to drop and its suffix is written both ways (`7.4-rc7`
    upstream, `7.4_rc7` as a package version), so the series is read as a prefix rather than cut
    off at the last dot.
    """
    if not (match := re.match(r"\d+\.\d+", version)):
        raise ValueError(f"{version!r} is not a kernel version")
    return match[0]


def release_key(version):
    """Sort kernel versions, placing a release candidate before the release it previews."""
    version, _, candidate = version.partition("-rc")
    numbers = [int(part) for part in version.split(".")]
    numbers += [0] * (3 - len(numbers))
    return [*numbers, (1, 0) if not candidate else (0, int(candidate))]


def rc(series):
    """Newest release of one series, release candidate included.

    For a flavor whose patch set is written against a version that has not been released yet: the
    newest entry of the series is the candidate while that is all there is, and then the release,
    and then its fixes, from the moment it comes out. A target therefore names a series rather
    than a version and needs no edit when the version it was waiting for ships.

    A released entry comes from the tarball kernel.org signs, which is the one every other flavor
    already downloads. A candidate has no tarball: the source URL kernel.org's own release list
    gives for it is a cgit snapshot, and kernel.org does not generate snapshots for this repository,
    so that request answers 200 with an empty body. GitHub does have an archive of the tag, but it
    serves one for a repository this size only until its scraping limit answers 429, which is what
    broke a release build. So a candidate is fetched from the git tree kernel.org names instead,
    shallow, and the record says so, because the build then checks the tree out rather than
    unpacking it. The version keeps the candidate suffix, written `7.4_rc7`, because an APK version
    has one hyphen only, for its revision.
    """
    if not re.fullmatch(r"\d+\.\d+", series):
        raise ValueError(f"Release-candidate source must name a major.minor series, not {series!r}")
    data = json.loads(fetch("https://www.kernel.org/releases.json"))
    listed = [item for item in data["releases"]
              if item["version"] == series or item["version"].startswith(f"{series}.")
              or item["version"].startswith(f"{series}-rc")]
    if not listed:
        raise ValueError(f"kernel.org lists no release or release candidate for {series}")
    release = max(listed, key=lambda item: release_key(item["version"]))
    tag = f"v{release['version']}"
    if "-rc" not in release["version"]:
        return {"version": release["version"], "ref": tag, "url": release["source"]}
    return {"version": release["version"].replace("-rc", "_rc"), "ref": tag, "url": KERNEL_GIT,
            "checkout": "git"}


def radxa():
    repo = "radxa-pkg/linux-qcom"
    latest = github(f"{repo}/releases/latest")
    releases = [latest]
    if not any(a["name"].startswith("linux-image-radxa-dragon-q6a_") for a in latest["assets"]):
        releases = github(f"{repo}/releases?per_page=100")
    release = next(item for item in releases if not (item["draft"] or item["prerelease"])
                   and any(a["name"].startswith("linux-image-radxa-dragon-q6a_") for a in item["assets"]))
    ref = commit(repo, release["tag_name"])
    source_ref = next(item["sha"] for item in tree(repo, ref) if item["path"] == "src")
    source = gh_source("radxa/kernel", source_ref)
    branch = source["version"].rsplit(".", 1)[0].replace(".", "_")
    config = f"radxa_qcom_{branch}_defconfig"
    if fetch(raw("radxa/kernel", source_ref, f"arch/arm64/configs/{config}"), missing=True):
        source["defconfig"] = [config]
    else:
        vendor = fetch(raw(repo, ref, ".github/local/Makefile.local"), missing=True)
        rule = re.search(r"^KERNEL_DEFCONFIG\s*:?=\s*(.+)$", vendor.decode(), re.M) if vendor else None
        if not rule:
            raise ValueError("Could not resolve the Radxa Q6A vendor defconfig")
        source["defconfig"] = rule[1].split()
    source.update(recipe=ref, vendor_release=release["tag_name"])
    return source


def pi():
    repo = "raspberrypi/firmware"
    release = github(f"{repo}/releases/latest")["tag_name"]
    ref = fetch(raw(repo, release, "extra/git_hash")).decode().strip()
    if not re.fullmatch(r"[a-f0-9]{40}", ref):
        raise ValueError("Invalid Raspberry Pi firmware kernel commit")
    source = gh_source("raspberrypi/linux", ref)
    source.update(vendor_release=release)
    return source


def bcachefs():
    """Resolve the latest stable Rust Bcachefs and pin the vendored release bytes."""
    listing = fetch(BCACHEFS_RELEASES).decode()
    versions = re.findall(r'href="bcachefs-tools-(\d+\.\d+\.\d+)\.tar\.zst"', listing)
    if not versions:
        raise ValueError("No Bcachefs releases found in the upstream archive")
    version = max(versions, key=lambda version: tuple(map(int, version.split("."))))
    if tuple(map(int, version.split("."))) < (1, 40, 0):
        raise ValueError(f"Bcachefs {version} predates the Rust filesystem")
    url = f"{BCACHEFS_RELEASES}bcachefs-tools-vendored-{version}.tar.zst"
    payload = fetch(url)
    if not payload.startswith(b"\x28\xb5\x2f\xfd"):
        raise ValueError(f"Invalid vendored Bcachefs archive at {url}")
    return {"version": version, "url": url, "sha256": hashlib.sha256(payload).hexdigest()}


def nvidia_open():
    """Newest open-gpu-kernel-modules release, used by flavors that ship it as modules.

    The driver is an optional package for one flavor, so a GitHub outage or a tagging change must
    not abort resolution for the whole matrix. Anything that stops us reading the newest release is
    returned as an error record, which the build reports and the release publishes without a driver.
    """
    repo = "NVIDIA/open-gpu-kernel-modules"
    unavailable = "NVIDIA open kernel modules are unavailable, since {}"
    try:
        tag = github(f"{repo}/releases/latest")["tag_name"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"version": None, "ref": "", "url": None,
                "error": unavailable.format(f"the newest {repo} release could not be read ({error})")}
    if not re.fullmatch(r"v?\d+\.\d+\.\d+", tag):
        return {"version": None, "ref": "", "url": None,
                "error": unavailable.format(f"{repo} published an unexpected release tag {tag!r}")}
    return {"version": tag[1:] if tag.startswith("v") else tag, "ref": tag,
            "url": f"https://codeload.github.com/{repo}/tar.gz/{tag}"}


def nvdriver():
    """Resolve the driver and its desktop ABI together for the entire build."""
    repo = "nvdriver/nvdriver"
    try:
        tag = github(f"{repo}/releases/latest")["tag_name"]
        if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
            raise ValueError(f"unexpected release tag {tag!r}")
        ref = commit(repo, tag)
        url = f"https://codeload.github.com/{repo}/tar.gz/{ref}"
        baseline = fetch(raw(repo, ref, "version.mk")).decode()
        version = re.search(r"^REFERENCE_DRIVER_VERSION\s*:=\s*(580\.\d+\.\d+)\s*$",
                            baseline, re.M)
        if not version:
            raise ValueError("the release does not declare the supported R580 desktop ABI")
        version = version[1]
        rust = tomllib.loads(fetch(raw(repo, ref, "rust-toolchain.toml")).decode())["toolchain"]
        channel = rust["channel"]
        if not re.fullmatch(r"\d+\.\d+\.\d+", channel):
            raise ValueError(f"expected a numbered Rust release, got {channel!r}")
        manifest = tomllib.loads(fetch(f"https://static.rust-lang.org/dist/channel-rust-{channel}.toml").decode())
        toolchain = {}
        for component, arch in (("rustc", "x86_64-unknown-linux-musl"),
                                ("rust-std", "x86_64-unknown-none")):
            record = manifest["pkg"][component]["target"][arch]
            toolchain[component] = {"url": record["xz_url"], "sha256": record["xz_hash"]}

        firmware_release = github(f"nvdriver/nvdriver-firmware/releases/tags/linux-v{version}")
        name = f"nvidia-linux-x86_64-{version}-firmware.json"
        asset = next(item for item in firmware_release["assets"] if item["name"] == name)
        firmware_url = asset["browser_download_url"]
        contents = fetch(firmware_url)
        if asset["digest"] != f"sha256:{hashlib.sha256(contents).hexdigest()}":
            raise ValueError("the firmware manifest checksum does not match the release")
        firmware = json.loads(contents)
        installer = firmware["source"]
        installer_name = f"NVIDIA-Linux-x86_64-{version}-no-compat32.run"
        if (firmware["version"] != version or firmware["architecture"] != "x86_64"
                or installer["url"] != f"https://download.nvidia.com/XFree86/Linux-x86_64/{version}/{installer_name}"
                or not re.fullmatch(r"[a-f0-9]{64}", installer["sha256"])
                or installer["sha256"] != installer["expected_checksum"]):
            raise ValueError("the firmware manifest does not describe the matching NVIDIA installer")
        images = {Path(item["source_path"]).name: item["sha256"] for item in firmware["files"]
                  if item["type"] == "standalone" and item["source_path"].startswith("firmware/")}
        if not {"gsp_tu10x.bin", "gsp_ga10x.bin"} <= images.keys():
            raise ValueError("the firmware manifest is missing required GSP images")

        # Reuse the distribution's userspace build helpers, pinned as a unit.
        distro = "UFlinux-project/uflinux"
        distro_ref = commit(distro, "main")
        compatibility = {}
        for name in ("build-gl", "libnvcompat.c", "libnvcompat.map", "COPYING.chimera", "build-vaapi"):
            helper = raw(distro, distro_ref, f"aports/uflinux-nvidia/{name}")
            compatibility[name] = {"url": helper, "sha256": hashlib.sha256(fetch(helper)).hexdigest()}
        glvnd = "https://codeload.github.com/NVIDIA/libglvnd/tar.gz/refs/tags/v1.7.0"
        # Keep these pins in step with the distribution's uflinux-nvidia APKBUILD.
        # The codec headers must support the R580 userspace resolved above.
        vaapi = {
            "driver": {
                "url": "https://codeload.github.com/elFarto/nvidia-vaapi-driver/tar.gz/refs/tags/v0.0.19",
                "sha256": "5decce34d4ebf2640aad6d694218e985f33af6b126b70ab8616c287192d5f677",
            },
            "headers": {
                "url": "https://codeload.github.com/FFmpeg/nv-codec-headers/tar.gz/refs/tags/n13.0.19.0",
                "sha256": "86d15d1a7c0ac73a0eafdfc57bebfeba7da8264595bf531cf4d8db1c22940116",
            },
        }
        return {
            "version": tag[1:], "ref": ref, "url": url, "sha256": hashlib.sha256(fetch(url)).hexdigest(),
            "rust": channel, "toolchain": toolchain, "userspace_version": version,
            "installer": {"url": installer["url"], "sha256": installer["sha256"]},
            "firmware": {"ref": firmware_release["tag_name"], "url": firmware_url,
                         "sha256": asset["digest"].removeprefix("sha256:"), "images": images},
            "compatibility": compatibility, "compatibility_ref": distro_ref,
            "glvnd": {"url": glvnd, "sha256": hashlib.sha256(fetch(glvnd)).hexdigest()},
            "vaapi": vaapi,
        }
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        return {"error": f"NVDRIVER release inputs are unavailable ({error})"}


def make_variables(text):
    """Assignments of a Makefile with its line continuations joined, so values can be matched."""
    return re.sub(r"^\t+", "", text.replace("\\\n", " "), flags=re.M)


def gpu_unlock():
    """gpu-unlock at the current tip of main, used by the flavor that ships it as a module.

    The project has no release tags, so the branch tip is resolved to a commit and the build uses
    that commit's tarball. Like the driver, this is an optional extra for one flavor: a GitHub
    outage or a layout change is returned as an error record instead of aborting the matrix.
    """
    repo = "Zagitta/gpu-unlock"
    unavailable = "gpu-unlock is unavailable, since {}"
    try:
        ref = commit(repo, "main")
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"version": None, "ref": "", "url": None,
                "error": unavailable.format(f"the newest {repo} commit could not be read ({error})")}
    try:
        version = fetch(raw(repo, ref, "VERSION")).decode().strip()
        makefile = make_variables(fetch(raw(repo, ref, "Makefile")).decode())
        artifacts = fetch(raw(repo, ref, "firmware/fetch_artifacts.py")).decode()
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"version": None, "ref": "", "url": None,
                "error": unavailable.format(f"the {repo} sources at {ref[:12]} could not be read ({error})")}
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        return {"version": None, "ref": "", "url": None,
                "error": unavailable.format(f"{repo} has an unexpected VERSION {version!r}")}
    # The module reads firmware that the project extracts from one pinned driver release, and the
    # input URLs are pinned next to that version, so both come from the resolved tree.
    nv = re.search(r"^NV\s*:=\s*(\d+\.\d+\.\d+)\s*$", makefile, re.M)
    entries = re.findall(r'"filename":\s*((?:"[^"]*"\s*)+),\s*"url":\s*((?:"[^"]*"\s*)+)', artifacts)
    inputs = [{"filename": "".join(re.findall(r'"([^"]*)"', name)),
               "url": "".join(re.findall(r'"([^"]*)"', url))} for name, url in entries]
    if not nv or len(inputs) < 2 or any(not item["url"].startswith("https://") for item in inputs):
        return {"version": None, "ref": "", "url": None,
                "error": unavailable.format(f"{repo} at {ref[:12]} does not describe its NVIDIA inputs")}
    return {"version": version, "ref": ref, "url": f"https://codeload.github.com/{repo}/tar.gz/{ref}",
            "nvidia": nv[1], "inputs": inputs}


def alpine_root(arch):
    listing = fetch(f"{ALPINE}/latest-stable/releases/{arch}/latest-releases.yaml").decode()
    match = re.search(r"^  file: (alpine-minirootfs-([0-9.]+)-[^\s]+\.tar\.gz)$", listing, re.M)
    version = match[2]
    series = "v" + ".".join(version.split(".")[:2])
    url = f"{ALPINE}/{series}/releases/{arch}/{match[1]}"
    return {"version": version, "series": series, "url": url, "platform": PLATFORMS[arch],
            "sha256": fetch(f"{url}.sha256").decode().split()[0]}


def toolchain(alpine, arch):
    url = f"{ALPINE}/{alpine['series']}/main/{arch}/APKINDEX.tar.gz"
    with tarfile.open(fileobj=io.BytesIO(fetch(url))) as archive:
        blocks = archive.extractfile("APKINDEX").read().decode().split("\n\n")
    packages = {}
    for block in blocks:
        fields = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        if re.fullmatch(r"(clang|lld|llvm|llvm-bolt|bolt)\d*|clang\d+-libclang|gcc|binutils|abuild|rust|rust-src|cargo",
                        fields.get("P", "")):
            packages[fields["P"]] = fields["V"]
    versions = {int(pkg[5:]) for pkg in packages if re.fullmatch(r"clang\d+", pkg)}
    major = max(v for v in versions if {f"lld{v}", f"llvm{v}", f"clang{v}-libclang"} <= packages.keys())
    rust = tuple(map(int, packages["rust"].split("-")[0].split(".")))
    if rust < (1, 89, 0) or packages["rust-src"].split("-")[0] != packages["rust"].split("-")[0]:
        raise ValueError(f"{arch}: Bcachefs requires Rust 1.89 or newer and matching rust-src")
    return {"major": major, "versions": packages}


def llvm_apt_packages(major, arch):
    codename = LLVM_APT_CODENAME
    index = fetch(f"https://apt.llvm.org/{codename}/dists/llvm-toolchain-{codename}-{major}"
                  f"/main/binary-{PLATFORMS[arch]}/Packages.gz", missing=True)
    if index is None:
        return {}
    required = {f"llvm-{major}"}
    if arch == "x86_64":
        required.update((f"llvm-{major}-dev", f"clang-{major}"))
    packages = {}
    for block in gzip.decompress(index).decode().split("\n\n"):
        name = re.search(r"^Package: (.+)$", block, re.M)
        if name and name[1] in required:
            version = re.search(r"^Version: (.+)$", block, re.M)
            packages[name[1]] = version[1]
    return packages if packages.keys() == required else {}


def llvm():
    """Select the newest stable LLVM source that matches the Ubuntu profiling SDK."""
    releases = github("llvm/llvm-project/releases?per_page=30")
    stable = {}
    for release in releases:
        match = re.fullmatch(r"llvmorg-(\d+)\.(\d+)\.(\d+)", release["tag_name"])
        if not match or release["prerelease"] or release["draft"]:
            continue
        stable[tuple(int(part) for part in match.groups())] = release
    for major in sorted({numbers[0] for numbers in stable}, reverse=True):
        packages = llvm_apt_packages(major, "x86_64")
        if not packages or len(set(packages.values())) != 1:
            continue
        package_version = next(iter(packages.values()))
        match = re.match(r"(?:\d+:)?(\d+\.\d+\.\d+)(?=[~+\-]|$)", package_version)
        if not match:
            continue
        apt = {"x86_64": packages}
        version = match[1]
        release = stable.get(tuple(map(int, version.split("."))))
        if release is None:
            continue
        archive = f"llvm-project-{version}.src.tar.xz"
        digest = next((asset.get("digest") for asset in release["assets"] if asset["name"] == archive), None)
        if digest and re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            return {"version": version, "major": major, "archive": archive, "sha256": digest[7:],
                    "apt_codename": LLVM_APT_CODENAME, "apt_packages": apt}
    raise ValueError("No published stable LLVM source matches the Ubuntu profiling packages")


def topic_patch(series):
    repo = "CachyOS/linux"
    ref = urllib.parse.quote(f"{series}/bbr3", safe="")
    history = github(f"{repo}/commits?sha={ref}&per_page=12", missing=True)
    if not history:
        return []
    for entry in history:
        title = entry["commit"]["message"].splitlines()[0]
        if re.search(r"add BBRv3 congestion control", title, re.I):
            base = entry["parents"][0]["sha"]
            return [f"https://github.com/{repo}/compare/{base}...{history[0]['sha']}.diff"]
    return []


def candidates(repo, ref, paths, pattern, series, *, previous=0):
    regex = re.compile(pattern)
    major, minor = map(int, series.split("."))
    compatible_series = {f"{major}.{sublevel}" for sublevel in range(max(0, minor - previous), minor + 1)}
    matches = [(tuple(int(x) for x in re.findall(r"\d+", Path(path).name)), path)
               for path in paths if (match := regex.search(path)) and match[1] in compatible_series]
    return [raw(repo, ref, path) for _, path in sorted(matches, reverse=True)]


def resolve(selected=None, *, generate_profiles=False):
    targets = json.loads((ROOT / "targets.json").read_text())
    if selected:
        targets = {selected: targets[selected]}
    resolvers = {"stable": stable, "radxa": radxa, "pi": pi}
    sources = {}
    for name in sorted({t["source"] for t in targets.values()}):
        # A source named `rc-<series>` is the one parameterised kind: the newest release of that
        # series, candidate included. Keeping the series in the name means two flavors can track
        # different versions without a second field to keep them straight.
        if name.startswith("rc-"):
            sources[name] = rc(name[len("rc-"):])
        else:
            sources[name] = resolvers[name]()
    alpine = {arch: alpine_root(arch) for arch in sorted({t["apk"] for t in targets.values()} | {"x86_64", "aarch64"})}
    series = alpine["x86_64"]["series"]
    if any(item["series"] != series for item in alpine.values()):
        raise ValueError("Alpine mirrors disagree on the current stable series")
    aports = commit("alpinelinux/aports", f"{series[1:]}-stable")
    patch_repos = {}
    for name, repo, branch in [
        ("bore", "firelzrd/bore-scheduler", "main"),
        ("le9uo", "firelzrd/le9uo", "main"),
        ("cachy", "CachyOS/kernel-patches", "master"),
    ]:
        ref = commit(repo, branch)
        patch_repos[name] = (repo, ref, [item["path"] for item in tree(repo, ref, True)])
    groups = {}
    for source in sources.values():
        kernel_series_name = kernel_series(source["version"])
        if kernel_series_name in groups:
            continue
        bore = candidates(*patch_repos["bore"], r"^patches/stable/[^/]*linux(\d+\.\d+)\D", kernel_series_name)
        bore += candidates(*patch_repos["cachy"], r"^(\d+\.\d+)/sched/[^/]*-bore\.patch$", kernel_series_name)
        le9 = candidates(*patch_repos["le9uo"], r"^le9uo_patches/stable/base/[^/]*linux(\d+\.\d+)\D", kernel_series_name)
        le9 += candidates(*patch_repos["cachy"], r"^(\d+\.\d+)/misc/[^/]*le9uo\.patch$", kernel_series_name)
        nearby = candidates(*patch_repos["le9uo"], r"^le9uo_patches/stable/base/[^/]*linux(\d+\.\d+)\D",
                            kernel_series_name, previous=2)
        le9.extend(url for url in nearby if url not in le9)
        bbr = topic_patch(kernel_series_name)
        bbr.extend(candidates(*patch_repos["cachy"], r"^(\d+\.\d+)/[^/]*bbr3\.patch$", kernel_series_name))
        groups[kernel_series_name] = {"bore": bore, "le9uo": le9, "bbr": bbr}
    drivers = {}
    for name, target in targets.items():
        target.update(sources[target["source"]])
        target.update(groups[kernel_series(target["version"])])
        if target.get("nvidia_open"):
            if "nvidia" not in drivers:
                drivers["nvidia"] = nvidia_open()
            target["nvidia"] = drivers["nvidia"]
        if target.get("nvdriver_modules"):
            target["nvdriver"] = nvdriver()
        if target.get("gpu_unlock"):
            if "gpu_unlock" not in drivers:
                drivers["gpu_unlock"] = gpu_unlock()
            target["gpu_unlock"] = drivers["gpu_unlock"]
        if "config" in target:
            target["config_url"] = raw("alpinelinux/aports", aports, f"main/linux-lts/{target['config']}")
        target["alpine"] = alpine[target["apk"]]
        target["builder"] = "aarch64" if target["arch"] == "arm64" else "x86_64"
    result = {"apk_format": "v3-zstd9-ec384-2026", "targets": targets, "alpine": alpine, "aports": aports,
              "bcachefs": bcachefs(),
              "toolchains": {arch: toolchain(alpine[arch], arch) for arch in ("x86_64", "aarch64")}}
    if generate_profiles:
        result["llvm"] = llvm()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--target")
    parser.add_argument("--generate-profiles", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("work/resolved.json"))
    args = parser.parse_args()
    result = resolve(args.target, generate_profiles=args.generate_profiles)
    canonical = json.dumps(result, sort_keys=True).encode()
    result["fingerprint"] = hashlib.sha256(canonical).hexdigest()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")

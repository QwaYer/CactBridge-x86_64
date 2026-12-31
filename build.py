#!/usr/bin/env python3
"""CactBridge — self-provisioning CactOS ISO builder.

Resolves the sibling repositories under the *parent* of this directory
(~/Projects by default), auto-cloning any that are missing from GitHub, ensures
the toolchain is present (system packages + rust nightly + rust-src), then
builds the kernel + localbinrepo image and assembles a bootable ISO with
grub-mkrescue.

This script works on a fresh machine: missing sibling repositories are cloned
from <GITHUB> and missing build tools are installed via the detected package
manager (pacman / apt / dnf) together with a rust nightly toolchain.
"""
import argparse
import multiprocessing
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(ROOT, ".."))
JOBS = int(os.environ.get("JOBS", multiprocessing.cpu_count()))
GITHUB = "https://github.com/QwaYer"

# Preferred (current "-x86_64") names first, legacy names as fallbacks.
REPO_CANDIDATES = {
    "kernel": ["CactKernel-x86_64"],
    "libc": ["CactLibc-x86_64", "CactLib-x86_64"],
    "sole": ["Cactsole-x86_64"],
    "cgoct": ["Cgoct-x86_64"],
    "cgoct_gui": ["Cgoct-gui-x86_64"],
    "userbins": ["CactUserBins-x86_64"],
    "install": ["Cact-install-x86_64"],
    "localrepo": ["LocalRepoCactOS-x86_64"],
    # Packs the network driver archive (netdrvrepo.tar.zst) shipped as the
    # `netdrvrepo` Multiboot2 module.
    "netrepo": ["Network-for-Cact-x86_64"],
    # Packs the non-network driver archive (drvrepo.tar.zst) shipped as the
    # `drvrepo` Multiboot2 module.
    "drvrepo": ["Driver-for-Cact-x86_64"],
    # Packs the installer's GRUB payload (grubrepo.tar.zst) shipped as the
    # `grubrepo` Multiboot2 module.
    "grubrepo": ["grubrepo", "GrubRepo-for-Cact-x86"],
    # The zstd port (CactZstd-x86_64).  LocalRepoCactOS's `stage` drives it and
    # stages `zstd` into /usr/bin of the image, so nothing here builds it — the
    # tree just has to be present.
    "cactzstd": ["CactZstd-x86_64"],
}

# Driver module repos: installed into the LocalRepo lib/ as *.cctk.  The
# canonical list lives in drivers.list (next to this script) as the single
# source of truth, so the integrator (CactOS-x86_64 meson.build) reads the same
# file and the two cannot drift.  A repo missing from the list is silently never
# built, and the image keeps whatever stale .cctk already sits in the LocalRepo
# lib/ tree.
def _load_drivers():
    path = os.path.join(ROOT, "drivers.list")
    if not os.path.isfile(path):
        print(f"ERROR: driver list not found: {path}", file=sys.stderr)
        sys.exit(1)
    with open(path) as f:
        names = [ln.split("#", 1)[0].strip() for ln in f]
    names = [n for n in names if n]
    if not names:
        print(f"ERROR: driver list is empty: {path}", file=sys.stderr)
        sys.exit(1)
    return names


DRIVERS = _load_drivers()

REQUIRED_TOOLS = ["gcc", "clang", "make", "meson", "ninja", "ar", "git", "nasm",
                  "grub-mkrescue", "xorriso", "mformat", "python3", "rustup"]

PACMAN_PKGS = {
    "gcc": "gcc",
    "clang": "clang",
    "meson": "meson",
    "ninja": "ninja",
    "make": "base-devel",
    "ar": "binutils",
    "git": "git",
    "nasm": "nasm",
    "grub-mkrescue": "grub",
    "xorriso": "xorriso",
    "mformat": "mtools",
    "python3": "python",
    "rustup": "rustup",
    "cargo": "rustup",
    "rustc": "rustup",
}
APT_PKGS = {
    "gcc": "gcc",
    "clang": "clang",
    "meson": "meson",
    "ninja": "ninja",
    "make": "make",
    "ar": "binutils",
    "git": "git",
    "nasm": "nasm",
    "grub-mkrescue": "grub-pc-bin",
    "xorriso": "xorriso",
    "mformat": "mtools",
    "python3": "python3",
    "rustup": "rustup",
}
DNF_PKGS = {
    "gcc": "gcc",
    "clang": "clang",
    "meson": "meson",
    "ninja": "ninja",
    "make": "make",
    "ar": "binutils",
    "git": "git",
    "nasm": "nasm",
    "grub-mkrescue": "grub2-tools",
    "xorriso": "xorriso",
    "mformat": "mtools",
    "python3": "python3",
    "rustup": "rustup",
}


class Config:
    def __init__(self):
        self.KERNEL_BIN = os.path.join(SRC, "CactKernel-x86_64", "build-meson", "kernel.bin")
        self.OUT_ISO = os.path.join(ROOT, "build", "cact.iso")
        self.STAGING_ROOT = os.path.join(ROOT, "build", "isodir")
        self.MB2_MODULE_SRC = ""
        self.MB2_MODULE_ISO_NAME = "payload.bin"
        self.MB2_MODULE_CMDLINE = "localbinrepo"
        # firmrepo.tar.zst — a second multiboot module.  It is far too big to
        # stage, so the kernel only records where GRUB put it and serves it as
        # /dev/firmrepo; cgoct copies it into tmpfs at boot.
        self.FIRMREPO_SRC = os.path.join(SRC, "LocalRepoCactOS-x86_64", "firmrepo.tar.zst")
        self.FIRMREPO_ISO_NAME = "firmrepo.tar.zst"
        # netdrvrepo.tar.zst — a third multiboot module: the signed network
        # driver modules.  Like firmrepo it is served in place (/dev/netdrvrepo)
        # rather than staged, and zstd streams a .cctk out of it on demand.
        self.NETDRVREPO_SRC = os.path.join(SRC, "Network-for-Cact-x86_64",
                                           "netdrvrepo.tar.zst")
        self.NETDRVREPO_ISO_NAME = "netdrvrepo.tar.zst"
        # drvrepo.tar.zst — a fourth multiboot module: the signed non-network
        # driver modules, served in place as /dev/drvrepo.  Same contract as
        # netdrvrepo: nothing is staged, zstd streams a .cctk out of it.
        self.DRVREPO_SRC = os.path.join(SRC, "Driver-for-Cact-x86_64",
                                        "drvrepo.tar.zst")
        self.DRVREPO_ISO_NAME = "drvrepo.tar.zst"
        # grubrepo.tar.zst — a fifth multiboot module: the installer's GRUB
        # payload (core.img, i386-pc/*.mod, i386-efi/bootia32.efi), served in
        # place as /dev/grubrepo.  cact-install streams grub/ out of it.
        #
        # GRUB packaging lives in that same tree: the menus and the ISO packer
        # build.py calls instead of assembling the image itself.  The tree may
        # still sit under its legacy directory name, so the candidate list
        # decides which one it is.
        self.GRUB_REPO = grubrepo_dir()
        self.GRUBREPO_SRC = os.path.join(self.GRUB_REPO, "grubrepo.tar.zst")
        self.GRUBREPO_ISO_NAME = "grubrepo.tar.zst"
        self.MAKE_ISO = os.path.join(self.GRUB_REPO, "tools", "make-iso.sh")
        self.MENU_WITH_MB2 = os.path.join(self.GRUB_REPO, "menus", "menu-with-mb2.cfg")
        self.MENU_KERNEL_ONLY = os.path.join(self.GRUB_REPO, "menus", "menu-kernel-only.cfg")


def load_local_config(config, path):
    if not os.path.isfile(path):
        print(f"ERROR: local config not found: {path}", file=sys.stderr)
        sys.exit(1)
    allowed = {"Config": Config, "config": config, "os": os,
               "abspath": os.path.abspath, "join": os.path.join}
    with open(path) as f:
        exec(f.read(), {"__builtins__": {}}, allowed)


def tool_ok(cmd):
    return shutil.which(cmd) is not None


def _sudo_prefix():
    if os.geteuid() == 0:
        return []
    return ["sudo"] if tool_ok("sudo") else []


def _detect_pkgs():
    if tool_ok("pacman"):
        return ("pacman", PACMAN_PKGS)
    if tool_ok("apt-get"):
        return ("apt", APT_PKGS)
    if tool_ok("dnf"):
        return ("dnf", DNF_PKGS)
    return (None, {})


def ensure_system():
    pm, pkgs_map = _detect_pkgs()
    missing = sorted({pkg for tool, pkg in pkgs_map.items() if not tool_ok(tool)})
    if pm and missing:
        print("==> installing missing system packages:", " ".join(missing))
        try:
            if pm == "pacman":
                subprocess.check_call(_sudo_prefix() + ["pacman", "-S", "--needed",
                                                        "--noconfirm"] + missing)
            elif pm == "apt":
                subprocess.check_call(_sudo_prefix() + ["apt-get", "update", "-y"])
                subprocess.check_call(_sudo_prefix() + ["apt-get", "install", "-y"] + missing)
            elif pm == "dnf":
                subprocess.check_call(_sudo_prefix() + ["dnf", "install", "-y"] + missing)
        except subprocess.CalledProcessError as e:
            print(f"WARNING: failed to install packages: {e}", file=sys.stderr)
    if pm is None:
        gone = [t for t in REQUIRED_TOOLS if not tool_ok(t)]
        if gone:
            raise RuntimeError(
                f"unsupported package manager; manually install: {', '.join(gone)}")
    gone = [t for t in REQUIRED_TOOLS if not tool_ok(t)]
    if gone:
        raise RuntimeError(
            "missing required build tools (failed to install): " + ", ".join(gone))


def ensure_rust():
    cargo_bin = os.path.expanduser("~/.cargo/bin")
    os.environ["PATH"] = cargo_bin + os.pathsep + os.environ.get("PATH", "")
    if not tool_ok("rustup"):
        raise RuntimeError("rustup not found — install it, then re-run build.py")
    if not tool_ok("cargo") or not tool_ok("rustc"):
        subprocess.check_call(["rustup", "default", "nightly"])
    if subprocess.run(["rustup", "toolchain", "list"], capture_output=True,
                      text=True).stdout.count("nightly") == 0:
        subprocess.check_call(["rustup", "toolchain", "install", "nightly",
                               "--profile", "minimal"])
    comp = subprocess.run(["rustup", "component", "list", "--toolchain", "nightly"],
                          capture_output=True, text=True).stdout
    src_installed = any("rust-src" in ln and "installed" in ln
                        for ln in comp.splitlines())
    if not src_installed:
        subprocess.check_call(["rustup", "component", "add", "rust-src",
                               "--toolchain", "nightly"])
    print("==> rust", subprocess.run(["rustc", "+nightly", "--version"],
                                     capture_output=True, text=True).stdout.strip())


def bootstrap():
    ensure_system()
    ensure_rust()


def _git(probe=False, timeout=20):
    if probe:
        return ["timeout", str(timeout), "git", "ls-remote", "--exit-code"]
    return ["timeout", str(timeout), "git"]


def _git_env():
    """Never let a missing/private sibling block the build on a login prompt.

    A repo that is not on GitHub (every x86_64 sibling before it is pushed)
    answers 401/404, and `git` would otherwise ask for a username on the tty and
    wait forever — the driver probe below runs on every build.  With prompting
    off the probe just reports "not there" and the caller moves on.
    """
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_ASKPASS", "/bin/true")
    env.setdefault("GCM_INTERACTIVE", "never")
    return env


def git_repo_exists(url):
    r = subprocess.run(_git(probe=True) + [url, "HEAD"],
                       stdin=subprocess.DEVNULL, env=_git_env(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0


def repo_dir(d):
    """True when *d* is a checked-out project tree, not a stray directory.

    A directory that merely carries the repo's name must not count: a leftover
    ``<name>/build-meson`` (an aborted ``meson setup``), a half-done rename or a
    failed clone would otherwise shadow the real tree — e.g. an empty
    ~/Projects/grubrepo hiding GrubRepo-for-Cact-x86.  Every project here is
    Meson now, with the few legacy trees still shipping a Makefile.
    """
    return (os.path.isfile(os.path.join(d, "meson.build"))
            or os.path.isfile(os.path.join(d, "Makefile")))


def resolve(key, required=True):
    """Return the first existing candidate dir, else clone it from GitHub.

    A candidate only counts when repo_dir() accepts it; a directory that exists
    but is not a real tree is skipped (and never cloned into — git refuses to
    clone into an existing directory).  If no candidate can be found or cloned,
    return None when the project is optional, or exit with an error when it is
    required.
    """
    for name in REPO_CANDIDATES[key]:
        d = os.path.join(SRC, name)
        if os.path.isdir(d):
            if repo_dir(d):
                return d
            print(f"  note: {d} has no meson.build/Makefile — ignoring it")
            continue
        url = f"{GITHUB}/{name}.git"
        if git_repo_exists(url):
            print(f"  cloning {name} ...")
            subprocess.check_call(_git(probe=False, timeout=300) +
                                  ["clone", "--depth", "1", url, d],
                                  stdin=subprocess.DEVNULL, env=_git_env(),
                                  stdout=subprocess.DEVNULL)
            return d
    if required:
        print(f"ERROR: required project '{key}' not found and not downloadable:\n"
              f"       tried: {', '.join(REPO_CANDIDATES[key])}", file=sys.stderr)
        sys.exit(1)
    return None


def grubrepo_dir():
    """Locate the grubrepo tree without touching the network.

    Config is built on every invocation — including --clean, which must not
    clone anything — so this only probes the candidate directories in
    REPO_CANDIDATES and falls back to the preferred name.  resolve() remains
    the full resolver (it clones) for build_deps().
    """
    for name in REPO_CANDIDATES["grubrepo"]:
        d = os.path.join(SRC, name)
        if os.path.isdir(d) and repo_dir(d):
            return d
    return os.path.join(SRC, REPO_CANDIDATES["grubrepo"][0])


def driver_dir(name):
    # x86_64 modules are "<name>-for-Cact-x86_64" only.  The 32-bit tree also
    # accepted a bare "<name>-for-Cact" and cloned it from GitHub; on x86_64
    # that would pull the legacy 32-bit module, so the fallback is dropped —
    # CactOS-x86_64 (meson.build) looks for the same single name.
    for candidate in [f"{name}-for-Cact-x86_64"]:
        d = os.path.join(SRC, candidate)
        if os.path.isdir(d):
            if repo_dir(d):
                return d
            print(f"  note: {d} has no meson.build/Makefile — ignoring it")
            continue
        url = f"{GITHUB}/{candidate}.git"
        if git_repo_exists(url):
            print(f"  cloning {candidate} ...")
            subprocess.check_call(_git(probe=False, timeout=300) +
                                  ["clone", "--depth", "1", url, d],
                                  stdin=subprocess.DEVNULL, env=_git_env(),
                                  stdout=subprocess.DEVNULL)
            return d
    return None


def run_make(target=None, opts=None, cwd=None, silent=True):
    name = os.path.basename(cwd or ".")
    print(f"  {name}...")
    cmd = ["make"]
    if silent:
        cmd.append("-s")
    cmd.extend(["-C", cwd or "."])
    cmd.extend(["-j", str(JOBS)])
    if target:
        cmd.append(target)
    if opts:
        for k, v in opts.items():
            cmd.append(f"{k}={v}")
    subprocess.check_call(cmd)


def run_ninja(target=None, cwd=None, setup_cross=None, opts=None):
    """Build a Meson/Ninja project, configuring build-meson/ on first use."""
    name = os.path.basename(cwd or ".")
    print(f"  {name}...")
    build_dir = os.path.join(cwd or ".", "build-meson")
    opt_args = [f"-D{k}={v}" for k, v in (opts or {}).items()]
    # Reconfigure with `setup --reconfigure`, never `meson configure`: a Meson
    # upgrade makes every existing build-meson/ stale, and `meson configure`
    # then refuses ("generated with Meson X, incompatible with Y") instead of
    # regenerating.  --reconfigure reuses the stored options and cross file, so
    # it absorbs both an option change and a version bump.
    cmd = ["meson", "setup"]
    if os.path.isfile(os.path.join(build_dir, "build.ninja")):
        cmd.append("--reconfigure")
    cmd.append(build_dir)
    if setup_cross:
        cmd += ["--cross-file", setup_cross]
    subprocess.check_call(cmd + opt_args, cwd=cwd)
    cmd = ["ninja", "-C", build_dir]
    if target:
        cmd.append(target)
    subprocess.check_call(cmd)


def build_deps(variant):
    kern = resolve("kernel")
    libc = resolve("libc")
    sole = resolve("sole")
    cgoct = resolve("cgoct")
    userbins = resolve("userbins")
    repo = resolve("localrepo_gui" if variant == "gui" else "localrepo")
    repo_dir = repo
    # The zstd port: LocalRepoCactOS's `stage` builds it and drops `zstd` into
    # /usr/bin of the image, so its tree has to exist before that stage runs.
    resolve("cactzstd", required=False)
    libc_opts = {"CACTLIB": libc}
    # Meson spellings of the same paths (libc publishes under build-meson/).
    libc_meson_opts = {"cactlib": libc}

    print("Building dependencies...")
    run_ninja(cwd=libc, setup_cross="cross/x86_64-cact-clang.ini")

    run_ninja(cwd=sole, setup_cross="cross/x86_64-cact-clang.ini",
              opts=libc_meson_opts)
    run_ninja(cwd=cgoct, setup_cross="cross/x86_64-cact-clang.ini",
              opts=libc_meson_opts)

    for _d in ["lib/bin", "lib/sbin"]:
        _p = os.path.join(repo_dir, _d)
        if os.path.isdir(_p):
            shutil.rmtree(_p)

    # The drivers ride their own boot modules now (netdrvrepo / drvrepo), so a
    # *.cctk an older build left in lib/ must not survive into the image.
    _lib = os.path.join(repo_dir, "lib")
    if os.path.isdir(_lib):
        for _f in os.listdir(_lib):
            if _f.endswith(".cctk"):
                os.remove(os.path.join(_lib, _f))

    # kernel.bin has to exist before LocalRepo packs localbinrepo.img: the installer
    # media bundle (kernel.bin + grub/) rides inside that image, and the
    # installer reads the image itself from /dev/localbinrepo on the boot medium.
    run_ninja("kernel.bin", cwd=kern, setup_cross="cross/x86_64-cact-clang.ini")

    # The out-of-tree drivers ride their own Multiboot2 modules (netdrvrepo /
    # drvrepo), never the localbinrepo image: pack them here and do NOT stage
    # their *.cctk into LocalRepo/lib.
    netrepo = resolve("netrepo", required=False)
    if netrepo:
        run_ninja("netdrvrepo", cwd=netrepo, opts={"kern_root": kern})
    drvrepo = resolve("drvrepo", required=False)
    if drvrepo:
        run_ninja("drvrepo", cwd=drvrepo, opts={"kern_root": kern})
    # The installer's GRUB payload rides its own module too (built by grubrepo).
    grubrepo = resolve("grubrepo", required=False)
    if grubrepo:
        run_ninja("grubrepo", cwd=grubrepo)

    if variant == "gui":
        cgoct_gui = resolve("cgoct_gui")
        xfbdev = resolve("xfbdev")
        run_make(cwd=cgoct_gui, opts=libc_opts)
        run_make(cwd=xfbdev, opts=libc_opts)
        run_make(cwd=repo_dir, opts={
            "CACTLIB_DIR": libc,
            "XFBDEV_BIN": os.path.join(xfbdev, "build", "xfbdev"),
            "CGOCT_GUI_BIN": os.path.join(cgoct_gui, "cgoct-gui"),
            "USERBINS_MK": userbins,
            "LR_BIN": os.path.join(repo_dir, "lib", "bin"),
            "LR_SBIN": os.path.join(repo_dir, "lib", "sbin"),
        })
    else:
        # The graphics libraries (Mesa frontends + libgallium/libLLVM/libc++)
        # have to be in LocalRepo/lib before the userland builds: egltest links
        # libEGL/libGLESv2 from there.  LocalRepo's `libs` stages clibc and the
        # library ports only (no userland), so running it standalone first is safe.
        run_ninja("libs", cwd=repo_dir, opts={"cactlib_dir": libc})
        run_ninja("stage", cwd=userbins,
                  setup_cross="cross/x86_64-cact-clang.ini",
                  opts={"cactlib": libc,
                        "cactsoleinc": os.path.join(sole, "include"),
                        "lr_bin": os.path.join(repo_dir, "lib", "bin"),
                        "lr_sbin": os.path.join(repo_dir, "lib", "sbin")})
        # Installer media into LocalRepo/lib (the `stage` below packs it into
        # localbinrepo.img).  The installer binary itself is staged with the rest of
        # the userland; its GRUB payload rides the grubrepo boot module.
        install = resolve("install", required=False)
        if install:
            install_opts = {"cactlib": libc}
            for tgt in ("stage", "stage-media"):
                run_ninja(tgt, cwd=install,
                          setup_cross="cross/x86_64-cact-clang.ini",
                          opts=install_opts)
        run_ninja("stage", cwd=repo_dir,
                  opts={"cactlib_dir": libc,
                        "cactsole_bin": os.path.join(sole, "build-meson", "cactsole"),
                        "cgoct_bin": os.path.join(cgoct, "build-meson", "cgoct"),
                        "userbins_mk": userbins,
                        "cactsoleinc": os.path.join(sole, "include")})
    if variant != "gui":
        # Pack the store — the firmware mirror — into firmrepo.tar.zst: a second
        # multiboot module.  build_iso ships it as the "firmrepo" module, the
        # kernel serves it as /dev/firmrepo and zstd streams firmware out.
        run_ninja("firmrepo", cwd=repo_dir)


def build_iso(cfg):
    if not cfg.KERNEL_BIN:
        print("ERROR: KERNEL_BIN is empty", file=sys.stderr)
        sys.exit(1)
    if not os.path.isfile(cfg.KERNEL_BIN):
        print(f"ERROR: KERNEL_BIN not found: {cfg.KERNEL_BIN}", file=sys.stderr)
        sys.exit(1)

    if not os.path.isfile(cfg.MAKE_ISO):
        print(f"ERROR: grubrepo not found (no {cfg.MAKE_ISO})", file=sys.stderr)
        sys.exit(1)

    have_mb2 = bool(cfg.MB2_MODULE_SRC)
    if have_mb2 and not os.path.isfile(cfg.MB2_MODULE_SRC):
        print(f"ERROR: MB2_MODULE_SRC not found: {cfg.MB2_MODULE_SRC}", file=sys.stderr)
        sys.exit(1)

    # grubrepo owns the menus and the assembly; build.py only says which
    # archives exist.  make-iso.sh drops the module line for each archive it is
    # not given, so a tree without a driver repo still boots.
    menu = cfg.MENU_WITH_MB2 if have_mb2 else cfg.MENU_KERNEL_ONLY
    mods = [cfg.MB2_MODULE_SRC if have_mb2 else ""]
    for name, path in (("firmrepo", cfg.FIRMREPO_SRC),
                       ("netdrvrepo", cfg.NETDRVREPO_SRC),
                       ("drvrepo", cfg.DRVREPO_SRC),
                       ("grubrepo", cfg.GRUBREPO_SRC)):
        if os.path.isfile(path):
            mods.append(path)
        else:
            mods.append("")
            print(f"  note: {path} missing — booting without /dev/{name}")

    env = dict(os.environ)
    env["MB2_NAME"] = cfg.MB2_MODULE_ISO_NAME
    env["MB2_CMDLINE"] = cfg.MB2_MODULE_CMDLINE

    print(f"  grub-mkrescue  →  {cfg.OUT_ISO}")
    subprocess.check_call([cfg.MAKE_ISO, cfg.KERNEL_BIN, menu,
                           cfg.STAGING_ROOT, cfg.OUT_ISO] + mods, env=env)


ENV_PROJECTS = [
    "CactKernel-x86_64", "CactLibc-x86_64", "CactLib-x86_64",
    "Cactsole-x86_64", "Cgoct-x86_64", "Cgoct-gui-x86_64",
    "CactUserBins-x86_64", "CactXfbdev-x86_64", "Cact-install-x86_64",
    "CactZlib-x86_64", "CactDrm-x86_64", "CactFFI-x86_64", "CactWayland-x86_64",
    "CactLibcxx-x86_64", "CactLlvm-x86_64", "CactMesa3D-x86_64",
    "LocalRepoCactOS-x86_64", "AHCI-for-Cact-x86_64", "NVMe-for-Cact-x86_64",
    "Virtio-net-for-Cact-x86_64", "Yukon-for-Cact-x86_64",
    "Intel-HDA-for-Cact-x86_64", "Intel-GPU-for-Cact-x86_64",
    "EXT4-for-Cact-x86_64",
    "FAT32-for-Cact-x86_64", "Network-for-Cact-x86_64",
    "Driver-for-Cact-x86_64", "CactZstd-x86_64", "grubrepo",
    "GrubRepo-for-Cact-x86",
]


def _clean_project(d):
    """Clean one sibling tree.  Meson/Ninja is the build system now, so a repo
    is cleaned through its build-meson/ dir; a Makefile is handled only for the
    few legacy trees that still have one."""
    build_dir = os.path.join(d, "build-meson")
    if os.path.isfile(os.path.join(build_dir, "build.ninja")):
        # `ninja clean` regenerates the manifest first, so a stale build-meson/
        # (Meson upgraded under it) aborts before it cleans anything; reconfigure
        # it exactly as run_ninja() does, then clean.
        subprocess.check_call(["meson", "setup", "--reconfigure", build_dir],
                              cwd=d, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
        subprocess.check_call(["ninja", "-C", build_dir, "clean"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    if os.path.isfile(os.path.join(d, "meson.build")):
        # Meson tree, not configured yet: nothing to clean.  Do not fall through
        # to a Makefile — ports vendored from upstream (zlib) ship a stub
        # Makefile whose only targets are `all` and `distclean`, so `make clean`
        # fails with "No rule to make target 'clean'".
        return False
    if os.path.isfile(os.path.join(d, "Makefile")):
        subprocess.check_call(["make", "-C", d, "clean", "-s"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    return False


def clean(cfg, env=False):
    if os.path.isdir(cfg.STAGING_ROOT):
        shutil.rmtree(cfg.STAGING_ROOT)
    if os.path.isfile(cfg.OUT_ISO):
        os.remove(cfg.OUT_ISO)
    if env:
        for name in ENV_PROJECTS:
            d = os.path.join(SRC, name)
            if os.path.isdir(d) and _clean_project(d):
                print(f"  cleaned  {name}")


QEMU_PKG = {"qemu-system-x86_64": "qemu-system-x86"}


def ensure_qemu():
    if tool_ok("qemu-system-x86_64"):
        return True
    pm, _pkgs = _detect_pkgs()
    if not pm:
        return False
    pkg = QEMU_PKG["qemu-system-x86_64"]
    print(f"==> installing {pkg} (needed for --run) ...")
    try:
        if pm == "pacman":
            subprocess.check_call(_sudo_prefix() + ["pacman", "-S", "--needed",
                                                    "--noconfirm", pkg])
        elif pm == "apt":
            subprocess.check_call(_sudo_prefix() + ["apt-get", "install", "-y", pkg])
        elif pm == "dnf":
            subprocess.check_call(_sudo_prefix() + ["dnf", "install", "-y", pkg])
    except subprocess.CalledProcessError as e:
        print(f"WARNING: could not install {pkg}: {e}", file=sys.stderr)
        return False
    return tool_ok("qemu-system-x86_64")


def launch_qemu(cfg):
    kern = resolve("kernel")
    if not tool_ok("qemu-system-x86_64"):
        print("==> qemu-system-x86_64 missing — attempting install ...")
        if not ensure_qemu():
            print("ERROR: qemu-system-x86_64 not found.", file=sys.stderr)
            print("       Install it manually, e.g.:  sudo pacman -S --needed qemu-system-x86",
                  file=sys.stderr)
            sys.exit(1)
    env = {**os.environ, "CACT_ISO": cfg.OUT_ISO}
    subprocess.check_call(["/bin/sh", os.path.join(kern, "run_qemu.sh")], env=env)


def main():
    parser = argparse.ArgumentParser(description="CactBridge — CactOS ISO builder")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--gui-iso", action="store_true", help="Build GUI ISO (cgoct-gui + compositor)")
    group.add_argument("--non-gui-iso", action="store_true", help="Build non-GUI ISO (init + shell)")
    parser.add_argument("--clean", action="store_true", help="Clean CactBridge artifacts")
    parser.add_argument("--clean-env", action="store_true", help="Clean all sibling projects")
    parser.add_argument("--local-config", metavar="FILE", help="Python config file with overrides")
    parser.add_argument("--no-deps", action="store_true", help="Skip dependency builds (repack only)")
    parser.add_argument("--deps", action="store_true", help="Install toolchain + clone missing projects and exit")
    parser.add_argument("--run", action="store_true", help="Launch the built ISO in QEMU")

    args = parser.parse_args()

    if not (args.gui_iso or args.non_gui_iso or args.clean
            or args.clean_env or args.deps):
        parser.error("specify --gui-iso, --non-gui-iso, --deps, --clean, or --clean-env")

    cfg = Config()
    if args.local_config:
        load_local_config(cfg, args.local_config)

    if args.gui_iso:
        cfg.MB2_MODULE_ISO_NAME = "localbinrepo.img"
        cfg.OUT_ISO = os.path.join(ROOT, "build", "cact-gui.iso")
    elif args.non_gui_iso:
        cfg.MB2_MODULE_ISO_NAME = "localbinrepo.img"
        cfg.MB2_MODULE_CMDLINE = "localbinrepo"
        cfg.OUT_ISO = os.path.join(ROOT, "build", "cact-non-gui.iso")

    if args.clean:
        clean(cfg)
    if args.clean_env:
        clean(cfg, env=True)

    if args.deps:
        bootstrap()
        print("==> resolving repositories ...")
        resolve("kernel")
        resolve("libc")
        resolve("sole")
        resolve("cgoct")
        resolve("userbins")
        resolve("localrepo")
        resolve("netrepo", required=False)
        resolve("drvrepo", required=False)
        resolve("grubrepo", required=False)
        resolve("cactzstd", required=False)
        for d in DRIVERS:
            driver_dir(d)
        print("==> dependencies ready")
        return

    if args.gui_iso or args.non_gui_iso:
        variant = "gui" if args.gui_iso else "non-gui"
        if not args.no_deps:
            bootstrap()
            build_deps(variant)
        repo = resolve("localrepo_gui" if variant == "gui" else "localrepo")
        cfg.MB2_MODULE_SRC = os.path.join(repo, "localbinrepo.img")
        cfg.KERNEL_BIN = os.path.join(resolve("kernel"), "build-meson", "kernel.bin")
        build_iso(cfg)
        print(f"  -> {cfg.OUT_ISO}")

    if args.run:
        launch_qemu(cfg)


if __name__ == "__main__":
    main()

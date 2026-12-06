#!/usr/bin/env python3
"""Installer for the Nintendo Switch port of Magic: The Gathering - Duels of the Planeswalkers 2014.

The easy way: put your own game packages in the input/ folder and double-click build.bat. This script is what
build.bat runs:

    py -3 install/install.py                      everything, with input/ and settings.ini

It finds your files in input/ (the Xbox 360 packages as they are, or files already extracted), checks them against
the SHA-256 table in install/games/mtg14.json, downloads the build dependencies once (tools/fetch_thirdparty.py),
generates everything that is made from your game (the recompiled code, the shaders, the button icons, the menu
scripts, the data pack), compiles the NRO and writes output/switch/mtg14-nx/, the folder you copy to the SD card.

If it stops (no network, a missing tool, the PC was turned off), fix the problem and run it again: finished steps
are not repeated. Changing the name, author or icon in settings.ini and running it again only rebuilds the NRO.

Advanced options (see --help): --input, --out, --name, --author, --icon, --xex/--xexp/--data/--tu/--dlc to give
the files one by one, --thirdparty/--spirv-cross-source/--sdk for local dependency copies, --only/--skip, --redo,
--dry-run, --list-steps, --check.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import uuid
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
GAMES = os.path.join(HERE, "games")
TOOLS = os.path.join(REPO, "tools")
DEFAULT_INPUT = os.path.join(REPO, "input")
DEFAULT_OUT = os.path.join(REPO, "output")
SETTINGS = os.path.join(REPO, "settings.ini")
# Folders of this repository the installer may write to; .gitignore keeps them out of Git.
WRITABLE_IN_REPO = ("input", "output", "deps")

STEP_HELP = [
    ("verify", "find your game files in input/ and check their SHA-256"),
    ("deps", "download the build dependencies (only the first time)"),
    ("stage", "copy the game files and the sources to the work folder"),
    ("icons", "make the PlayStation / Switch button icon variants from the game's own textures"),
    ("lua", "apply the menu-script operations to your own menu scripts"),
    ("pack", "pack the game folder into game_root.nxpack + game_root.nxidx"),
    ("codegen", "build the ReXGlue code generator and translate default.xex to C++"),
    ("shaders", "make deko3d_glsl.bin and Renut's shader cache from the game's shaders"),
    ("nro", "compile mtg14.nro for the Switch, with your name, author and icon"),
    ("assemble", "build the SD card folder"),
]
# Steps whose result is kept in the work folder: they are skipped when they already finished.
RESUMABLE = ("stage", "icons", "pack", "codegen", "shaders")

STEP_TOOLS = {
    "deps": ("git",),
    "verify": (), "stage": ("pillow",), "lua": (), "assemble": (),
    "icons": ("pillow",), "pack": ("pillow", "clang", "msvc"),
    "codegen": ("cmake", "ninja", "clang", "msvc"),
    "shaders": ("cmake", "ninja", "clang", "msvc", "devkitpro"),
    "nro": ("cmake", "ninja", "devkitpro"),
}

INSTALL_HELP = {
    "python": "Python 3.8 or newer:  winget install Python.Python.3.12",
    "git": "Git for Windows:  winget install Git.Git",
    "pillow": "Python packages:  py -3 -m pip install Pillow numpy xxhash zstandard",
    "msvc": ("Visual Studio 2022 Build Tools with C++ (gives the Windows libraries, CMake and Ninja):\n"
             "      winget install Microsoft.VisualStudio.2022.BuildTools --override \"--wait --passive "
             "--add Microsoft.VisualStudio.Workload.VCTools --add Microsoft.VisualStudio.Component.VC.Llvm.Clang "
             "--includeRecommended\""),
    "cmake": "CMake 3.25+: comes with the Visual Studio Build Tools above (or winget install Kitware.CMake)",
    "ninja": "Ninja: comes with the Visual Studio Build Tools above (or winget install Ninja-build.Ninja)",
    "clang": "LLVM clang 18+:  winget install LLVM.LLVM  (or the Clang component of the Build Tools above)",
    "devkitpro": ("devkitPro with the Switch tools: https://github.com/devkitPro/installer/releases "
                  "(tick \"Switch Development\"); set DEVKITPRO if it is not in C:\\devkitPro"),
}


def archive(path):
    """Preserve a superseded work file or directory."""
    if os.path.lexists(path):
        backup = os.path.join(REPO, "work", "respaldo_base")
        os.makedirs(backup, exist_ok=True)
        shutil.move(path, os.path.join(backup, os.path.basename(path) + "-" + uuid.uuid4().hex))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit)
        n = n / 1024.0


def inside(path, folder):
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(folder)]) == os.path.abspath(folder)
    except ValueError:  # different Windows drives
        return False


def is_msys(path):
    return bool(path) and "/msys2/" in path.replace("\\", "/").lower()


def read_settings(path):
    """settings.ini: `key = value` lines; `;` or `#` start a comment."""
    values = {}
    if not os.path.isfile(path):
        return values
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line or line[0] in ";#[" or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key.strip().lower()] = value
    return values


def lock_output(folder):
    """Keep two launches from changing the same work and SD folders at once."""
    os.makedirs(folder, exist_ok=True)
    handle = open(os.path.join(folder, ".build.lock"), "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        handle.close()
        raise RuntimeError("cannot lock %s. Check whether another build is using it (%s)." % (folder, e)) from e
    return handle


class Tee:
    """Writes what the installer prints to the console and to output/build.log."""

    def __init__(self, stream, path):
        self.stream = stream
        self.log = open(path, "a", encoding="utf-8", errors="replace")

    def write(self, text):
        try:
            self.stream.write(text)
        except UnicodeEncodeError:
            encoding = getattr(self.stream, "encoding", None) or "ascii"
            self.stream.write(text.encode(encoding, "replace").decode(encoding, "replace"))
        self.log.write(text)

    def flush(self):
        self.stream.flush()
        self.log.flush()


class Installer:
    def __init__(self, args):
        self.args = args
        self.dry = args.dry_run
        self.repo = REPO
        self.sdk = os.path.abspath(args.sdk or os.path.join(REPO, "sdk"))
        self.out = os.path.abspath(args.out)
        self.root = os.path.abspath(args.stage or os.path.join(self.out, "work"))
        for destination in (self.root, self.out):
            if inside(destination, REPO) and not any(inside(destination, os.path.join(REPO, ok))
                                                     for ok in WRITABLE_IN_REPO):
                raise SystemExit("--out and --stage must be outside this repository, or under its output/ folder")
        with open(os.path.join(GAMES, args.game + ".json"), encoding="utf-8") as fh:
            self.game = json.load(fh)
        self.gamedata = os.path.join(self.root, "assets", "game_root")
        self.sd_root = os.path.join(self.out, "switch")
        self.sd = os.path.join(self.sd_root, self.game["sdcard_folder"])
        self.done_dir = os.path.join(self.root, ".done")
        self.thirdparty = os.path.abspath(args.thirdparty) if args.thirdparty else os.path.join(REPO, "deps",
                                                                                                  "app-thirdparty")
        self.spirv_cross = (os.path.abspath(args.spirv_cross_source) if args.spirv_cross_source
                            else os.path.join(REPO, "deps", "SPIRV-Cross"))
        self.missing = {}
        self.host_env = dict(os.environ)
        self.vs_dir = None
        self.data_files = {}
        self.dlc = []
        self.xex = self.xexp = None
        self.data_dir = None

    # --- plumbing ------------------------------------------------------------------------------------------------
    def say(self, msg):
        print(msg, flush=True)

    def step(self, msg):
        print("", flush=True)
        print("== " + msg, flush=True)

    def run(self, cmd, cwd=None, env=None, what=None, host=False):
        printable = " ".join('"%s"' % c if " " in c else c for c in cmd)
        if what:
            self.say("   " + what)
        self.say("   > " + printable)
        if self.dry:
            return 0
        full_env = dict(self.host_env if host else os.environ)
        if env:
            full_env.update(env)
        full_env["CMAKE_BUILD_PARALLEL_LEVEL"] = str(self.args.jobs)
        if self.build_program:
            key = next((k for k in full_env if k.upper() == "PATH"), "PATH")
            full_env[key] = os.path.dirname(self.build_program) + os.pathsep + full_env.get(key, "")
        proc = subprocess.Popen(cmd, cwd=cwd or self.root, env=full_env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        for raw in iter(proc.stdout.readline, b""):
            print(raw.decode("utf-8", "replace").rstrip("\r\n"), flush=True)
        proc.stdout.close()
        code = proc.wait()
        if code != 0:
            self.fail("command failed (exit %d): %s" % (code, printable))
        sys.stdout.flush()
        return code

    def fail(self, message):
        print("", flush=True)
        print("ERROR: " + message, flush=True)
        print("Fix it and run the installer again: the steps that already finished are not repeated.", flush=True)
        log = os.path.join(self.out, "build.log")
        if os.path.isfile(log):
            print("The whole log is in " + log + " (attach it if you ask for help).", flush=True)
        raise SystemExit(1)

    def path(self, key):
        return os.path.join(self.root, self.game["sources"][key])

    def is_done(self, name):
        return os.path.isfile(os.path.join(self.done_dir, name))

    def mark_done(self, name):
        if self.dry:
            return
        os.makedirs(self.done_dir, exist_ok=True)
        with open(os.path.join(self.done_dir, name), "w") as fh:
            fh.write("ok\n")

    def ask_missing(self, needed):
        missing = [k for k in needed if k in self.missing]
        if not missing:
            return True
        print("")
        print("These programs are missing:")
        for key in missing:
            print("  - " + self.missing[key])
            if key in INSTALL_HELP:
                print("      " + INSTALL_HELP[key])
        print("")
        print("Install them, close this window and run the installer again.")
        if not (self.dry or self.args.check):
            raise SystemExit(2)
        return False

    # --- 0. deps -------------------------------------------------------------------------------------------------
    def do_deps(self):
        self.step("build dependencies (downloaded once, then reused)")
        if self.dry:
            self.say("   would run tools/fetch_thirdparty.py for whatever is missing")
            return
        parts = []
        if not self.args.sdk:
            parts.append("sdk")
        if not self.args.thirdparty:
            parts.append("app")
        if not self.args.spirv_cross_source:
            parts.append("spirv")
        if parts:
            self.run([sys.executable, "-u", os.path.join(TOOLS, "fetch_thirdparty.py"), *parts],
                     cwd=self.repo, what="download pinned dependencies")

    # --- 1. find and verify ----------------------------------------------------------------------------------
    def check_file(self, path, spec, label):
        if path is None:
            return None, "%s: not found" % label
        if not os.path.isfile(path):
            return None, "%s: %s does not exist" % (label, path)
        size = os.path.getsize(path)
        if size != spec["size"]:
            return path, "\n".join([
                "%s: %s is %d bytes, expected %d" % (label, os.path.basename(path), size, spec["size"]),
                "     That is not the file this port was made from: check you picked the right one, or that",
                "     the copy finished."])
        digest = sha256(path)
        if digest != spec["sha256"]:
            return path, "\n".join([
                "%s: %s has SHA-256 %s, expected %s" % (label, os.path.basename(path), digest, spec["sha256"]),
                "     A patched or modified copy will not work: use the untouched file."])
        self.say("   ok  %-22s %10s  %s" % (os.path.basename(path), human(size), digest[:16] + "..."))
        return path, None

    def scan_input(self):
        """Looks through the input folder: Xbox 360 packages (identified by size and SHA-256) and loose files."""
        folder = os.path.abspath(self.args.input)
        found = {"base": None, "tu": None, "dlc": {}, "files": {}, "zips": [], "unknown": []}
        if not os.path.isdir(folder):
            return folder, found
        dlc_by_size = {}
        for spec in self.game["dlc_packages"]:
            dlc_by_size.setdefault(spec["size"], []).append(spec)
        wanted = {self.game["requires"]["xex"]["name"].lower(), self.game["requires"]["xexp"]["name"].lower()}
        wanted |= {spec["name"].lower() for spec in self.game["data_files"]}
        for base, dirs, files in os.walk(folder):
            dirs.sort()
            for name in sorted(files):
                path = os.path.join(base, name)
                lower = name.lower()
                if lower in wanted:
                    found["files"].setdefault(lower, path)
                    continue
                if lower.endswith((".zip", ".7z", ".rar")):
                    found["zips"].append(path)
                    continue
                size = os.path.getsize(path)
                with open(path, "rb") as fh:
                    magic = fh.read(4)
                if magic not in (b"LIVE", b"PIRS", b"CON "):
                    continue
                if size == self.game["base_package"]["size"] and sha256(path) == self.game["base_package"]["sha256"]:
                    found["base"] = path
                elif ("tu_package" in self.game and size == self.game["tu_package"]["size"]
                      and sha256(path) == self.game["tu_package"]["sha256"]):
                    found["tu"] = path
                elif size in dlc_by_size:
                    digest = sha256(path)
                    match = [s for s in dlc_by_size[size] if s["sha256"] == digest]
                    if match:
                        found["dlc"][match[0]["id"]] = path
                    else:
                        found["unknown"].append(path)
                else:
                    found["unknown"].append(path)
        return folder, found

    def extract(self, package, name, digest):
        """Extracts a package into the work folder once; the marker records which package it was."""
        target = os.path.join(self.root, "extracted", name)
        marker = os.path.join(target, ".package")
        if os.path.isfile(marker) and open(marker).read().strip() == digest:
            self.say("   %s already extracted" % name)
            return target
        if self.dry:
            self.say("   would extract %s into %s" % (os.path.basename(package), target))
            return target
        if os.path.isdir(target):
            archive(target)
        if TOOLS not in sys.path:
            sys.path.insert(0, TOOLS)
        import stfs_extract
        stfs_extract.extract(package, target, log=self.say)
        with open(marker, "w") as fh:
            fh.write(digest + "\n")
        return target

    def do_verify(self):
        self.step("find and check your game files")
        a = self.args
        problems = []
        xex = os.path.abspath(a.xex) if a.xex else None
        xexp = os.path.abspath(a.xexp) if a.xexp else None
        data_dir = os.path.abspath(a.data) if a.data else None
        tu_dir = os.path.abspath(a.tu) if a.tu else None
        dlc_paths = []
        manual = any((a.xex, a.xexp, a.data, a.tu))
        if a.data and not os.path.isdir(data_dir):
            self.fail("--data is not a folder: %s" % data_dir)

        if not manual:
            folder, found = self.scan_input()
            self.say("   looking in " + folder)
            if not os.path.isdir(folder) and not self.dry:
                self.fail("there is no input folder (%s). Create it and put your game files in it: "
                          "see README.md." % folder)
            if found["base"]:
                self.say("   game package:         " + os.path.relpath(found["base"], folder))
                data_dir = self.extract(found["base"], "game", self.game["base_package"]["sha256"])
            if found["tu"]:
                self.say("   Title Update package: " + os.path.relpath(found["tu"], folder))
                tu_dir = self.extract(found["tu"], "title-update", self.game["tu_package"]["sha256"])
            for lower, path in found["files"].items():
                if lower == "default.xex" and not found["base"]:
                    xex = path
                    data_dir = data_dir or os.path.dirname(path)
                elif lower == "default.xexp" and not found["tu"]:
                    xexp = path
                elif lower == "data_core.wad" and not found["base"]:
                    data_dir = os.path.dirname(path)
            dlc_paths = [found["dlc"][k] for k in sorted(found["dlc"])]
            for z in found["zips"]:
                self.say("   ignored (compressed: extract it first): " + os.path.relpath(z, folder))
            for u in found["unknown"]:
                self.say("   ignored (not a package this port knows): " + os.path.relpath(u, folder))
            if not found["base"] and not data_dir:
                problems.append("the game: put the Magic 2014 XBLA package (or its extracted files: default.xex, "
                                "DATA_CORE.WAD ...) in " + folder)
            if not found["tu"] and not xexp and not "update_data_core.wad" in found["files"]:
                problems.append("Title Update #2: put its package (tu00000002_00000000, about 5.8 MB) or its "
                                "default.xexp and UPDATE_DATA_*.WAD in " + folder)
            if "update_data_core.wad" in found["files"] and not tu_dir:
                tu_dir = os.path.dirname(found["files"]["update_data_core.wad"])
        elif a.dlc:
            dlc_dir = os.path.abspath(a.dlc)
            if not os.path.isdir(dlc_dir):
                self.fail("--dlc is not a folder: %s" % dlc_dir)
            for base, _, files in os.walk(dlc_dir):
                dlc_paths += [os.path.join(base, n) for n in files]

        if xex is None and data_dir:
            xex = os.path.join(data_dir, self.game["requires"]["xex"]["name"])
        if xexp is None:
            candidates = [os.path.join(folder, self.game["requires"]["xexp"]["name"])
                          for folder in (tu_dir, data_dir) if folder]
            xexp = next((path for path in candidates if os.path.isfile(path)), None)
        if self.dry and not (xex and os.path.isfile(xex)):
            self.say("   (dry run: the files are not checked)")
            return
        if problems:
            self.report(problems)
        search = [d for d in (data_dir, tu_dir, os.path.dirname(xexp) if xexp else None) if d]
        self.xex, err = self.check_file(xex, self.game["requires"]["xex"], "default.xex")
        problems += [err] if err else []
        self.xexp, err = self.check_file(xexp, self.game["requires"]["xexp"], "default.xexp (Title Update #2)")
        problems += [err] if err else []
        for spec in self.game["data_files"]:
            path = next((os.path.join(d, spec["name"]) for d in search
                         if os.path.isfile(os.path.join(d, spec["name"]))), None)
            path, err = self.check_file(path, spec, spec["name"])
            if err:
                problems.append(err)
            else:
                self.data_files[spec["name"]] = path
        self.data_dir = data_dir

        by_sha = {s["sha256"]: s for s in self.game["dlc_packages"]}
        sizes = {s["size"] for s in self.game["dlc_packages"]}
        for p in dlc_paths:
            if os.path.getsize(p) in sizes:
                spec = by_sha.get(sha256(p))
                if spec and spec not in [s for s, _ in self.dlc]:
                    self.dlc.append((spec, p))
        self.dlc.sort(key=lambda item: item[0]["id"])
        for spec, _ in self.dlc:
            self.say("   ok  %-22s %10s" % ("DLC %d %s" % (spec["id"], spec["label"]), human(spec["size"])))
        if not self.dlc:
            self.say("   (no DLC found: the game works without it)")
        if problems:
            self.report(problems)
        self.say("   all files match")
        self.check_inputs_changed()

    def report(self, problems):
        print("")
        print("Your game files are not complete or do not match:")
        for p in problems:
            print("  * " + p)
        print("")
        print("Put the right files in the input folder (see README.md) and run the installer again.")
        raise SystemExit(3)

    def check_inputs_changed(self):
        """A different game file than last time invalidates everything made from it."""
        fingerprint = "\n".join(sorted([self.game["requires"]["xex"]["sha256"],
                                        self.game["requires"]["xexp"]["sha256"]] +
                                       [s["sha256"] for s in self.game["data_files"]]))
        stamp = os.path.join(self.done_dir, "inputs")
        if self.dry:
            return
        if os.path.isfile(stamp) and open(stamp).read() != fingerprint:
            self.say("   the game files changed since the last run: everything is rebuilt")
            for name in RESUMABLE:
                path = os.path.join(self.done_dir, name)
                if os.path.isfile(path):
                    archive(path)
        os.makedirs(self.done_dir, exist_ok=True)
        with open(stamp, "w") as fh:
            fh.write(fingerprint)

    # --- 2. stage ------------------------------------------------------------------------------------------------
    def do_stage(self):
        self.step("work folder " + self.root)
        if self.dry:
            self.say("   (would copy app/, tools/, the dependencies and the game files there)")
            return
        if not os.path.isdir(self.thirdparty):
            self.fail("the dependencies are not there (%s): run the installer without --skip deps" %
                      self.thirdparty)
        for folder in ("plume", "uam", "imgui", "reblue-XenosRecomp"):
            if not os.path.isdir(os.path.join(self.thirdparty, folder)):
                self.fail("dependency missing in %s: %s" % (self.thirdparty, folder))
        dxc = os.path.join(self.thirdparty, "reblue-XenosRecomp", "thirdparty", "dxc-bin", "bin", "x64", "dxc.exe")
        if os.name == "nt" and not os.path.isfile(dxc):
            self.fail("the DirectX Shader Compiler is missing: " + dxc)
        # A stage that did not finish is started over; the extracted packages are kept.
        for folder in ("app", "tools", "assets", "out", "lua"):
            target = os.path.join(self.root, folder)
            if os.path.isdir(target):
                archive(target)
        for name in RESUMABLE:
            path = os.path.join(self.done_dir, name)
            if os.path.isfile(path):
                archive(path)
        os.makedirs(self.gamedata, exist_ok=True)
        for folder in ("app", "tools"):
            shutil.copytree(os.path.join(self.repo, folder), os.path.join(self.root, folder),
                            ignore=shutil.ignore_patterns("__pycache__", ".git"))
        self.say("   copying the dependencies")
        shutil.copytree(self.thirdparty, os.path.join(self.root, "app", "thirdparty"),
                        ignore=shutil.ignore_patterns(".fetched", ".git"))
        self.say("   copying your game files")
        if self.data_dir:
            for name in self.game.get("optional_data", []):
                source = os.path.join(self.data_dir, name)
                if os.path.isdir(source):
                    shutil.copytree(source, os.path.join(self.gamedata, name))
                elif os.path.isfile(source):
                    shutil.copy2(source, os.path.join(self.gamedata, name))
        shutil.copy2(self.xex, os.path.join(self.gamedata, self.game["requires"]["xex"]["name"]))
        shutil.copy2(self.xexp, os.path.join(self.gamedata, self.game["requires"]["xexp"]["name"]))
        for name, path in self.data_files.items():
            shutil.copy2(path, os.path.join(self.gamedata, name))
        self.mark_done("stage")

    def sync_sources(self):
        """Brings the work tree's app/ and tools/ up to date with this repository (a newer download of it, say).
        Only files whose content changed are copied, so the compilers rebuild only what really changed."""
        if self.dry or not self.is_done("stage"):
            return
        changed = 0
        for folder in ("app", "tools"):
            source_root = os.path.join(self.repo, folder)
            for base, dirs, files in os.walk(source_root):
                dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git", "thirdparty", "generated")]
                for name in files:
                    src = os.path.join(base, name)
                    dst = os.path.join(self.root, folder, os.path.relpath(src, source_root))
                    with open(src, "rb") as fh:
                        data = fh.read()
                    if os.path.isfile(dst):
                        with open(dst, "rb") as fh:
                            if fh.read() == data:
                                continue
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
                    changed += 1
        if changed:
            for name in ("icons", "pack", "codegen", "shaders"):
                archive(os.path.join(self.done_dir, name))
            self.say("")
            self.say("== %d source files changed since the last run: updated in the work folder" % changed)

    def staged(self, name):
        """After the stage step the installer reads only the work folder's copies."""
        return os.path.join(self.gamedata, name)

    # --- 3. icons ------------------------------------------------------------------------------------------------
    def do_icons(self):
        self.step("button icons generated from your own textures")
        self.run([sys.executable, os.path.join(self.root, "tools", "mtg14_iconos.py"),
                  "--data", self.gamedata, "--out", self.gamedata])
        self.mark_done("icons")

    # --- 4. lua --------------------------------------------------------------------------------------------------
    def do_lua(self):
        self.step("menu scripts generated from your WAD")
        juego = self.game
        work = self.root
        if not juego.get('lua'):
            return
        destino = os.path.join(self.sd, 'lua')
        base = os.path.join(work, 'assets', 'game_root')
        if self.dry:
            for entrada in juego['lua']:
                self.say('    $ pull %s from %s and apply the "%s" patch -> out/lua/%s'
                    % (entrada['entry'], entrada['wad'], entrada['patch'], entrada['out']))
            return
        sys.path.insert(0, os.path.join(work, 'tools'))  # tools/wad.py, the WAD reader mtg14_lua uses
        sys.path.insert(0, HERE)
        import mtg14_lua  # noqa: E402
        entradas = [dict(entrada, clase=entrada['patch']) for entrada in juego['lua']]
        try:
            hechos = mtg14_lua.generar(base, entradas, destino)
        except mtg14_lua.ErrorLua as e:
            self.fail('the menus: %s' % e)
        por_nombre = {entrada['out']: entrada for entrada in juego['lua']}
        for nombre, size in hechos:
            entrada = por_nombre[nombre]
            self.say('    %-54s %10s  %s' % (nombre, human(size), entrada.get('info', '')))
            h = sha256(os.path.join(destino, nombre))
            if entrada.get('sha256') and h != entrada['sha256']:
                self.say('    (warning) the SHA256 is not the one of the file tested on the console (%s... instead of '
                    '%s...): your copy of the game may be another version' % (h[:12], entrada['sha256'][:12]))

    # --- 5. pack -------------------------------------------------------------------------------------------------
    def pack_outputs(self):
        return [os.path.join(self.sd, "game_root" + ext) for ext in (".nxpack", ".nxidx")]

    def do_pack(self):
        self.step("data pack (game_root.nxpack + .nxidx)")
        out_dir = self.path("asset_pack_dir")
        self.run([sys.executable, os.path.join(self.root, "tools", "build_asset_pack.py"), self.gamedata,
                  "--out-dir", out_dir, "--verify"],
                 what="build and verify the game data pack", host=True)
        if not self.dry:
            os.makedirs(self.sd, exist_ok=True)
            base = os.path.join(out_dir, os.path.basename(self.gamedata))
            for ext in (".nxpack", ".nxidx"):
                shutil.copy2(base + ext, os.path.join(self.sd, "game_root" + ext))
        self.mark_done("pack")

    # --- 6. codegen ----------------------------------------------------------------------------------------------
    def fresh_build_dir(self, build, host=True):
        """A CMake build folder configured with another compiler cannot be reused: start it over."""
        cache = os.path.join(build, "CMakeCache.txt")
        if self.dry or not os.path.isfile(cache):
            return
        with open(cache, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        generator = re.search(r"^CMAKE_GENERATOR:\w+=(.*)$", text, re.M)
        compiler = re.search(r"^CMAKE_CXX_COMPILER:\w+=(.*)$", text, re.M)
        changed_generator = generator and generator.group(1).strip() != self.generator
        changed_compiler = host and compiler and os.path.normcase(os.path.abspath(compiler.group(1).strip())) != (
            os.path.normcase(os.path.abspath(self.clang_pp)))
        if changed_generator or changed_compiler:
            self.say("   the build tools changed: configuring " + build + " again")
            archive(build)

    def cmake_generator_args(self):
        return ["-G", self.generator, "-DCMAKE_MAKE_PROGRAM=" + self.build_program]

    def host_cmake_args(self):
        return self.cmake_generator_args() + ["-DCMAKE_BUILD_TYPE=Release",
                "-DCMAKE_C_COMPILER=" + self.clang, "-DCMAKE_CXX_COMPILER=" + self.clang_pp,
                "-DCMAKE_C_FLAGS=-march=x86-64-v2", "-DCMAKE_CXX_FLAGS=-march=x86-64-v2",
                "-DPython3_EXECUTABLE=" + sys.executable]

    def do_codegen(self):
        self.step("recompiled game code (ReXGlue code generator; this takes a while)")
        needed = ("FFmpeg", "sdl3", "glslang", "fmt", "tomlplusplus", "spirv-tools")
        missing = [name for name in needed if not os.path.isdir(os.path.join(self.sdk, "thirdparty", name))]
        if missing and not self.dry:
            self.fail("SDK dependencies missing: " + ", ".join(missing) + ". Run the installer without --skip deps.")
        host = self.path("host_build_dir")
        self.fresh_build_dir(host)
        self.run([self.cmake, "-S", self.sdk, "-B", host] + self.host_cmake_args(),
                 what="configure the code generator (host build)", host=True)
        self.run([self.cmake, "--build", host, "--target", "rexglue", "-j", str(self.args.jobs)], what="build rexglue", host=True)
        rexglue = self.find_rexglue(host)
        app = os.path.join(self.root, "app")
        generated = self.path("generated_dir")
        if os.path.isdir(generated) and not self.dry:
            archive(generated)  # an interrupted run: generate again from scratch
        env = dict(self.game["codegen"]["env"])
        env["REXGLUE_DUMP_IMAGE"] = os.path.join(self.root, "out", "default_image.bin")
        self.run([rexglue, "codegen", os.path.basename(self.game["sources"]["manifest"])], cwd=app, env=env,
                 what="default.xex -> C++ (app/generated)", host=True)
        if not self.dry:
            with open(os.path.join(generated, "codegen_profile.txt"), "w") as fh:
                fh.write(self.game["codegen"]["profile"])
        self.mark_done("codegen")

    def find_rexglue(self, host):
        best = None
        # The SDK's CMake writes its programs to sdk/out/<platform> (ignored by Git), not to the build folder.
        for base, _, files in [w for root in (host, os.path.join(self.sdk, "out")) for w in os.walk(root)]:
            for name in files:
                if name in ("rexglue.exe", "rexglue", "rexgluerd.exe", "rexgluerd"):
                    p = os.path.join(base, name)
                    if best is None or os.path.getmtime(p) > os.path.getmtime(best):
                        best = p
        if best is None and not self.dry:
            self.fail("the code generator was not built (no rexglue under %s)" % host)
        return best or os.path.join(host, "rexglue")

    # --- 7. shaders ----------------------------------------------------------------------------------------------
    def build_shader_tools(self):
        """SPIRV-Cross (built here with the same compiler) and uam (devkitPro's) for the deko3d shader chain."""
        tools = os.path.join(self.root, "out", "deko3d_tools")
        spirv_exe = os.path.join(tools, "spirv-cross-build", "spirv-cross.exe")
        uam_exe = os.path.join(tools, "uam-build", "uam.exe")
        if not os.path.isfile(os.path.join(self.spirv_cross, "CMakeLists.txt")) and not self.dry:
            self.fail("SPIRV-Cross is missing (%s): run the installer without --skip deps" % self.spirv_cross)
        build = os.path.join(tools, "spirv-cross-build")
        self.fresh_build_dir(build)
        self.run([self.cmake, "-S", self.spirv_cross, "-B", build] + self.host_cmake_args() +
                 ["-DSPIRV_CROSS_ENABLE_TESTS=OFF", "-DSPIRV_CROSS_SHARED=OFF", "-DSPIRV_CROSS_ENABLE_C_API=OFF",
                  "-DSPIRV_CROSS_CLI=ON"], what="configure SPIRV-Cross", host=True)
        self.run([self.cmake, "--build", build, "--target", "spirv-cross", "-j", str(self.args.jobs)],
                 what="build SPIRV-Cross", host=True)
        if not self.dry:
            if not os.path.isfile(spirv_exe):
                self.fail("SPIRV-Cross did not build: no " + spirv_exe)
            os.makedirs(os.path.dirname(uam_exe), exist_ok=True)
            shutil.copy2(self.uam, uam_exe)
        self.run([uam_exe, "--version"], what="uam (devkitPro's deko3d shader compiler)", host=True)

    def runtime_shaders(self, dump):
        """The shaders the game creates while it runs (see image_shaders / patched_shaders in the game's JSON): taken
        by name from the executable image the code generator wrote, or rebuilt from a WAD shader whose header the game
        rewrites. Each result is checked against its name (the XXH3-64 of the container)."""
        wanted = self.game.get("image_shaders", [])
        patched = self.game.get("patched_shaders", [])
        if not (wanted or patched):
            return
        image_dump = os.path.join(self.root, "out", "image_shader_dump")
        if wanted:
            image = os.path.join(self.root, "out", "default_image.bin")
            if not os.path.isfile(image) and not self.dry:
                self.fail("the executable image is missing (%s): run again with --redo codegen" % image)
            self.run([sys.executable, os.path.join(self.root, "tools", "renut_shader_dump.py"), "--image", image,
                      "--out", image_dump], what="shader containers stored in the executable", host=True)
        if self.dry:
            return
        import xxhash
        for name in wanted:
            source = os.path.join(image_dump, name + ".bin")
            if not os.path.isfile(source):
                self.fail("the executable image has no shader %s: is it the right game version?" % name)
            shutil.copy2(source, os.path.join(dump, name + ".bin"))
        for spec in patched:
            source = os.path.join(dump, spec["from"] + ".bin")
            if not os.path.isfile(source):
                self.fail("the game WADs have no shader %s: is it the right game version?" % spec["from"])
            with open(source, "rb") as fh:
                data = bytearray(fh.read())
            patch = bytes.fromhex(spec["bytes"])
            data[spec["offset"]:spec["offset"] + len(patch)] = patch
            if "%016x" % xxhash.xxh3_64(bytes(data)).intdigest() != spec["to"].split("_", 1)[1]:
                self.fail("rebuilding shader %s from %s did not give the expected container" % (spec["to"],
                                                                                                spec["from"]))
            with open(os.path.join(dump, spec["to"] + ".bin"), "wb") as fh:
                fh.write(bytes(data))
        self.say("   %d shaders the game makes at run time added (%d from the executable, %d rebuilt)"
                 % (len(wanted) + len(patched), len(wanted), len(patched)))

    def do_shaders(self):
        self.step("shaders (deko3d_glsl.bin and Renut's shader cache; this takes a while)")
        py = sys.executable
        self.build_shader_tools()
        dump = self.path("renut_dump")
        self.run([py, os.path.join(self.root, "tools", "shaders_wad.py"),
                  *[self.staged(name) for name in self.game["shader_wads"]],
                  "--out", dump], what="additional shader containers in the game WADs", host=True)
        self.runtime_shaders(dump)
        app = os.path.join(self.root, "app")
        pc = self.path("pc_build_dir")
        # Build only the host shader target, rather than the complete PC game.
        self.fresh_build_dir(pc)
        # Early alpha (tools/renut_early_alpha.py): as in the build tested on the console when the profile says so.
        early = "ON" if self.game.get("early_alpha", False) else "OFF"
        self.run([self.cmake, "-S", app, "-B", pc] + self.host_cmake_args() +
                 ["-DREXSDK_DIR=" + self.sdk, "-DMTG14_RENUT_RENDERER=ON", "-DMTG14_RENUT_PORT_SHADERS=OFF",
                  "-DBANJO_RENUT_EARLY_ALPHA=" + early, "-DPYTHON_EXECUTABLE=" + py, "-DPython3_EXECUTABLE=" + py],
                 what="configure the PC shader toolchain", host=True)
        self.run([self.cmake, "--build", pc, "--target", "renut_shader_cache_gen", "-j", str(self.args.jobs)],
                 what="build XenosRecomp and the shader metadata", host=True)
        xenos = os.path.join(pc, "xenos_recomp", "build", "XenosRecomp", "XenosRecomp.exe")
        glsl = os.path.join(self.path("shader_dir"), "glsl")
        spirv = os.path.join(self.path("shader_dir"), "spirv")
        cache = os.path.join(self.path("shader_dir"), "scratch_cache.cpp")
        env = {"BANJO_DEKO3D_SPIRV_DIR": spirv}
        if early == "ON":
            # The pixel shaders with their early alpha copy, as the host build above compiled them.
            override = os.path.join(pc, "renut_gpu", "early_alpha_hlsl")
            if not os.path.isdir(override):
                self.fail("the early alpha shaders were not written: " + override)
            env["BANJO_HLSL_OVERRIDE"] = override
        self.run([xenos, dump, cache,
                  os.path.join(self.root, "app", "thirdparty", "reblue-XenosRecomp", "XenosRecomp", "shader_common.h")],
                 env=env, what="the game's shaders -> SPIR-V + HLSL", host=True)
        self.run([py, os.path.join(self.root, "tools", "deko3d_shaders.py"), "--spirv", spirv,
                  "--out", self.path("shader_dir"), "--jobs", str(self.args.jobs)], what="SPIR-V -> GLSL", host=True)
        self.run([py, os.path.join(self.root, "tools", "deko3d_glsl_opt.py"), "--in", glsl,
                  "--out", os.path.join(self.path("shader_dir"), "glsl_opt"), "--check"],
                 what="the GLSL clean-up", host=True)
        self.run([py, os.path.join(self.root, "tools", "deko3d_shader_package.py"), "--glsl",
                  os.path.join(self.path("shader_dir"), "glsl_opt"), "--out", self.path("renut_switch")],
                 what="the GLSL package's source (deko3d_glsl_switch.cpp)", host=True)
        self.run([py, os.path.join(self.root, "tools", "renut_switch_shader_cache.py"), "--pc", pc],
                 what="Renut's shader cache for the Switch, from the PC build", host=True)
        self.run([py, os.path.join(self.root, "tools", "renut_release_shaders.py"), "--glsl",
                  os.path.join(self.path("shader_dir"), "glsl_opt")],
                 what="the shader table without SPIR-V and sd/deko3d_glsl.bin", host=True)
        self.mark_done("shaders")

    # --- 8. nro --------------------------------------------------------------------------------------------------
    def nro_identity(self):
        """Name, author and icon of the homebrew menu entry: command line, then settings.ini, then defaults."""
        settings = read_settings(self.args.settings)
        name = self.args.name or settings.get("name") or "Magic 2014"
        author = self.args.author or settings.get("author") or "Nispero"
        icon = os.path.abspath(self.args.icon) if self.args.icon else settings.get("icon") or ""
        if icon and not os.path.isabs(icon):
            icon = os.path.join(os.path.dirname(os.path.abspath(self.args.settings)), icon)
        if not icon:
            folder = os.path.abspath(self.args.input)
            for ext in (".png", ".jpg", ".jpeg", ".bmp", ".webp"):
                candidate = os.path.join(folder, "icon" + ext)
                if os.path.isfile(candidate):
                    icon = candidate
                    break
        for label, value, limit in (("name", name, 0x1FF), ("author", author, 0xFF)):
            if len(value.encode("utf-8")) > limit:
                self.fail("the %s in settings.ini is too long (at most %d bytes)" % (label, limit))
            if any(char in value for char in ('"', "\\", ";", "$", "\n", "\r")):
                self.fail("the %s in settings.ini contains a character CMake cannot pass safely" % label)
        if icon and not os.path.isfile(icon):
            self.fail("the icon file does not exist: " + icon)
        return name, author, icon

    def prepare_icon(self, icon):
        """Your icon, cropped to a square and saved as the 256x256 JPEG the homebrew menu shows."""
        target = os.path.join(self.root, "out", "icon.jpg")
        if self.dry:
            return
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if not icon:
            if os.path.isfile(target):
                archive(target)
            return
        from PIL import Image, ImageOps
        with Image.open(icon) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode in ("RGBA", "LA", "P"):
                image = image.convert("RGBA")
                background = Image.new("RGBA", image.size, (0, 0, 0, 255))
                background.alpha_composite(image)
                image = background
            square = ImageOps.fit(image.convert("RGB"), (256, 256), Image.LANCZOS)
            data_path = target + ".new"
            square.save(data_path, "JPEG", quality=92)
        # Replaced only when it changed, so an unchanged icon does not relink the NRO.
        if os.path.isfile(target) and open(target, "rb").read() == open(data_path, "rb").read():
            archive(data_path)
        else:
            os.replace(data_path, target)

    def do_nro(self):
        name, author, icon = self.nro_identity()
        self.step("the NRO (devkitA64; the first time this takes a long while)")
        self.say("   name: %s   author: %s   icon: %s" % (name, author, icon or "(devkitPro's default icon)"))
        self.prepare_icon(icon)
        build = self.path("build_dir")
        defines = ["-DMTG14_RENUT_RENDERER=ON", "-DMTG14_RENUT_PORT_SHADERS=OFF",
                   "-DMTG14_RENUT_RELEASE_SHADERS=" + ("ON" if self.game.get("release_shaders", True) else "OFF"),
                   "-DMTG14_SWITCH_LTO=" + ("ON" if self.args.lto else "OFF"), "-DMTG14_PGO=",
                   "-DREXSDK_DIR=" + self.sdk, "-DREXGLUE_SWITCH_NVK_SDK=" + (self.nvk or ""),
                   "-DMTG14_NRO_NAME=" + name, "-DMTG14_NRO_AUTHOR=" + author]
        self.fresh_build_dir(build, host=False)
        cmd = [self.cmake, "-S", os.path.join(self.root, "app"), "-B", build, *self.cmake_generator_args(),
               "-DCMAKE_BUILD_TYPE=Release",
               "-DCMAKE_TOOLCHAIN_FILE=" + os.path.join(self.root, "tools", "switch", "cmake",
                                                         "switch-devkitA64.cmake"),
               "-DPython3_EXECUTABLE=" + sys.executable, "-DPYTHON_EXECUTABLE=" + sys.executable] + defines
        self.run(cmd, what="configure for the console")
        self.run([self.cmake, "--build", build, "-j", str(self.args.jobs)], what="compile mtg14.nro")

    def write_nacp_title(self, nro, name, author):
        """Writes name and author into every language entry of the NRO's NACP as UTF-8, which is what the Homebrew
        Menu reads. (The command line of the build tools on Windows is not UTF-8, so letters like n-tilde or accents
        would come out garbled.)"""
        import struct
        with open(nro, "r+b") as fh:
            data = fh.read()
            size = struct.unpack_from("<I", data, 0x18)[0]
            if data[size:size + 4] != b"ASET":
                self.fail("the NRO has no asset section: " + nro)
            nacp_off, nacp_size = struct.unpack_from("<QQ", data, size + 0x18)
            if nacp_size < 0x3000:
                self.fail("the NRO has no NACP: " + nro)
            raw_name = name.encode("utf-8")[:0x1FF]
            raw_author = author.encode("utf-8")[:0xFF]
            for lang in range(16):
                entry = size + nacp_off + lang * 0x300
                fh.seek(entry)
                fh.write(raw_name + b"\0" * (0x200 - len(raw_name)))
                fh.write(raw_author + b"\0" * (0x100 - len(raw_author)))

    # --- 9. assemble ---------------------------------------------------------------------------------------------
    def do_assemble(self):
        self.step("the SD card folder: " + self.sd)
        nro = os.path.join(self.path("build_dir"), self.game["nro"])
        if not self.dry:
            if not os.path.isfile(nro):
                self.fail("the NRO was not built: " + nro)
            missing = [p for p in self.pack_outputs() if not os.path.isfile(p)]
            if missing:
                self.fail("the data pack is missing from the SD folder; run again with --redo pack")
            os.makedirs(self.sd, exist_ok=True)
            shutil.copy2(nro, os.path.join(self.sd, self.game["nro"]))
            name, author, _ = self.nro_identity()
            self.write_nacp_title(os.path.join(self.sd, self.game["nro"]), name, author)
            if self.game.get("release_shaders", True):
                glsl = os.path.join(self.path("renut_release"), "sd", "deko3d_glsl.bin")
                if os.path.isfile(glsl):
                    shutil.copy2(glsl, os.path.join(self.sd, "deko3d_glsl.bin"))
                else:
                    self.fail("Required shader package is missing: " + glsl)
            else:
                # The shaders are inside the NRO: a deko3d_glsl.bin left by an older build is not used.
                archive(os.path.join(self.sd, "deko3d_glsl.bin"))
            cfg = self.game.get("switch_config")
            if cfg:  # Magic 2014 writes its own mtg14.toml at the first start: nothing to write here.
                lines = ["# " + self.game["title"] + " for the Nintendo Switch: your options.",
                         "# Written by the installer; the game also writes this file at its first start when it is "
                         "missing.", ""]
                for key, value in cfg["keys"].items():
                    if isinstance(value, bool):
                        lines.append("%s = %s" % (key, "true" if value else "false"))
                    elif isinstance(value, str):
                        lines.append('%s = "%s"' % (key, value))
                    else:
                        lines.append("%s = %s" % (key, value))
                config_path = os.path.join(self.sd, cfg["toml"])
                if not os.path.isfile(config_path):
                    with open(config_path, "w", encoding="utf-8") as fh:
                        fh.write("\n".join(lines) + "\n")
            dlc_dir = os.path.join(self.sd, "dlc")
            selected = {spec["package"]: (spec, path) for spec, path in self.dlc}
            if os.path.isdir(dlc_dir):
                for spec in self.game["dlc_packages"]:
                    if spec["package"] not in selected:
                        archive(os.path.join(dlc_dir, spec["package"]))
            if selected:
                os.makedirs(dlc_dir, exist_ok=True)
                for name, (spec, path) in selected.items():
                    target = os.path.join(dlc_dir, name)
                    if not os.path.isfile(target) or sha256(target) != spec["sha256"]:
                        shutil.copy2(path, target)
            manifest = os.path.join(self.sd_root, "SHA256_" + self.game["sdcard_folder"] + ".txt")
            with open(manifest, "w", encoding="ascii") as stream:
                for base, dirs, files in os.walk(self.sd):
                    dirs.sort()
                    for name in sorted(files):
                        file_path = os.path.join(base, name)
                        rel = os.path.relpath(file_path, self.sd).replace(os.sep, "/")
                        stream.write(sha256(file_path) + " *./" + rel + "\n")
        self.show_sd_folder()

    def show_sd_folder(self):
        self.say("")
        if os.path.isdir(self.sd):
            total = 0
            for base, dirs, files in os.walk(self.sd):
                rel = os.path.relpath(base, self.sd).replace(os.sep, "/")
                if rel == ".":
                    rel = ""
                for name in sorted(files):
                    p = os.path.join(base, name)
                    size = os.path.getsize(p)
                    total += size
                    self.say("   %-42s %10s" % ((rel + "/" if rel else "") + name, human(size)))
            self.say("")
            self.say("   %-42s %10s" % ("total", human(total)))
        self.say("")
        self.say("READY. Copy the folder")
        self.say("    " + self.sd)
        self.say("to the SD card as  sdmc:/switch/" + self.game["sdcard_folder"] + "/")
        self.say("(or copy the whole 'switch' folder to the root of the SD card).")
        self.say("")
        self.say("Start it with a title takeover: hold R while you open any installed game, then pick it in the")
        self.say("Homebrew Menu. From the Album it does not get enough memory. When you update, copy the new files")
        self.say("over the old ones; do not delete the folder on the SD card: your saves and settings live in it.")

    # --- toolchain -----------------------------------------------------------------------------------------------
    def vs_installs(self):
        vswhere = os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                               "Microsoft Visual Studio", "Installer", "vswhere.exe")
        if not os.path.isfile(vswhere):
            return []
        try:
            out = subprocess.run([vswhere, "-all", "-products", "*", "-sort", "-requires",
                                  "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                                  "-property", "installationPath"], capture_output=True, text=True).stdout
        except OSError:
            return []
        return [line.strip() for line in out.splitlines() if line.strip()]

    def load_vs_environment(self, installs):
        """The environment of a Visual Studio x64 developer prompt (INCLUDE, LIB, PATH): the PC-side builds need
        the Windows headers and libraries, which clang only finds reliably there."""
        self.host_env = dict(os.environ)
        for vs in installs:
            vcvars = os.path.join(vs, "VC", "Auxiliary", "Build", "vcvars64.bat")
            if not os.path.isfile(vcvars):
                continue
            try:
                out = subprocess.run('cmd /s /c ""%s" >nul 2>&1 && set"' % vcvars, capture_output=True,
                                     text=True, errors="replace", shell=False).stdout
            except OSError:
                continue
            env = {}
            for line in out.splitlines():
                if "=" in line and not line.startswith("="):
                    key, value = line.split("=", 1)
                    env[key] = value
            if env.get("INCLUDE") and env.get("LIB"):
                self.host_env = env
                self.vs_dir = vs
                return True
        return False

    def clang_version(self, clang):
        """The major version, or None if it is not a usable clang: on Windows it must target the Visual Studio
        libraries (official LLVM or Visual Studio's own clang), not MinGW."""
        try:
            out = subprocess.run([clang, "--version"], capture_output=True, text=True).stdout
        except OSError:
            return None
        m = re.search(r"clang version (\d+)", out)
        target = re.search(r"Target:\s*(\S+)", out)
        if os.name == "nt" and target and "msvc" not in target.group(1):
            return None
        return int(m.group(1)) if m else None

    def find_toolchain(self):
        env = os.environ.get
        vs = self.vs_installs() if os.name == "nt" else []
        self.vs_dir = None
        if not (os.name == "nt" and self.load_vs_environment(vs)):
            self.host_env = dict(os.environ)
        vs_cmake = [os.path.join(v, "Common7", "IDE", "CommonExtensions", "Microsoft", "CMake") for v in vs]

        def first(candidates):
            for c in candidates:
                if c and os.path.isfile(c) and not is_msys(c):
                    return c
            return None

        exe = ".exe" if os.name == "nt" else ""
        self.cmake = first([env("CMAKE"), shutil.which("cmake")] +
                           [os.path.join(c, "CMake", "bin", "cmake.exe") for c in vs_cmake] +
                           [r"C:\Program Files\CMake\bin\cmake.exe"])
        self.ninja = first([env("NINJA"), shutil.which("ninja")] +
                           [os.path.join(c, "Ninja", "ninja.exe") for c in vs_cmake])
        make_override = env("MTG14_MAKE")
        self.generator = "MinGW Makefiles" if make_override else "Ninja"
        self.build_program = (first([shutil.which(make_override)]) if make_override else self.ninja)
        clang_dirs = [None, r"C:\Program Files\LLVM\bin"] + [os.path.join(v, "VC", "Tools", "Llvm", "x64", "bin")
                                                             for v in vs]
        self.clang = self.clang_pp = None
        for d in clang_dirs:
            if d is None:
                c, cpp = env("MTG14_CLANG") or shutil.which("clang"), env("MTG14_CLANGXX") or shutil.which("clang++")
            else:
                c, cpp = os.path.join(d, "clang" + exe), os.path.join(d, "clang++" + exe)
            if first([c]) and first([cpp]) and (self.clang_version(c) or 0) >= 18:
                self.clang, self.clang_pp = c, cpp
                break
        self.git = shutil.which("git")
        self.nvk = self.args.nvk_sdk or env("MTG14_NVK_SDK") or ""
        # devkitPro's installer sets DEVKITPRO to its MSYS path (/opt/devkitpro), which CMake on Windows cannot
        # use (and Git Bash turns into a path under Git's folder): take the first candidate that really has it.
        candidates = [env("DEVKITPRO"), "C:/devkitPro", "/opt/devkitpro"]
        if os.name == "nt":
            candidates = [c for c in candidates if c and not c.startswith("/")]
        devkit = "C:/devkitPro"
        for c in candidates:
            if c and os.path.isdir(os.path.join(c, "devkitA64")):
                devkit = c.replace("\\", "/")
                break
        self.devkitpro = devkit
        if os.path.isdir(devkit):
            os.environ["DEVKITPRO"] = devkit
        if self.clang:
            # tools/build_asset_pack.py compiles its hash helper in the Visual Studio environment.
            self.host_env["MTG14_CLANG"] = self.clang
        self.uam = os.path.join(devkit, "tools", "bin", "uam" + exe)
        # PC-side builds: the chosen CMake, Ninja and clang first, and no MSYS2 folder (devkitPro's MSYS2 puts its
        # own ninja/cmake/sh on the PATH, and subprojects that look them up there break).
        key = next((k for k in self.host_env if k.upper() == "PATH"), "PATH")
        parts = [p for p in self.host_env.get(key, "").split(os.pathsep)
                 if p and not is_msys(p + "/") and "/msys64/" not in p.replace("\\", "/").lower()]
        first_dirs = [os.path.dirname(x) for x in (self.build_program, self.cmake, self.clang) if x]
        self.host_env[key] = os.pathsep.join(first_dirs + parts)

        if sys.version_info < (3, 8):
            self.missing["python"] = "Python 3.8 or newer (this is %d.%d)" % sys.version_info[:2]
        if not self.git:
            self.missing["git"] = "git"
        if not self.vs_dir and os.name == "nt":
            self.missing["msvc"] = "Visual Studio Build Tools with the C++ workload"
        if not self.cmake:
            self.missing["cmake"] = "CMake (not the one of MSYS2/devkitPro)"
        if not self.build_program:
            self.missing["ninja"] = ("MTG14_MAKE must point to native mingw32-make.exe" if make_override
                                     else "Ninja (not the one of MSYS2/devkitPro)")
        if not self.clang:
            self.missing["clang"] = "LLVM clang 18 or newer"
        gcc = os.path.join(devkit, "devkitA64", "bin", "aarch64-none-elf-gcc" + exe)
        parts = [gcc, os.path.join(devkit, "libnx", "lib", "libnx.a"),
                 os.path.join(devkit, "libnx", "lib", "libdeko3d.a"), self.uam,
                 os.path.join(devkit, "tools", "bin", "elf2nro" + exe)]
        if not all(os.path.isfile(p) for p in parts):
            self.missing["devkitpro"] = ("devkitPro with devkitA64, libnx, deko3d and uam (found: %s)"
                                         % (devkit if os.path.isdir(devkit) else "nothing"))
        try:
            import PIL  # noqa: F401
            import numpy  # noqa: F401
            import xxhash  # noqa: F401
            import zstandard  # noqa: F401
        except ImportError:
            self.missing["pillow"] = "the Python packages Pillow, numpy, xxhash and zstandard"

    def show_toolchain(self):
        for label, value in (("vs", self.vs_dir), ("cmake", self.cmake), (self.generator, self.build_program), ("clang", self.clang),
                             ("git", self.git), ("devkitPro", self.devkitpro), ("python", sys.executable)):
            self.say("   %-10s %s" % (label, value or "(missing)"))


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="install.py", description="Build the Nintendo Switch folder of Magic 2014 from your own game files. "
                                      "Nothing of the game is part of this repository.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Usually you only double-click build.bat. See README.md.")
    ap.add_argument("--game", default="mtg14", help=argparse.SUPPRESS)
    ap.add_argument("--input", default=DEFAULT_INPUT, help="folder with your game files (default: input/)")
    ap.add_argument("--out", default=DEFAULT_OUT, help="output folder (default: output/)")
    ap.add_argument("--settings", default=SETTINGS, help="name/author/icon settings file (default: settings.ini)")
    ap.add_argument("--name", help="name shown in the Homebrew Menu (overrides settings.ini)")
    ap.add_argument("--author", help="author shown in the Homebrew Menu (overrides settings.ini)")
    ap.add_argument("--icon", help="icon image, any size (PNG/JPG); default: input/icon.png or .jpg")
    ap.add_argument("--xex", help="your default.xex (instead of searching input/)")
    ap.add_argument("--xexp", help="the Title Update's default.xexp")
    ap.add_argument("--data", help="folder with your extracted game files (DATA_CORE.WAD, Movies, ...)")
    ap.add_argument("--tu", help="folder with the Title Update's UPDATE_DATA_*.WAD, if they are not with --data")
    ap.add_argument("--dlc", help="folder with the DLC packages (with --data; searched recursively)")
    ap.add_argument("--stage", "--work", help="work folder (default: <out>/work)")
    ap.add_argument("--nvk-sdk", help="optional Mesa portlibs/switch folder for NVK")
    ap.add_argument("--lto", action="store_true", help="enable LTO for the Switch build")
    ap.add_argument("--sdk", help="SDK source tree (default: sdk/ in this repository)")
    ap.add_argument("--thirdparty", help="local folder with plume, uam, imgui and reblue-XenosRecomp "
                                         "(default: downloaded to deps/)")
    ap.add_argument("--spirv-cross-source", help="local SPIRV-Cross sources (default: downloaded to deps/)")
    ap.add_argument("--jobs", type=int, default=min(6, os.cpu_count() or 4),
                    help="parallel compile jobs (default: up to 6)")
    ap.add_argument("--dry-run", action="store_true", help="print the steps and their commands, run nothing")
    ap.add_argument("--only", help="run only these steps (comma separated)")
    ap.add_argument("--skip", help="run every step but these")
    ap.add_argument("--redo", help="run these steps again even if they finished (comma separated, or 'all')")
    ap.add_argument("--list-steps", action="store_true", help="print the steps and exit")
    ap.add_argument("--check", action="store_true", help="only check the programs and the game files")
    args = ap.parse_args(argv)

    if args.jobs < 1:
        ap.error("--jobs must be at least 1")
    if args.list_steps:
        print("Steps of this installer:")
        for name, text in STEP_HELP:
            print("  %-10s %s" % (name, text))
        return 0
    if not os.path.isfile(os.path.join(GAMES, args.game + ".json")):
        ap.error("no install/games/%s.json (the games this installer knows)" % args.game)
    names = [name for name, _ in STEP_HELP]
    for option in ("only", "skip", "redo"):
        values = {s.strip() for s in (getattr(args, option) or "").split(",") if s.strip()} - {"all"}
        if values - set(names):
            ap.error("unknown steps in --%s: %s" % (option, ", ".join(sorted(values - set(names)))))

    work = os.path.abspath(args.stage or os.path.join(args.out, "work"))
    if os.name == "nt" and not args.dry_run:
        # The compilers write object files whose names repeat the whole source path: past ~260 characters
        # devkitA64's GCC cannot open them, and it does not handle non-English letters in paths either.
        if len(work) > 75:
            raise SystemExit("This folder's path is too long for the compilers (%d characters):\n  %s\n"
                             "Move the whole folder somewhere short, for example C:\\m14-nx, and run it again."
                             % (len(work), work))
        if any(ord(c) > 127 for c in work):
            raise SystemExit("This folder's path has letters the compilers cannot handle:\n  %s\n"
                             "Move the whole folder somewhere with a plain path, for example C:\\m14-nx, "
                             "and run it again." % work)
    inst = Installer(args)
    if args.dry_run:
        return run_install(inst, args, names)
    with lock_output(inst.out):
        stdout = sys.stdout
        tee = Tee(stdout, os.path.join(inst.out, "build.log"))
        sys.stdout = tee
        try:
            return run_install(inst, args, names)
        finally:
            sys.stdout = stdout
            tee.log.close()


def run_install(inst, args, names):
    print("")
    print("=" * 78)
    print(inst.game["title"] + "  ->  " + inst.sd)
    inst.find_toolchain()
    inst.show_toolchain()
    if args.dry_run:
        print("(dry run: nothing is written)")

    steps = names
    if args.only:
        wanted = {s.strip() for s in args.only.split(",")}
        steps = [s for s in steps if s in wanted]
    if args.skip:
        skip = {s.strip() for s in args.skip.split(",")}
        steps = [s for s in steps if s not in skip]
    if args.check:
        steps = ["verify"]
        needed = ["python"] + sorted(set(k for s in names for k in STEP_TOOLS.get(s, ())))
        ok = inst.ask_missing(needed)
        inst.do_verify()
        print("")
        print("everything is ready" if ok else "programs are missing (see above)")
        return 0 if ok else 1
    needed = ["python"] + sorted(set(k for s in steps for k in STEP_TOOLS.get(s, ())))
    inst.ask_missing(needed)

    redo = {s.strip() for s in (args.redo or "").split(",") if s.strip()}
    if "all" in redo:
        redo = set(names)
    handlers = {"deps": inst.do_deps, "verify": inst.do_verify, "stage": inst.do_stage, "icons": inst.do_icons,
                "lua": inst.do_lua, "pack": inst.do_pack, "codegen": inst.do_codegen,
                "shaders": inst.do_shaders, "nro": inst.do_nro, "assemble": inst.do_assemble}
    needs_files = {"stage", "icons", "lua", "assemble"}
    if any(s in steps for s in needs_files) and "verify" not in steps:
        inst.do_verify()
    inst.sync_sources()
    if redo & {"stage", "icons", "codegen"}:
        for name in ("pack", "shaders"):
            if (name == "pack" and redo & {"stage", "icons"}) or (name == "shaders" and redo & {"stage", "codegen"}):
                archive(os.path.join(inst.done_dir, name))
    for name in steps:
        if name in RESUMABLE and name not in redo and inst.is_done(name):
            if name != "pack" or all(os.path.isfile(p) for p in inst.pack_outputs()):
                print("")
                print("== %s: already done (use --redo %s to repeat it)" % (name, name))
                continue
        handlers[name]()
    print("")
    print("done" if not args.dry_run else "dry run finished: nothing was written")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print("\nERROR: " + str(exc), flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nstopped. Run the installer again to continue where it stopped.")
        sys.exit(130)

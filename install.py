#!/usr/bin/env python3
"""Offline Linux installer for SuperSensor and its optional NVIDIA helper."""
import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
HELPER = "nvidia-gpu-sensors"


def has_nvidia(pci=Path("/sys/bus/pci/devices"), proc=Path("/proc/driver/nvidia/gpus")):
    # Works before the driver is loaded. Ignore NVIDIA audio and USB functions.
    if any(proc.glob("*/information")):
        return True
    for dev in pci.glob("*"):
        try:
            if (int((dev / "vendor").read_text(), 16) == 0x10de and
                    int((dev / "class").read_text(), 16) >> 16 == 0x03):
                return True
        except (ValueError, OSError):
            continue
    return False


def helper_source(root, tmp, machine, source):
    if source:
        path = Path(source).expanduser()
        if not path.is_file():
            raise SystemExit(f"Helper not found at {path}")
        return path

    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine.lower(), machine.lower())
    if arch not in ("x86_64", "aarch64"):
        raise SystemExit(f"No bundled helper for {machine}. Use --gpu-sensors no or --source PATH.")
    binaries = root / "bin"
    if binaries.exists():
        path = binaries / f"{HELPER}-linux-{arch}"
        checksums = (binaries / "SHA256SUMS").read_text().splitlines()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if f"{digest}  {path.name}" not in checksums:
            raise SystemExit(f"Checksum mismatch for {path.name}. Download the release again.")
        return path

    # Git source checkouts have the same patched helper source as the release.
    cc = os.environ.get("CC", "cc")
    if not shutil.which(cc):
        raise SystemExit("Install a C compiler, use the prebuilt Linux release or pass --gpu-sensors no.")
    path = tmp / HELPER
    src = root / "third_party" / HELPER / (HELPER + ".c")
    subprocess.run([cc, "-std=c11", "-O2", str(src), "-o", str(path)], check=True)
    return path


def install(bindir, mode="auto", source=None, helper_only=False, root=ROOT):
    if platform.system() != "Linux":
        raise SystemExit("SuperSensor requires Linux.")
    with tempfile.TemporaryDirectory() as work:
        files = []
        if helper_only or mode == "yes" or (mode == "auto" and has_nvidia()):
            path = helper_source(root, Path(work), platform.machine(), source)
            files.append((path, HELPER))
        elif mode == "auto":
            print("No NVIDIA GPU detected. Skipping the NVIDIA helper.")
        if not helper_only:
            files.append((root / "supersensor.py", "supersensor"))

        parent = bindir.absolute()
        while not parent.exists():
            parent = parent.parent
        sudo = [] if os.access(parent, os.W_OK) else ["sudo"]
        for src, name in files:
            dest = bindir / name
            if dest.is_file() and os.access(dest, os.X_OK) and dest.read_bytes() == src.read_bytes():
                print(f"Already installed {dest}")
                continue
            # Preserve a previously installed standalone helper on upgrades.
            backup = ["--backup=numbered"] if name == HELPER and dest.exists() else []
            subprocess.run(sudo + ["install", "-D", "-m", "0755"] + backup +
                           ["--", str(src), str(dest)], check=True)
            print(f"Installed {dest}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindir", type=Path, default=Path("/usr/local/bin"))
    parser.add_argument("--gpu-sensors", choices=["auto", "yes", "no"], default="auto")
    parser.add_argument("--source", help="use a specific helper binary")
    parser.add_argument("--helper-only", action="store_true", help="force a helper-only install")
    args = parser.parse_args()
    try:
        install(args.bindir, args.gpu_sensors, args.source, args.helper_only)
    except (OSError, subprocess.CalledProcessError) as err:
        parser.exit(1, f"Installation failed. {err}\n")


if __name__ == "__main__":
    main()

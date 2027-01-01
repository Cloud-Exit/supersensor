#!/usr/bin/env python3
import argparse, glob, itertools, json, os, re, shutil, subprocess, sys, threading, time
from collections import Counter
from functools import lru_cache
from math import ceil
from pathlib import Path

PROG = "supersensor"
__version__ = "0.1.0"

# Vendors we know how to read. Everything is optional and detected at runtime, so a
# machine with one vendor, the other, or both works with no configuration.
VENDOR_NVIDIA = 0x10DE
VENDOR_AMD = 0x1002

# ---- ANSI helpers ---------------------------------------------------------
RESET = "\033[0m"; BOLD = "\033[1m"; DIM = "\033[2m"
FG = {"green": "\033[32m", "yellow": "\033[33m", "red": "\033[31m",
      "cyan": "\033[36m", "blue": "\033[34m", "grey": "\033[90m"}
COLOR = True  # toggled off for non-tty / --no-color


def c(text, color):
    return f"{FG[color]}{text}{RESET}" if COLOR and color in FG else text


def bold(text):
    return f"{BOLD}{text}{RESET}" if COLOR else text


def parse_args():
    p = argparse.ArgumentParser(
        prog=PROG, allow_abbrev=False,
        description="supersensor: mini-nvtop live monitor — GPU (NVIDIA nvidia-smi, "
                    "auto-detected AMD), CPU usage/power (turbostat/RAPL), DDR5 DIMM temps, and "
                    "Aquacomputer High Flow Next coolant temp + flow")
    p.add_argument("--version", action="version", version=PROG + " " + __version__)
    p.add_argument("--interval", type=float, default=1.0, help="refresh interval in seconds (default: 1)")
    p.add_argument("--once", action="store_true", help="print a single frame and exit")
    p.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    p.add_argument("--gpu-sensors", metavar="PATH", default=None,
                   help="path to nvidia-gpu-sensors binary (for GPU mem/hot-spot temps; "
                        "auto-detected, or set SUPERSENSOR_GPU_SENSORS)")
    p.add_argument("--no-autolearn", action="store_true",
                   help="skip the one-time per-GPU load used to identify which sensor row "
                        "belongs to which GPU (those columns stay blank until it runs)")
    p.add_argument("--vendor", choices=("auto", "nvidia", "amd"), default="auto",
                   help="limit GPU collection to one vendor (default: auto-detect both)")
    p.add_argument("--enable-dimms", action="store_true",
                   help="set up WRX90 DIMM sensors for this boot, show readings and exit (root)")
    p.add_argument("--probe-dimms", action="store_true",
                   help="with --enable-dimms on ASUS only, check unregistered hubs on "
                        "AMD I2C controller UIDs 1 and 2 at 0x50-0x53")
    args = p.parse_args()
    if args.probe_dimms and not args.enable_dimms:
        p.error("--probe-dimms requires --enable-dimms")
    return args


# ---- PCI discovery --------------------------------------------------------
# Both vendors are found by walking /sys/bus/pci, which exists wherever the GPUs do
# -- including a container with /sys mounted and no vendor userspace at all. Display
# class (0x03) covers VGA and 3D controllers; audio/USB functions of a card are 0x04
# and 0x0c and are filtered out by it.
_PCI_IDS_FILES = ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids",
                  "/usr/share/pciids/pci.ids", "/var/lib/pciutils/pci.ids")
_pci_names = None
_pci_name_cache = {}


def _read_text(path):
    """Stripped file contents, or None if unreadable/empty (a sensor that is absent)."""
    try:
        with open(path) as fh:
            return fh.read().strip()
    except (OSError, ValueError):
        return None


def _read_int(path):
    v = _read_text(path)
    if v is None:
        return None
    try:
        return int(v, 0)
    except ValueError:
        return None


def _load_pci_names():
    """Parse pci.ids into {(vendor, device): name}, plus a subtree fallback.

    pci.ids is the same table lspci uses. Kernel sysfs gives only numeric ids, and a
    card's marketing name is the one thing that makes the display readable, so read it
    from the file rather than printing "1002:7551". Absent/odd file -> {} and ids are
    shown instead."""
    global _pci_names
    if _pci_names is not None:
        return _pci_names
    names = {}
    for path in _PCI_IDS_FILES:
        try:
            with open(path, "r", errors="replace") as fh:
                vend = dev = None
                for line in fh:
                    if line.startswith("#") or not line.strip():
                        continue
                    if not line[0].isspace():                  # vendor line: "1002  AMD/ATI"
                        parts = line.split(None, 1)
                        if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{4}", parts[0]):
                            vend, dev = int(parts[0], 16), None
                            names.setdefault(("v", vend), parts[1].strip())
                        else:
                            vend = dev = None
                    elif vend is not None and line.startswith("\t") and not line.startswith("\t\t"):
                        parts = line.strip().split(None, 1)    # device line: "7551  Navi 48 [...]"
                        if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{4}", parts[0]):
                            dev = int(parts[0], 16)
                            names[(vend, dev)] = parts[1].strip()
        except OSError:
            continue
        if names:
            break
    _pci_names = names
    return names


def _pci_name(vendor, device, subvendor=None, subdevice=None):
    """Marketing name for a PCI id from pci.ids; '' if the table has no entry.

    A subsystem entry ("1da2 e490  Sapphire Pulse ...") is preferred over the chip
    name because it is what the card actually is, but most cards only have the chip
    entry, which still beats a bare hex id.

    Memoised on the full id tuple: the subsystem pass scans the 1.6MB table line by
    line, and this is called once per card per frame."""
    key = (vendor, device, subvendor, subdevice)
    if key in _pci_name_cache:
        return _pci_name_cache[key]
    _pci_name_cache[key] = name = _pci_name_uncached(*key)
    return name


def _pci_name_uncached(vendor, device, subvendor=None, subdevice=None):
    names = _load_pci_names()
    if subvendor is not None and subdevice is not None:
        # Subsystem table nests as vendor -> device -> "subvend subdev  name".
        for path in _PCI_IDS_FILES:
            try:
                with open(path, "r", errors="replace") as fh:
                    want_v = "%04x  " % vendor
                    want_d = "\t%04x  " % device
                    in_v = in_d = False
                    for line in fh:
                        if not line.strip():
                            continue
                        if not line[0].isspace():          # vendor line
                            in_v = line.startswith(want_v)
                            in_d = False
                        elif in_v and line.startswith("\t") and not line.startswith("\t\t"):
                            in_d = line.startswith(want_d)  # device line
                        elif in_v and in_d and line.startswith("\t\t"):
                            parts = line.strip().split(None, 2)
                            if len(parts) == 3:
                                try:
                                    if (int(parts[0], 16), int(parts[1], 16)) == (subvendor, subdevice):
                                        return parts[2].strip()
                                except ValueError:
                                    pass
            except OSError:
                continue
            break
    return names.get((vendor, device), "")


@lru_cache(maxsize=64)
def _udev_model(devpath):
    """udev's hardware database can know newer cards missing from pci.ids."""
    try:
        result = subprocess.run(
            ["udevadm", "info", "--query=property", "--path", devpath],
            capture_output=True, text=True, errors="replace", timeout=1, check=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in result.stdout.splitlines():
        if line.startswith("ID_MODEL_FROM_DATABASE="):
            return line.split("=", 1)[1].strip()
    return ""


def _amd_name(devpath, vendor, device, subv, subd):
    name = _pci_name(vendor, device, subv, subd) or _udev_model(devpath) or "AMD GPU"
    # PCI databases often put the model after a chip codename, e.g. Navi 48 [Radeon ...].
    model = re.search(r"\[((?:Radeon|Instinct)\b[^\[\]]*)\]$", name, re.I)
    return model[1] if model else name


def _pci_display_devices():
    """[(devpath, bus, vendor, device, subvendor, subdevice, driver)] for display-class
    PCI devices.

    NVIDIA and AMD cards are both reached this way, so autodetection needs no notion of
    "which vendor is present" up front: whichever ones enumerate are read, and a host
    with both shows both. devpath is returned rather than reconstructed from bus, so the
    readers find each card's hwmon/DRM nodes by path identity."""
    out = []
    for dev in sorted(glob.glob("/sys/bus/pci/devices/*")):
        cls = _read_int(os.path.join(dev, "class"))
        if cls is None or (cls >> 16) != 0x03:        # 0x03xxxx = display controller
            continue
        sub = _read_int(os.path.join(dev, "subsystem_vendor"))
        subdev = _read_int(os.path.join(dev, "subsystem_device"))
        try:
            # driver is a symlink to .../drivers/amdgpu; take the leaf of its real target.
            driver = os.path.basename(os.path.realpath(os.path.join(dev, "driver")))
        except OSError:
            driver = ""
        if driver == "driver":                         # unreadable/odd link: fall back to name
            driver = _read_text(os.path.join(dev, "driver", "module", "name")) or ""
        out.append((dev, os.path.basename(dev), _read_int(os.path.join(dev, "vendor")),
                    _read_int(os.path.join(dev, "device")), sub, subdev, driver))
    return out


def _hwmon_for(devpath):
    """hwmon directory belonging to the PCI device at `devpath`, or None.

    A card's sensors hang off its own PCI device, so matching on the resolved sysfs
    path ties a hwmon node to exactly one card. Name-based matching (any hwmon called
    "amdgpu") would be wrong on a multi-AMD-card host: it would hand every card the
    first card's temperatures."""
    real = os.path.realpath(devpath)
    for hw in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if os.path.realpath(os.path.join(hw, "device")) == real:
                return hw
        except OSError:
            continue
    return None


def _drm_for(devpath):
    """DRM card node belonging to the PCI device at `devpath`, or None."""
    real = os.path.realpath(devpath)
    for card in glob.glob("/sys/class/drm/card[0-9]*"):
        if "-" in os.path.basename(card):             # connector node, not the card
            continue
        try:
            if os.path.realpath(os.path.join(card, "device")) == real:
                return card
        except OSError:
            continue
    return None


# ---- GPU (AMD, sysfs) -----------------------------------------------------
def _fdinfo_engine_ns(cards):
    """{canonical bus: busy nanoseconds} across all DRM clients, for every card at once.

    amdgpu's gpu_busy_percent is absent on some kernels and on APUs, and reads 0 when no
    client in this namespace holds the device open. The per-client DRM fdinfo counters
    are what nvtop uses, and they cover the case gpu_busy_percent does not: work
    submitted by a process (or container) elsewhere on the machine.

    Every fdinfo file names its own card via drm-pdev, so one walk serves all cards --
    with N cards a per-card scan would re-read every process's descriptors N times."""
    want = {_canon_bus(os.path.basename(os.path.realpath(os.path.join(c, "device"))))
            for c in cards}
    totals = {}
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return totals
    for pid in pids:
        d = "/proc/%s/fdinfo" % pid
        try:
            fds = os.listdir(d)
        except OSError:
            continue
        for fd in fds:
            try:
                with open(os.path.join(d, fd)) as fh:
                    dev = engine = None
                    for line in fh:
                        if line.startswith("drm-pdev:"):
                            dev = line.split(":", 1)[1].strip()
                        elif line.startswith("drm-engine-gfx:"):
                            engine = line.split(":", 1)[1].strip().split()[0]
                        elif line.startswith("drm-engine-compute:") and engine is None:
                            engine = line.split(":", 1)[1].strip().split()[0]
            except (OSError, ValueError, IndexError):
                continue
            bus = _canon_bus(dev) if dev else None
            if bus in want and engine:
                try:
                    totals[bus] = totals.get(bus, 0) + int(engine)
                except ValueError:
                    pass
    return totals


class _FdinfoBusy:
    """Turns the cumulative fdinfo engine counter into a busy percentage over time.

    One instance per card. The first sample has no interval to divide by, so it reports
    nothing rather than a bogus number; from the second frame on the delta over the real
    elapsed time gives a genuine utilisation figure."""
    def __init__(self):
        self.prev = None

    def update(self, ns):
        """`ns` is this frame's cumulative counter for the card, or None if unreadable."""
        t = time.monotonic()
        if ns is None:
            return None
        prev_pair, self.prev = self.prev, (ns, t)
        if prev_pair is None:
            return None                                # first sample: no interval yet
        prev, pt = prev_pair
        if t <= pt or ns < prev:                       # counter reset, or clock skew
            return None
        return max(0.0, min(100.0, 100.0 * (ns - prev) / ((t - pt) * 1e9)))


def _power_watts(uw):
    """MicroWatts from sysfs -> Watts, repairing a 32-bit underflow.

    Some amdgpu/SMU combinations publish a signed counter through an unsigned attribute,
    so a value a hair below zero arrives as ~4294967295 (observed: 4294967235, which is
    -61 uW). Read literally that is 4295W -- larger than the card's own power cap, which
    is the giveaway. Anything above a plausible ceiling is therefore reinterpreted as the
    signed value it was meant to be."""
    if uw > 100_000_000:                      # > 100W in uW: past any real board power
        signed = uw - 2 ** 32
        if abs(signed) < 100_000_000:
            # A hair below zero is just counter jitter; report it as 0 rather than
            # letting it reach the frame as "-0W".
            return max(0.0, signed) / 1e6
    return uw / 1e6


def _hwmon_temp(hw, wanted):
    """Temperature in C for the temp channel whose label matches `wanted`.

    amdgpu labels its channels "edge", "junction", "mem"; matching the label rather
    than the index keeps working if a kernel orders or omits channels differently.

    `wanted` may be a tuple, and an empty string matches an unlabelled channel: the
    older radeon driver exposes a bare unlabelled temp1_input, and a label-only match
    would leave such a card rendering its name and nothing else."""
    wanted = (wanted,) if isinstance(wanted, str) else wanted
    for tf in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
        if (_read_text(tf.replace("_input", "_label")) or "").lower() in wanted:
            v = _read_int(tf)
            if v is not None and v > 0:
                return v / 1000.0
    return None


def read_amd_sysfs(busy=None):
    """Per-GPU dicts for AMD cards via sysfs. [] if there are none.

    Deliberately no rocm-smi/amd-smi: sysfs is present on every kernel with the amdgpu
    driver, needs no ROCm install, and covers integrated APUs that rocm-smi often
    misreports. Every field degrades to None on its own, so a card exposing only some
    sensors still shows what it has.

    `busy` is an optional {bus: _FdinfoBusy} cache so the fdinfo counters -- the only
    utilisation source on kernels without gpu_busy_percent -- are differenced over time
    rather than reported raw."""
    busy = busy if busy is not None else {}
    gpus = []
    cards = []          # (devpath, bus, drm card) for cards lacking gpu_busy_percent
    for devpath, bus, vendor, device, subv, subd, driver in _pci_display_devices():
        if vendor != VENDOR_AMD or driver not in ("amdgpu", "radeon"):
            continue
        card = _drm_for(devpath)
        if card is not None and _read_int(
                os.path.join(card, "device", "gpu_busy_percent")) is None:
            cards.append((devpath, bus, card))
    # One /proc walk for every card that needs it, not one walk per card.
    fdinfo = _fdinfo_engine_ns([c for _, _, c in cards]) if cards else {}
    fallback = {bus: fdinfo.get(_canon_bus(bus)) for _, bus, _ in cards}

    for devpath, bus, vendor, device, subv, subd, driver in _pci_display_devices():
        if vendor != VENDOR_AMD or driver not in ("amdgpu", "radeon"):
            continue
        hw = _hwmon_for(devpath)
        name = _amd_name(devpath, vendor, device, subv, subd)
        g = {
            "index": len(gpus), "vendor": "amd", "name": name, "bus": bus,
            "util": None, "mem_used": None, "mem_total": None,
            # The empty alternative picks up the older radeon driver's unlabelled
            # temp1_input, which would otherwise leave the card entirely blank.
            "temp": _hwmon_temp(hw, ("edge", "")) if hw else None,
            "mem_temp": _hwmon_temp(hw, "mem") if hw else None,
            "hotspot": _hwmon_temp(hw, "junction") if hw else None,
            "power": None, "power_max": None, "fan": None, "clock": None,
            "fan_unit": "rpm",
        }
        if hw:
            # power1_average where the instantaneous counter is absent -- some SMU
            # firmware exposes only the averaged one, which is what rocm-smi reports.
            pw = _read_int(os.path.join(hw, "power1_input"))
            if pw is None:
                pw = _read_int(os.path.join(hw, "power1_average"))
            if pw is not None and pw >= 0:
                g["power"] = _power_watts(pw)
            cap = _read_int(os.path.join(hw, "power1_cap"))
            if cap and cap > 0:
                g["power_max"] = _power_watts(cap)
            g["fan"] = _read_int(os.path.join(hw, "fan1_input"))
            sclk = _read_int(os.path.join(hw, "freq1_input"))
            if sclk:
                g["clock"] = sclk / 1e6
        card = _drm_for(devpath)
        if card:
            busy_pct = _read_int(os.path.join(card, "device", "gpu_busy_percent"))
            if busy_pct is None:
                # Absent on some kernels; difference the fdinfo counters instead.
                busy_pct = busy.setdefault(bus, _FdinfoBusy()).update(fallback.get(bus))
            g["util"] = busy_pct
            used = _read_int(os.path.join(card, "device", "mem_info_vram_used"))
            tot = _read_int(os.path.join(card, "device", "mem_info_vram_total"))
            if used is not None and tot:
                g["mem_used"], g["mem_total"] = used / 1048576.0, tot / 1048576.0
            if g["clock"] is None:
                m = re.search(r"^\s*\d+:\s*(\d+)\s*Mhz\s*\*", _read_text(
                    os.path.join(card, "device", "pp_dpm_sclk")) or "", re.M)
                if m:
                    g["clock"] = float(m.group(1))
        gpus.append(g)
    return gpus


# ---- GPU (nvidia-smi) -----------------------------------------------------
# Full field set, then a minimal one: older drivers reject unknown query fields
# with a non-zero exit (losing everything), so we retry with just the essentials.
GPU_FIELDS = ["index", "name", "pci.bus_id", "utilization.gpu", "memory.used", "memory.total",
              "temperature.gpu", "temperature.memory", "power.draw", "power.limit",
              "fan.speed", "clocks.sm"]
GPU_FIELDS_MIN = ["index", "name", "pci.bus_id", "utilization.gpu", "memory.used",
                  "memory.total", "temperature.gpu", "power.draw", "power.limit"]


def read_gpu_info():
    """Return list of per-GPU dicts via nvidia-smi. [] if no GPUs / nvidia-smi absent.
    Missing/unsupported fields degrade to None rather than dropping the GPU."""
    def num(x):
        try: return float(x)
        except (ValueError, TypeError): return None  # "N/A", "[Not Supported]", missing

    for fields in (GPU_FIELDS, GPU_FIELDS_MIN):
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=" + ",".join(fields),
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, check=True).stdout
        except (OSError, subprocess.CalledProcessError):
            continue  # binary missing, or a field this driver rejects -> try minimal
        gpus = []
        for line in out.strip().splitlines():
            vals = [p.strip() for p in line.split(",")]
            if len(vals) != len(fields):
                continue
            d = dict(zip(fields, vals))
            idx = d.get("index", "")
            gpus.append({
                "index": int(idx) if idx.isdigit() else len(gpus),
                "vendor": "nvidia",
                "name": d.get("name") or "GPU",
                "bus": d.get("pci.bus_id") or "",
                "util": num(d.get("utilization.gpu")),
                "mem_used": num(d.get("memory.used")), "mem_total": num(d.get("memory.total")),
                "temp": num(d.get("temperature.gpu")), "mem_temp": num(d.get("temperature.memory")),
                "power": num(d.get("power.draw")), "power_max": num(d.get("power.limit")),
                "fan": num(d.get("fan.speed")), "clock": num(d.get("clocks.sm")),
                "fan_unit": "%",
            })
        if gpus:
            return gpus
    return []


def read_nvidia_sysfs():
    """Per-GPU dicts for NVIDIA cards from sysfs alone, [] if there are none.

    A fallback for when nvidia-smi cannot talk to the driver -- version skew between
    the userspace tools and the loaded module, a container without the device nodes, or
    the driver wedged -- which is otherwise indistinguishable from "no GPU here". The
    kernel still reports name, temperature and power in that state, so a card stays on
    screen instead of vanishing behind a "no GPUs" line.

    What sysfs cannot give is everything nvidia-smi obtains over libnvidia-ml ioctls:
    VRAM, SM utilization, clock and fan duty. NVIDIA's DRM node carries no
    mem_info_vram_* attributes the way amdgpu's does, so those stay n/a here. When
    nvidia-smi works it is preferred, since it has all of them."""
    gpus = []
    for devpath, bus, vendor, device, subv, subd, driver in _pci_display_devices():
        # nouveau as well as nvidia: an open-source-driver host has no nvidia-smi at all,
        # so this fallback is its only source, and nouveau's hwmon node (an unlabelled
        # temp1_input) is handled by the label dispatch below. Anything else holding the
        # card -- vfio-pci for passthrough, or no driver bound -- is left out.
        if vendor != VENDOR_NVIDIA or driver not in ("nvidia", "nouveau"):
            continue
        hw = _hwmon_for(devpath)
        g = {
            "index": len(gpus), "vendor": "nvidia",
            "name": _pci_name(vendor, device, subv, subd) or "NVIDIA GPU", "bus": bus,
            "util": None, "mem_used": None, "mem_total": None,
            "temp": None, "mem_temp": None, "hotspot": None,
            "power": None, "power_max": None, "fan": None, "clock": None,
            "fan_unit": "%",
        }
        if hw:
            # Read every channel by its label, the way the AMD reader does. Taking
            # temp1_input as the core temperature unconditionally is wrong when temp1
            # *is* the junction channel, which would report one sensor as two.
            for tf in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
                label = (_read_text(tf.replace("_input", "_label")) or "").lower()
                v = _read_int(tf)
                if not v:
                    continue
                if label in ("junction", "hotspot"):
                    g["hotspot"] = v / 1000.0
                elif label in ("edge", "gpu", "core") or (label == "" and g["temp"] is None):
                    g["temp"] = v / 1000.0
            v = _read_int(os.path.join(hw, "power1_input"))
            if v:
                g["power"] = v / 1e6
        # /proc/driver/nvidia survives a wedged or version-skewed nvidia-smi and carries
        # the card's real name; prefer it over the generic pci.ids chip name.
        for line in (_read_text("/proc/driver/nvidia/gpus/%s/information" % bus) or "").splitlines():
            if line.lower().startswith("model:"):
                g["name"] = line.split(":", 1)[1].strip() or g["name"]
                break
        gpus.append(g)
    return gpus


def read_gpus(prefer_smi=True, vendor="auto", busy=None):
    """All GPUs on the machine, NVIDIA and AMD, in one list with unique indices.

    Autodetection is by enumeration, not by configuration: whichever vendors have
    display-class PCI devices are read, so an NVIDIA-only, AMD-only or mixed host all
    work, and a mixed host shows both side by side. NVIDIA keeps its nvidia-smi indices
    so an existing learned rowmap stays valid; AMD is numbered after it.

    Pass the same `busy` dict on every call so AMD fdinfo utilisation is differenced
    across frames rather than recomputed from scratch."""
    gpus = []
    if prefer_smi and vendor in ("auto", "nvidia"):
        gpus = read_gpu_info()                        # nvidia-smi, with its own indices
        if gpus:
            for g in gpus:
                g.setdefault("vendor", "nvidia")
                g.setdefault("fan_unit", "%")
    if not gpus and vendor in ("auto", "nvidia"):
        gpus = read_nvidia_sysfs()                    # smi absent or unable to reach the driver
    # AMD is numbered after whatever NVIDIA contributed, and every index is reassigned
    # from the final order so the two readers cannot both claim 0 on a mixed host.
    for i, g in enumerate(gpus):
        g["index"] = i
    if vendor in ("auto", "amd"):
        gpus += read_amd_sysfs(busy)
    for i, g in enumerate(gpus):                      # read_amd_sysfs numbered from 0
        g["index"] = i
    return gpus


# ---- GPU memory / hot-spot temps (nvidia-gpu-sensors, needs root) --------
# nvidia-smi reports temperature.memory as N/A on many cards (e.g. Blackwell
# RTX PRO 6000); philipl/nvidia-gpu-sensors reads it straight off the die.
def find_gpu_sensors(explicit=None):
    """Locate the nvidia-gpu-sensors binary; None if not found."""
    cands = [explicit, os.environ.get("SUPERSENSOR_GPU_SENSORS"),
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "nvidia-gpu-sensors"),
             shutil.which("nvidia-gpu-sensors")]
    homes = []
    if os.environ.get("SUDO_USER"):
        homes.append("/home/" + os.environ["SUDO_USER"])   # invoking user under sudo
    homes.append(os.path.expanduser("~"))
    for h in homes:
        cands.append(os.path.join(h, "nvidia-gpu-sensors", "build", "nvidia-gpu-sensors"))
    cands += ["/usr/local/bin/nvidia-gpu-sensors", "/usr/bin/nvidia-gpu-sensors",
              os.path.join(os.getcwd(), "nvidia-gpu-sensors", "build", "nvidia-gpu-sensors")]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def _parse_gpu_sensors(text):
    """Parse the nvidia-gpu-sensors table -> {gpu_index: {core, mem, hotspot}} in C."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    header = next((ln for ln in lines if "GPU" in ln and "Temp" in ln), None)
    if header is None:
        return {}
    cols = sorted((header.find(n), n) for n in
                  ("Core Temp", "Mem Temp", "Hot Spot", "NVVDD", "MSVDD") if n in header)
    names = [n for _, n in cols]
    res = {}
    for ln in lines[lines.index(header) + 1:]:
        toks = ln.split()
        if not toks or not toks[0].isdigit():
            continue
        vals, i = [], 1
        while i < len(toks) and len(vals) < len(names):   # values are "n/a" or "<num> <unit>"
            t = toks[i]
            if t == "n/a":
                vals.append(None); i += 1
            else:
                try: v = float(t)
                except ValueError: i += 1; continue
                i += 2 if (i + 1 < len(toks) and toks[i + 1] in ("C", "V", "W", "°C")) else 1
                vals.append(v)
        row = dict(zip(names, vals))
        res[int(toks[0])] = {"core": row.get("Core Temp"), "mem": row.get("Mem Temp"),
                             "hotspot": row.get("Hot Spot")}
    return _untranspose(res)


def _untranspose(rows):
    """Undo the Mem/Hot Spot column swap of older nvidia-gpu-sensors builds.

    Those print the header as Core|Mem|Hot Spot while emitting Core|Hot Spot|Mem, so
    parsing by header position lands each value in the other's column. Hot spot is the
    max over the on-die sensor array and so can never read below core temp; one row
    breaking that proves the build swaps them, and the fix applies to the whole table.
    Only swap when doing so makes every row consistent, so one odd reading cannot flip
    a correct table."""
    vals = [r for r in rows.values() if None not in (r["core"], r["mem"], r["hotspot"])]
    if not vals or not any(r["hotspot"] < r["core"] for r in vals):
        return rows
    if not all(r["mem"] >= r["core"] for r in vals):
        return rows                      # swapping would not fix it, so leave it alone
    for r in rows.values():
        r["mem"], r["hotspot"] = r["hotspot"], r["mem"]
    return rows


MAP_FILE = "rowmap.json"


def _state_dir():
    """Where the learned row map lives. Under sudo, prefer the invoking user's cache
    so the map survives and stays readable outside the root session."""
    env = os.environ.get("SUPERSENSOR_STATE")
    if env:
        return env
    home = ("/home/" + os.environ["SUDO_USER"]) if os.environ.get("SUDO_USER") \
        else os.path.expanduser("~")
    return os.path.join(home, ".cache", "supersensor")


def _map_key(gpus):
    """Identify this exact set of cards, so a map is not reused across a reshuffle."""
    return "|".join(sorted(g.get("bus") or str(g["index"]) for g in gpus))


def _load_map(gpus):
    try:
        with open(os.path.join(_state_dir(), MAP_FILE)) as fh:
            saved = json.load(fh).get(_map_key(gpus))
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(saved, dict):
        return None
    try:
        return {int(row): int(idx) for row, idx in saved.items()}
    except (TypeError, ValueError):
        return None


def _save_map(gpus, mapping):
    d = _state_dir()
    try:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, MAP_FILE)
        try:
            with open(path) as fh:
                all_maps = json.load(fh)
            if not isinstance(all_maps, dict):
                all_maps = {}
        except (OSError, ValueError):
            all_maps = {}
        all_maps[_map_key(gpus)] = {str(r): i for r, i in mapping.items()}
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(all_maps, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)
        if os.environ.get("SUDO_UID"):
            # Hand the directory as well as the file back to the invoking user: created
            # root-owned by a sudo run, it would otherwise be unwritable ever after.
            uid = int(os.environ["SUDO_UID"])
            gid = int(os.environ.get("SUDO_GID", -1))
            for target in (d, path):
                try:
                    os.chown(target, uid, gid)
                except OSError:
                    pass
    except OSError:
        pass                                  # read-only fs: fall back to re-deriving


_PCI_BUS = re.compile(r"[0-9a-f]{4,8}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")


def _canon_bus(bus):
    """Normalize domain padding without merging devices in different PCI domains."""
    bus = bus.strip().lower()
    if _PCI_BUS.fullmatch(bus):
        domain, rest = bus.split(":", 1)
        return "%04x:%s" % (int(domain, 16), rest)
    return bus


def _nvidia_slots(gpus):
    """Use the optional gpu-watch inventory only while PCI address and UUID agree."""
    try:
        cards = json.loads(_read_text("/etc/gpu-watch/cards.json") or "{}")
    except ValueError:
        return {}
    if not isinstance(cards, dict) or not cards:
        return {}
    matches = {}
    for g in _nvidia_only(gpus):
        bus = _canon_bus(g.get("bus") or "")
        if not _PCI_BUS.fullmatch(bus):
            continue
        info = _read_text("/proc/driver/nvidia/gpus/%s/information" % bus) or ""
        uuid = re.search(r"^GPU UUID:\s*(GPU-[\da-fA-F-]+)\s*$", info, re.M)
        card = cards.get(uuid[1]) if uuid else None
        if not isinstance(card, dict) or not isinstance(card.get("pci"), str):
            continue
        slot = card.get("slot")
        if type(slot) is int and slot > 0 and _canon_bus(card["pci"]) == bus:
            matches[g["index"]] = slot
    return matches


def _pcie_slots(report):
    """Index unambiguous, occupied SMBIOS slots by PCI domain, bus and device."""
    entries = []
    for block in report.split("\n\n"):
        fields = dict(re.findall(r"^[ \t]*([^:\n]+): (.*)$", block, re.M))
        if fields.get("Current Usage") != "In Use":
            continue
        label = re.fullmatch(r"PCI[- ]?E(?:XPRESS)?[ _-]*(?:SLOT[ _-]*)?([1-9]\d*)",
                             fields.get("Designation", ""), re.I)
        bus = _canon_bus(fields.get("Bus Address", ""))
        if label and _PCI_BUS.fullmatch(bus) and not bus.endswith(":ff:1f.7"):
            # Firmware may identify a card by its HDMI audio function (.1).
            entries.append((bus.split(".")[0], int(label[1])))
    devices = Counter(d for d, _ in entries)
    slots = Counter(s for _, s in entries)
    return {d: s for d, s in entries if devices[d] == slots[s] == 1}


_PCIE_MAP = Path("/run/supersensor-pcie-slots.json")


@lru_cache(maxsize=1)
def _firmware_slots():
    """Read type 9 once. Share only slot numbers and addresses for this boot."""
    boot = _read_text(_BOOT_ID)
    if os.geteuid() != 0:
        try:
            saved = json.loads(_read_text(_PCIE_MAP) or "{}")
        except ValueError:
            return {}
        if boot and isinstance(saved, dict) and saved.get("boot") == boot:
            slots = saved.get("slots")
            if isinstance(slots, dict) and all(type(s) is int and s > 0 for s in slots.values()):
                return slots
        return {}
    try:
        report = subprocess.check_output(
            ["/usr/sbin/dmidecode", "-t", "9"], text=True, errors="replace", timeout=2,
            stderr=subprocess.DEVNULL, env={"PATH": "/usr/sbin:/usr/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return {}
    slots = _pcie_slots(report)
    if boot and slots:
        import tempfile
        try:
            with tempfile.TemporaryDirectory(dir=_PCIE_MAP.parent) as tmp:
                path = Path(tmp) / _PCIE_MAP.name
                path.write_text(json.dumps({"boot": boot, "slots": slots}))
                path.chmod(0o644)
                path.replace(_PCIE_MAP)
        except OSError:
            pass  # A read-only /run still permits a live lookup.
    return slots


def confirmed_slots(gpus):
    """Keep the NVIDIA UUID check separate from AMD firmware discovery."""
    matches = _nvidia_slots(gpus)
    for g in gpus:
        if g.get("vendor") != "amd":
            continue
        bus = _canon_bus(g.get("bus") or "")
        if _PCI_BUS.fullmatch(bus):
            slot = _firmware_slots().get(bus.split(".")[0])
            if slot is not None:
                matches[g["index"]] = slot
    counts = Counter(matches.values())
    return {i: s for i, s in matches.items() if counts[s] == 1}


def _driver_map(gpus):
    """Exact row -> nvidia-smi index map from the driver, or None.

    For a minor-labelled table, /proc/driver/nvidia/gpus/<bus>/information gives
    bus -> minor and nvidia-smi gives index -> bus. RM deviceInstance is independent.

    Returns None if /proc is not mounted (a container without it) or any GPU is
    missing, leaving the temperature-matching path to cope."""
    minors = {}
    for info in glob.glob("/proc/driver/nvidia/gpus/*/information"):
        bus = _canon_bus(os.path.basename(os.path.dirname(info)))
        try:
            with open(info) as fh:
                for line in fh:
                    if line.lower().startswith("device minor"):
                        minors[bus] = int(line.split(":", 1)[1])
                        break
        except (OSError, ValueError):
            continue
    if not minors:
        return None
    out = {}
    for g in gpus:
        minor = minors.get(_canon_bus(g.get("bus") or ""))
        if minor is None or minor in out:
            return None
        out[minor] = g["index"]
    return out if len(out) == len(gpus) else None


def _pins(rows, gpus, tol):
    """Rows that can be tied to a GPU from this sample alone.

    A row pins a GPU when each is within tol of the other's core temperature and of
    nothing else -- in practice, a card at a distinct temperature, which usually means
    one under load. Cards sitting together at idle pin nothing, which is correct: they
    are genuinely indistinguishable by temperature."""
    pins = {}
    for row, vals in rows.items():
        core = vals["core"]
        if core is None:
            continue
        near_gpu = [g for g in gpus
                    if g.get("temp") is not None and abs(g["temp"] - core) <= tol]
        if len(near_gpu) != 1:
            continue
        g = near_gpu[0]
        near_row = [r for r, v in rows.items()
                    if v["core"] is not None and abs(v["core"] - g["temp"]) <= tol]
        if len(near_row) == 1:
            pins[row] = g["index"]
    return pins


def _nvidia_only(gpus):
    """The NVIDIA subset of `gpus`.

    nvidia-gpu-sensors enumerates NVIDIA cards only, so on a mixed host the AMD cards
    must be filtered out before comparing row counts: otherwise two AMD GPUs alongside
    two NVIDIA ones look like a four-row table and every row is misaligned. Entries
    without a vendor predate the distinction and are treated as NVIDIA."""
    return [g for g in gpus if g.get("vendor", "nvidia") == "nvidia"]


def _align(rows, gpus, tol=3.0):
    """Map nvidia-gpu-sensors rows onto nvidia-smi GPUs, learning the map over time.

    The two tools enumerate independently -- nvidia-gpu-sensors walks RM's
    GPU_GET_PROBED_IDS and prints no PCI bus id -- so equal indices need not be the
    same card, and a straight index join can show one GPU's memory against another.

    Core temperature is the only quantity both report, and it identifies a card only
    while that card sits at a distinct temperature, so a single sample rarely resolves
    every row. Instead each sample pins whichever cards it can, the result accumulates
    in a small cache keyed by the set of PCI bus ids, and the last row falls out by
    elimination. Normal use -- one GPU busy at a time -- fills the map in; it is then
    reused while the machine is idle and everything looks alike. A pin that disagrees
    with the cache means the cards moved, so the map is relearned from scratch."""
    gpus = _nvidia_only(gpus)
    if not rows or not gpus or len(rows) != len(gpus) or len(gpus) > 8:
        return {}

    exact = _driver_map(gpus)
    if exact and sorted(exact) == sorted(rows):
        # The driver states the order outright; only distrust it if a core temperature
        # actively disagrees, which would mean the minor/probe-order assumption broke.
        order = [exact[r] for r in sorted(rows)]
        bad = any(rows[r]["core"] is not None and g_t is not None
                  and abs(rows[r]["core"] - g_t) > tol
                  for r, g_t in zip(sorted(rows),
                                    [dict((g["index"], g.get("temp")) for g in gpus)[i]
                                     for i in order]))
        if not bad:
            return {idx: rows[row] for row, idx in exact.items()}

    known = _load_map(gpus) or {}
    pins = _pins(rows, gpus, tol)
    if any(known.get(row, idx) != idx for row, idx in pins.items()):
        known = {}                                   # cards moved -- start over
    learned = dict(known)
    learned.update(pins)

    rows_left = [r for r in rows if r not in learned]
    idx_left = [g["index"] for g in gpus if g["index"] not in learned.values()]
    if len(rows_left) == 1 and len(idx_left) == 1:    # only one way left to assign it
        learned[rows_left[0]] = idx_left[0]

    if len(set(learned.values())) != len(learned):     # two rows on one GPU: unusable
        learned = pins if len(set(pins.values())) == len(pins) else {}
    if learned != known:
        _save_map(gpus, learned)
    # Report whatever is known rather than nothing: each pin was established on its
    # own, so a half-learned map is half useful, and readings appear card by card as
    # the rest is worked out.
    return {idx: rows[row] for row, idx in learned.items() if row in rows}


def _unknown(gpus):
    """NVIDIA GPU indices whose nvidia-gpu-sensors row is not yet identified.

    AMD cards read their memory and junction temperatures straight from hwmon, with no
    row to line up, so they are never "unknown" and are filtered out here -- otherwise
    autolearn would try to load them with CUDA torch and wait out a budget for a map
    that is already complete.

    The driver states the order outright where /proc is available, in which case
    nothing is ever unknown and no learning happens at all."""
    gpus = _nvidia_only(gpus)
    known = set((_driver_map(gpus) or {}).values())
    known |= set((_load_map(gpus) or {}).values())
    return [g["index"] for g in gpus if g["index"] not in known]


def _load_gen():
    """(interpreter, stress.py) able to load a single GPU, or None.

    stress.py needs a CUDA-capable torch, which a monitoring host often does not have
    even when it runs GPUs -- a CPU-only torch, or none outside a container. Check
    before spawning, so a machine without one is told plainly instead of waiting out a
    load that never happens."""
    stress = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stress.py")
    if not os.path.isfile(stress):
        return None
    probe = "import torch, sys; sys.exit(0 if torch.cuda.device_count() else 1)"
    for py in (sys.executable, shutil.which("python3")):
        if not py:
            continue
        try:
            if subprocess.run([py, "-c", probe], timeout=60,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                return py, stress
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def autolearn(binary, budget=75.0, size=16384, quiet=False, vendor="auto"):
    """Identify each GPU's sensor row, and remember it.

    Rows are matched to GPUs by core temperature, which distinguishes a card only while
    it sits at a temperature no other card shares. Every sample pins whatever it can
    and the result persists, so uneven load during ordinary use fills the map in by
    itself -- no load of our own required, and nothing is repeated once a card is
    known.

    When a CUDA-capable torch is available this also loads each still-unknown GPU
    briefly to force the issue, which turns "eventually" into "now". Without one, the
    passive route is all there is: the memory and hot-spot columns stay blank for the
    cards not yet recognised.

    `vendor` scopes the work to the cards the frame will actually show, so
    `--vendor amd` does not spawn CUDA loads for NVIDIA cards it has hidden."""
    if not binary:
        return
    gpus = read_gpus(vendor=vendor)
    if not gpus:
        return
    extra = read_gpu_extra(binary, gpus) or {}
    missing = [i for i in _unknown(read_gpus(vendor=vendor)) if i not in extra]
    if not missing:
        return
    say = (lambda m: None) if quiet else (lambda m: print(m, file=sys.stderr, flush=True))
    gen = _load_gen()
    if not gen:
        say(f"{PROG}: sensor row unknown for GPU(s) {', '.join(map(str, missing))}; "
            f"will be learned when they run at different temperatures "
            f"(no CUDA-capable torch here to force it)")
        return
    py, stress = gen
    say(f"{PROG}: identifying sensor rows for GPU(s) {', '.join(map(str, missing))} "
        f"\u2014 one-time, up to {budget:.0f}s each, stopping as soon as each is known")
    nv = _nvidia_only(gpus)
    for index in missing:
        # stress.py addresses cards by CUDA device, which counts NVIDIA cards only, while
        # `index` is our display index over both vendors. On a mixed host those differ, so
        # translate; on an NVIDIA-only host the mapping is the identity.
        cuda = [i for i, g in enumerate(nv) if g["index"] == index]
        cuda = cuda[0] if cuda else index
        env = dict(os.environ, CUDA_DEVICE_ORDER="PCI_BUS_ID")
        try:
            proc = subprocess.Popen(
                [py, stress, "--gpu", str(cuda), "--size", str(size),
                 "--timeout", str(int(budget) + 5), "--interval", "1e9"],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        except (OSError, subprocess.SubprocessError) as err:
            say(f"{PROG}: could not start stress.py ({err})")
            return
        try:
            deadline = time.monotonic() + budget
            while time.monotonic() < deadline:
                if proc.poll() is not None:      # died early: report why, do not wait
                    why = (proc.stderr.read() or "").strip().splitlines()
                    say(f"{PROG}: stress.py exited: {why[-1] if why else 'no output'}")
                    return
                time.sleep(2.0)
                live = read_gpus()
                read_gpu_extra(binary, live)     # pins and persists as a side effect
                if live and index not in _unknown(live):
                    say(f"{PROG}: GPU {index} identified")
                    break
            else:
                say(f"{PROG}: GPU {index} did not become distinguishable")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()


def read_gpu_extra(binary, gpus=()):
    """Run nvidia-gpu-sensors once and align its rows to `gpus` (from nvidia-smi).

    Returns None when the binary itself is unusable (missing / not root / no table),
    so the caller can stop respawning it, versus {} when it ran but its rows could not
    be attributed to a GPU with confidence."""
    if not binary:
        return None
    try:
        result = subprocess.run([binary, "--mapping"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    rows = _parse_gpu_sensors(result.stdout)
    if not rows:
        return None
    # A mapping comes from the same sample as the rows. Never let a cached
    # order or temperature comparison override it, even on a partial failure.
    lines = [line for line in result.stderr.splitlines() if line.startswith("mapping:")]
    if lines:
        by_bus = {}
        for line in lines:
            match = re.match(r"mapping: minor=(\d+) pci=(\S+) ", line)
            if not match:
                return {}
            minor, bus = int(match[1]), _canon_bus(match[2])
            if not _PCI_BUS.fullmatch(bus) or minor in by_bus.values() or bus in by_bus:
                return {}
            by_bus[bus] = minor
        nv = _nvidia_only(gpus)
        indices = {_canon_bus(g.get("bus") or ""): g["index"] for g in nv}
        if (len(nv) != len(indices) or len(nv) != len(set(indices.values())) or
                set(indices) != set(by_bus) or
                set(rows) != set(by_bus.values())):
            return {}
        return {indices[bus]: rows[minor] for bus, minor in by_bus.items()}
    return _align(rows, list(gpus))


# ---- CPU temperature (sysfs hwmon) ---------------------------------------
def read_cpu_temp():
    """Representative CPU package temp in C from sysfs (host-mounted /sys in Docker).

    CPU hwmon drivers are matched by name first. Failing that, sensor name is the only
    guide, and it is a weak one: on an APU the CPU and GPU share a die, so falling back
    to "any hwmon that is not a GPU" would pick up a disk, network card or the Asus EC
    and report it as the CPU temperature. Preference therefore runs CPU driver ->
    CPU-ish channel label -> any non-GPU, non-DIMM sensor."""
    preferred, fallback, any_valid = [], [], []
    for hw in glob.glob("/sys/class/hwmon/hwmon*"):
        name = _read_text(os.path.join(hw, "name"))
        if not name or name == "spd5118":
            continue
        is_cpu = name in ("k10temp", "coretemp", "zenpower", "cpu_thermal", "cpu-thermal")
        is_gpu = name in ("amdgpu", "radeon", "nouveau", "nvidia")
        # A name that says what it is beats a guess from the label: "nvme" or
        # "mt7925_phy0" is never the CPU.
        looks_cpu = any(k in name for k in ("cpu", "core", "k10", "zen", "soc"))
        for tf in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
            try:
                val = int(open(tf).read().strip()) / 1000.0
            except (OSError, ValueError):
                continue
            if val <= 0:
                continue
            label = ""
            try: label = open(tf.replace("_input", "_label")).read().strip()
            except OSError: pass
            if is_cpu and (label in ("Tctl", "Tdie") or label.startswith("Package id")):
                preferred.append(val)
            elif is_cpu:
                fallback.append(val)
            elif is_gpu:
                continue                       # counted in the GPU section instead
            elif looks_cpu:
                fallback.append(val)
            else:
                any_valid.append(val)
    if preferred: return max(preferred)
    if fallback:  return max(fallback)
    if any_valid: return max(any_valid)
    return None


# ---- system memory (/proc/meminfo) ---------------------------------------
def read_meminfo():
    """System memory from /proc/meminfo as a dict of byte counts, {} if unavailable.

    "used" is total - available rather than total - free, so page cache counts as
    available instead of used: meminfo's MemFree excludes reclaimable cache, which on a
    busy host makes a healthy machine look full. MemAvailable is the kernel's own
    estimate of what a new workload could get without swapping, and is what free(1)
    reports in its "used" column."""
    vals = {}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    try:
                        vals[parts[0][:-1]] = float(parts[1]) * 1024.0   # kB -> bytes
                    except ValueError:
                        pass
    except OSError:
        return {}
    total = vals.get("MemTotal")
    avail = vals.get("MemAvailable")
    if avail is None:                       # pre-3.14 kernels have no MemAvailable
        avail = (vals.get("MemFree") or 0.0) + vals.get("Buffers", 0.0) + vals.get("Cached", 0.0)
    if not total:
        return {}
    mem = {"used": max(0.0, total - avail), "total": total, "available": max(0.0, avail)}
    if vals.get("SwapTotal"):
        mem["swap_total"] = vals["SwapTotal"]
        mem["swap_used"] = max(0.0, vals["SwapTotal"] - (vals.get("SwapFree") or 0.0))
    return mem


# ---- DDR5 DIMM temperatures (Linux SPD5118 hubs) -------------------------
_SYS = Path("/sys")
_DIMM_MAP = Path("/run/wrx90-dimms.json")
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def _wrx90_board():
    dmi = _SYS / "class/dmi/id"
    vendor = _read_text(dmi / "board_vendor") or ""
    model = _read_text(dmi / "board_name") or ""
    if (vendor.upper() in ("ASUSTEK COMPUTER INC.", "ASUS")
            and model.upper() == "PRO WS WRX90E-SAGE SE"):
        return "asus"
    if (vendor == "Gigabyte Technology Co., Ltd." and model == "WRX90 AI TOP"
            and _read_text(dmi / "bios_version") == "F4a"):
        return "gigabyte"
    return None


def _dimm_adapters():
    for port in (_SYS / "bus/platform/devices").glob("AMDI0010:*"):
        try:
            if (port / "driver").resolve(strict=True).name != "i2c_designware":
                continue
        except (OSError, RuntimeError):
            continue
        node = port / "firmware_node"
        uid = _read_text(node / "uid")
        if uid in ("1", "2"):
            for bus in port.glob("i2c-*"):
                if re.fullmatch(r"i2c-\d+", bus.name):
                    yield uid, _read_text(node / "path"), bus


def _gigabyte_slots():
    """Verified F4a routes. Linux bus numbers and hwmon indices can change at boot."""
    adapters = list(_dimm_adapters())
    slots = {}
    for path, uid, letters in ((r"\_SB_.I2CC", "2", "ABCD"), (r"\_SB_.I2CB", "1", "EFGH")):
        buses = [bus for u, p, bus in adapters if (u, p) == (uid, path)]
        if len(buses) != 1:
            return {}
        bus = buses[0]
        for address, letter in enumerate(letters, 0x50):
            slots[bus / f"{bus.name[4:]}-{address:04x}"] = letter + "1"
    return slots if len({dev.name for dev in slots}) == 8 else {}


def _asus_slots(clients):
    """Accept wrx90-dimms.py's serial-matched labels only for this boot and client set."""
    boot = _read_text(_BOOT_ID)
    try:
        key, labels, count = json.loads(_read_text(_DIMM_MAP) or "null")
    except (ValueError, TypeError, RecursionError):
        return {}, 0
    if (boot and key == [boot, sorted(clients)] and isinstance(labels, dict)
            and type(count) is int and len(labels) <= count <= 8
            and labels.keys() <= clients.keys()
            and all(isinstance(s, str) and re.fullmatch("[A-H]1", s) for s in labels.values())
            and len(set(labels.values())) == len(labels)):
        return labels, count
    return {}, 0


def _spd5118(dev):
    try:
        return (dev / "driver").resolve(strict=True).name == "spd5118"
    except (OSError, RuntimeError):
        return False


def _dimm_clients():
    """Only bound hubs with a temperature input, including temporarily disabled ones."""
    return {dev.name: dev for dev in (_SYS / "bus/i2c/devices").glob("*-005[0-7]")
            if re.fullmatch(r"\d+-005[0-7]", dev.name) and _spd5118(dev)
            and any(dev.glob("hwmon/hwmon*/temp1_input"))}


def _dimm_temp(dev):
    if dev is None:
        return None
    try:
        sensor, = dev.glob("hwmon/hwmon*/temp1_input")
        enabled = sensor.parent / "temp1_enable"
        if enabled.exists() and _read_text(enabled) != "1":
            return None
    except (OSError, ValueError):  # missing or ambiguous input
        return None
    value = _read_int(sensor)
    # Quarter-degree steps. All-zero and all-one register pairs decode to 0 and -0.25 C.
    if value in (None, 0, -250) or not -40000 <= value <= 125000 or value % 250:
        return None
    return value / 1000.0


def read_dimm_temps():
    """Return ({slot or Linux client ID: degrees C or None}, expected count if known).

    Monitoring uses existing driver bindings only. Never infer slot order from bus order.
    """
    clients = _dimm_clients()
    if not clients:
        return {}, 0
    labels, expected = {}, 0
    board = _wrx90_board()
    if board == "asus":
        labels, expected = _asus_slots(clients)
    elif board == "gigabyte":
        labels = {dev.name: slot for dev, slot in _gigabyte_slots().items()}
        expected = len(labels)
    temps = {}
    for name in sorted(labels, key=labels.get):
        temps[labels[name]] = _dimm_temp(clients.get(name))
    for name in sorted(clients.keys() - labels.keys()):
        temps[name] = _dimm_temp(clients[name])
    return temps, expected


# ---- Explicit WRX90 setup only (never called by the monitoring loop) ------
def _memory_slots(report):
    """Return populated ASUS channels and their serials, including missing IDs."""
    result = {}
    for block in report.split("\n\n"):
        if "Memory Device" not in block.splitlines():
            continue
        fields = dict(re.findall(r"^[ \t]*([^:\n]+): (.*)$", block, re.M))
        if not re.fullmatch(r"[1-9]\d* [KMGT]B", fields.get("Size", "")):
            continue
        bank = fields.get("Bank Locator", "").upper()
        loc = fields.get("Locator", "").upper()
        match = (re.fullmatch(r"(?:P0 )?CHANNEL ([A-H])", bank)
                 or re.fullmatch(r"(?:DIMM[ _-]*)?([A-H])1", loc))
        if not match or match[1] + "1" in result:
            return {}
        sn = re.sub("^0X", "", fields.get("Serial Number", "").upper())
        result[match[1] + "1"] = (sn if re.fullmatch("[0-9A-F]{8}", sn)
                                  and sn not in ("00000000", "FFFFFFFF") else None)
    return result


def _installed_dimms():
    try:
        report = subprocess.check_output(
            ["/usr/sbin/dmidecode", "-t", "17"], text=True, errors="replace",
            env={"PATH": "/usr/sbin:/usr/bin", "LC_ALL": "C"}, timeout=10)
        return _memory_slots(report)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"SMBIOS inventory unavailable ({error})", file=sys.stderr)
        return {}


def _match_dimm_slots(devices, modules):
    # A serial must be unique on both sides. Never infer a slot from bus order.
    counts = Counter(modules.values())
    lookup = {sn: label for label, sn in modules.items() if sn and counts[sn] == 1}
    found = {}
    if not lookup:
        return found
    for dev in devices:
        try:
            # DDR5 SPD bytes 517..520 only. The hwmon read returns to page 0.
            with (dev / "eeprom").open("rb", buffering=0) as f:
                try:
                    serial = os.pread(f.fileno(), 4, 517).hex().upper()
                finally:
                    if _dimm_temp(dev) is None:
                        raise ValueError("invalid temperature")
            if serial in lookup:
                found[dev.name] = lookup[serial]
        except (OSError, ValueError, RuntimeError) as error:
            print(f"Cannot label {dev.name} ({error})", file=sys.stderr)
    counts = Counter(found.values())
    return {name: label for name, label in found.items() if counts[label] == 1}


def _save_dimm_map(clients, modules):
    """Write wrx90-dimms.py's boot-local format, without any module serials."""
    import tempfile

    boot = _read_text(_BOOT_ID)
    if not boot or not modules:
        print("No boot ID or SMBIOS inventory. Skipping slot mapping.", file=sys.stderr)
        return
    labels = _match_dimm_slots(clients.values(), modules)
    with tempfile.TemporaryDirectory(dir=_DIMM_MAP.parent) as tmp:
        path = Path(tmp) / _DIMM_MAP.name
        path.write_text(json.dumps([[boot, sorted(clients)], labels, len(modules)]))
        path.chmod(0o644)
        path.replace(_DIMM_MAP)
    print(f"Matched {len(labels)} of {len(clients)} sensors to ASUS slots.")


def _register_dimm(dev):
    """Leave existing clients alone. Undo our own registration on failed validation."""
    if dev.exists():
        return
    bus = dev.parent
    address = int(dev.name.split("-")[1], 16)
    (bus / "new_device").write_text(f"spd5118 {address:#04x}\n")
    try:
        if not _spd5118(dev):
            raise RuntimeError(f"No SPD5118 driver bound to {dev.name}.")
        first = _dimm_temp(dev)
        time.sleep(0.5)
        second = _dimm_temp(dev)
        if first is None or second is None or abs(first - second) > 3:
            raise RuntimeError(f"Invalid or inconsistent readings from {dev.name}.")
    except (OSError, RuntimeError, ValueError, KeyboardInterrupt):
        if _read_text(dev / "name") == "spd5118":
            (bus / "delete_device").write_text(f"{address:#04x}\n")
        raise
    print(f"Enabled DIMM sensor {dev.name}", flush=True)


def _hub_identity(fd, address):
    """Linux i2c-dev SMBus reads only. Never force a busy address or set a page."""
    import ctypes as c
    import errno
    import fcntl

    class SMBus(c.Structure):
        _fields_ = [("direction", c.c_uint8), ("command", c.c_uint8),
                    ("size", c.c_uint32), ("data", c.c_void_p)]

    def read(reg, width):
        data = c.create_string_buffer(34)  # union i2c_smbus_data
        op = SMBus(1, reg, 3 if width == 2 else 2, c.addressof(data))
        fcntl.ioctl(fd, 0x0720, op)  # I2C_SMBUS, READ, word or byte data
        return data.raw[:width]

    try:
        fcntl.ioctl(fd, 0x0703, address)  # I2C_SLAVE, never I2C_SLAVE_FORCE
        identity = read(0, 2)
    except OSError as error:
        if error.errno in (errno.ENXIO, errno.EREMOTEIO, errno.EBUSY):
            return False
        raise
    if identity == b"\0\0":
        print(f"{address:#04x} returned a zero ID. Leaving the page selector alone.", file=sys.stderr)
    return identity == b"\x51\x18" and bool(read(5, 1)[0] & 2) and read(0, 2) == identity


def _probe_asus(expected):
    """Only inspect unregistered addresses on the two candidate AMD controllers."""
    if expected and len(_dimm_clients()) >= expected:
        return
    buses = {}
    for uid, _, bus in _dimm_adapters():
        if uid in buses:
            raise RuntimeError(f"Ambiguous AMD controller UID {uid}.")
        buses[uid] = bus
    if not buses:
        raise RuntimeError("No candidate AMD DesignWare adapters.")
    temporary = not (_SYS / "module/i2c_dev").exists()
    if temporary:
        subprocess.run(["/usr/sbin/modprobe", "i2c-dev"], check=True)
    try:
        for bus in buses.values():
            number = int(bus.name[4:])
            with open("/dev/" + bus.name, "rb", buffering=0) as handle:
                fd = handle.fileno()
                if os.fstat(fd).st_rdev != os.makedev(89, number):
                    raise RuntimeError(f"Unexpected device for {bus.name}.")
                for address in range(0x50, 0x54):
                    dev = bus / f"{number}-{address:04x}"
                    if dev.exists():
                        continue
                    if _hub_identity(fd, address):
                        _register_dimm(dev)
                        if expected and len(_dimm_clients()) >= expected:
                            return
    finally:
        if temporary:
            subprocess.run(["/usr/sbin/modprobe", "-r", "i2c-dev"], check=False)


def setup_dimms(probe=False):
    board = _wrx90_board()
    if not board:
        raise RuntimeError("DIMM setup requires an ASUS Pro WS WRX90E-SAGE SE "
                           "or Gigabyte WRX90 AI TOP with BIOS F4a.")
    if probe and board != "asus":
        raise RuntimeError("--probe-dimms is only available on the ASUS board.")
    if os.geteuid() != 0:
        raise RuntimeError("--enable-dimms requires root.")
    if board == "gigabyte":
        slots = _gigabyte_slots()
        if not slots:
            raise RuntimeError("Cannot identify unique WRX90 AI TOP adapters.")
        for dev in slots:
            if dev.exists() and not _spd5118(dev):
                raise RuntimeError(f"{dev.name} already in use or unbound.")
    if not (_SYS / "bus/i2c/drivers/spd5118").is_dir():
        subprocess.run(["/usr/sbin/modprobe", "spd5118"], check=True)
    if board == "gigabyte":
        for dev in slots:
            _register_dimm(dev)
    else:
        modules = _installed_dimms()
        if probe:
            _probe_asus(len(modules))
        clients = _dimm_clients()
        if not clients:
            hint = "" if probe else " For optional discovery add --probe-dimms."
            raise RuntimeError("No bound SPD5118 sensors." + hint)
        _save_dimm_map(clients, modules)
        if not probe and len(clients) < len(modules):
            print("Some hubs are missing. For optional discovery add --probe-dimms.", file=sys.stderr)


# ---- Aquacomputer High Flow Next (sysfs hwmon) ---------------------------
def read_flow_sensor():
    """High Flow Next via the 'highflownext' hwmon driver: (water_temp_C, flow_L_per_h).
    Coolant temp is temp1_input (m°C); flow is a 'fan' channel reported in dL/h.
    Returns (None, None) if the sensor isn't present."""
    def label(input_path):
        try: return open(input_path.replace("_input", "_label")).read().strip()
        except OSError: return ""

    for hw in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(os.path.join(hw, "name")).read().strip() != "highflownext":
                continue
        except OSError:
            continue

        water = None
        for tf in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
            try: v = int(open(tf).read().strip()) / 1000.0
            except (OSError, ValueError): continue
            lab = label(tf).lower()
            if "coolant" in lab or "water" in lab:
                water = v; break
            if water is None:            # fall back to first temp (temp1 = coolant)
                water = v

        flow, first = None, None
        for ff in sorted(glob.glob(os.path.join(hw, "fan*_input"))):
            try: raw = int(open(ff).read().strip())
            except (OSError, ValueError): continue
            if first is None: first = raw / 10.0
            lab = label(ff).lower()
            if "flow" in lab:            # value is dL/h -> L/h
                flow = raw / 10.0 if "dl/h" in lab else float(raw)
                break
        if flow is None: flow = first
        return water, flow
    return None, None


# ---- CPU usage (/proc/stat deltas) ---------------------------------------
class CpuMeter:
    """Compute aggregate + per-core CPU busy% from successive /proc/stat reads."""
    def __init__(self):
        self.prev = self._read()

    @staticmethod
    def _read():
        times = {}
        try:
            with open("/proc/stat") as f:
                for line in f:
                    if not line.startswith("cpu"):
                        break
                    parts = line.split()
                    vals = [int(x) for x in parts[1:]]
                    total = sum(vals[:8])          # user..steal
                    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle+iowait
                    times[parts[0]] = (total, idle)
        except OSError:
            pass
        return times

    def update(self):
        cur = self._read()
        def pct(name):
            if name not in self.prev or name not in cur:
                return None
            dt = cur[name][0] - self.prev[name][0]
            di = cur[name][1] - self.prev[name][1]
            return max(0.0, min(100.0, 100.0 * (dt - di) / dt)) if dt > 0 else 0.0
        agg = pct("cpu")
        cores = [pct(k) for k in sorted((k for k in cur if k != "cpu"),
                                        key=lambda s: int(s[3:]))]
        self.prev = cur
        return agg, cores


# ---- CPU package power (RAPL energy counters) ----------------------------
class RaplMeter:
    """Watts for CPU package(s) from /sys/class/powercap RAPL energy deltas."""
    def __init__(self):
        self.domains = self._find()      # [(energy_uj_path, max_energy_range_uj)]
        self.prev = self._energy()       # ([uj_per_domain], monotonic_time)

    @staticmethod
    def _find():
        doms = []
        for d in sorted(glob.glob("/sys/class/powercap/intel-rapl:*")):
            if os.path.basename(d).count(":") != 1:   # skip subdomains intel-rapl:N:M
                continue
            try:
                name = open(os.path.join(d, "name")).read().strip()
            except OSError:
                continue
            if not name.startswith("package"):        # package = whole-socket power
                continue
            try:
                mx = int(open(os.path.join(d, "max_energy_range_uj")).read().strip())
            except (OSError, ValueError):
                mx = None
            doms.append((os.path.join(d, "energy_uj"), mx))
        return doms

    def _energy(self):
        vals = []
        for path, _ in self.domains:
            try:
                vals.append(int(open(path).read().strip()))
            except (OSError, ValueError):
                vals.append(None)
        return vals, time.monotonic()

    def watts(self):
        cur = self._energy()
        prev_vals, p_t = self.prev
        cur_vals, c_t = cur
        self.prev = cur
        dt = c_t - p_t
        if dt <= 0 or not self.domains:
            return None
        total, ok = 0.0, False
        for i, (_, mx) in enumerate(self.domains):
            pv, cv = prev_vals[i], cur_vals[i]
            if pv is None or cv is None:
                continue
            d = cv - pv
            if d < 0 and mx:      # 32/64-bit counter wrapped since last read
                d += mx
            if d < 0:
                continue
            total += d / 1e6 / dt
            ok = True
        return total if ok else None


# ---- CPU package power via turbostat (streamed in a daemon thread) -------
class TurbostatMeter:
    """Stream summary CPU power/freq from turbostat. Needs root + MSR access;
    stays silently inert (snapshot() -> None) if turbostat is missing or fails."""
    def __init__(self, interval):
        self.latest = None      # {"pkg","cor","busy","mhz"}
        self._proc = None
        binary = shutil.which("turbostat")
        for cand in ("/usr/sbin/turbostat", "/sbin/turbostat"):
            if binary is None and os.path.exists(cand):
                binary = cand
        if binary is None:
            return
        try:
            self._proc = subprocess.Popen(
                [binary, "--quiet", "--Summary", "--interval", "%g" % max(0.5, interval),
                 "--show", "Busy%,Bzy_MHz,CorWatt,PkgWatt"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        except OSError:
            self._proc = None
            return
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        header = None
        for line in self._proc.stdout:
            fields = line.split()
            if "PkgWatt" in fields:          # (re)appearing header row
                header = fields
                continue
            if not header or len(fields) != len(header):
                continue
            row = dict(zip(header, fields))
            def g(k):
                try: return float(row[k])
                except (KeyError, ValueError): return None
            snap = {"pkg": g("PkgWatt"), "cor": g("CorWatt"),
                    "busy": g("Busy%"), "mhz": g("Bzy_MHz")}
            if snap["pkg"] is not None:
                self.latest = snap

    def snapshot(self):
        return self.latest

    def stop(self):
        if self._proc:
            try: self._proc.terminate()
            except OSError: pass


# ---- formatting -----------------------------------------------------------
def fmt_temp(v):
    return "  n/a" if v is None else f"{v:>3.0f}C"


def temp_color(v):
    if v is None: return "grey"
    return "green" if v <= 60 else "yellow" if v < 80 else "red"


def frac_color(f):
    if f is None: return "grey"
    return "green" if f <= 0.5 else "yellow" if f <= 0.85 else "red"


def bar(pct, width, color):
    if pct is None:
        return c("░" * width, "grey")
    fill = max(0, min(width, int(round(pct / 100.0 * width))))
    return c("█" * fill, color) + c("░" * (width - fill), "grey")


def core_grid(cores, width):
    """Per-core usage as 'NN [bar] PPP%' cells, wrapped to the terminal width."""
    BAR_W = 5
    cells = []
    for i, p in enumerate(cores):
        col = frac_color(None if p is None else p / 100)
        pct = " n/a" if p is None else "%3.0f%%" % p
        cells.append("%2d %s %s" % (i, bar(p, BAR_W, col), c(pct, col)))
    cw = 2 + 1 + BAR_W + 1 + 4          # visible width of one cell (no ANSI)
    per_row = max(1, (width - 2) // (cw + 2))
    return ["    " + "  ".join(cells[i:i + per_row]) for i in range(0, len(cells), per_row)]


def dimm_lines(temps, expected, width):
    """Keep quarter degrees visible and wrap whole cells, independent of ANSI colors."""
    if not temps:
        return []
    valid = [v for v in temps.values() if v is not None]
    total = max(expected, len(temps))
    count = f"{len(valid)}/{total}"
    if not expected and len(valid) == total:
        count = "1 sensor" if total == 1 else f"{total} sensors"
    lines = [f"  {c(bold('DIMMs'), 'blue')}  {count}"]
    if valid:
        peak = max(valid)
        hottest = ", ".join(label for label, v in temps.items() if v == peak)
        value = f"{peak:.2f}°C"
        summary = "hottest " + c(value, temp_color(peak))
        used = len(f"  DIMMs  {count}   hottest {value}")
        if used > width:
            lines.append("    " + summary)
            used = len(f"    hottest {value}")
        else:
            lines[0] += "   " + summary
        if used + 2 + len(hottest) <= width:
            lines[-1] += "  " + hottest

    label_width = max(map(len, temps))
    values = {k: "n/a" if v is None else f"{v:.2f}°C" for k, v in temps.items()}
    size = max(7, max(map(len, values.values())))
    capacity = max(1, (width - 2) // (label_width + size + 3))
    rows = ceil(len(temps) / capacity)
    per_row = ceil(len(temps) / rows)
    cells = [f"{k:>{label_width}} " + c(values[k].rjust(size), temp_color(v)) for k, v in temps.items()]
    for i in range(0, len(cells), per_row):
        lines.append("    " + "  ".join(cells[i:i + per_row]))
    return lines


# ---- frame ----------------------------------------------------------------
def build_frame(gpus, cpu, cooling, mem, interval, width, dimms=None):
    L = []
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    ncpu = len(cpu["cores"])
    L.append(f"{c(bold(PROG), 'cyan')}  {c(ts, 'grey')}"
             f"    {c('refresh %gs' % interval, 'grey')}")
    L.append("")

    if not gpus:
        L.append(c("  no GPUs found (nvidia-smi / /sys/class/drm both empty — "
                   "driver loaded, /sys mounted?)", "red"))
    slots = confirmed_slots(gpus)
    for g in gpus:
        slot = slots.get(g["index"])
        prefix = "GPU %d" % g["index"]
        if slot is not None:
            prefix += "  PCIe slot %d" % slot
        vendor = " [%s]" % g["vendor"] if g.get("vendor") else ""
        avail = max(12, width - len(prefix) - len(vendor) - 5)
        name = g["name"]
        if len(name) > avail: name = name[:avail - 1] + "…"
        label = c(bold(prefix), "blue")
        vtag = c(vendor, "grey")
        L.append("  " + label + "  " + name + vtag)

        clk = ("%.0fMHz" % g["clock"]) if g["clock"] is not None else "n/a"
        util = g["util"]
        utilstr = ("%3.0f%%" % util) if util is not None else " n/a"
        L.append("    util " + bar(util, 22, "cyan") + " " + utilstr
                 + "   " + c(clk, "grey"))

        used, tot = g["mem_used"], g["mem_total"]
        f = (used / tot) if (used is not None and tot) else None
        memtxt = f"{used:.0f} / {tot:.0f} MiB" if f is not None else "n/a"
        pctstr = f"{f * 100:3.0f}%" if f is not None else " n/a"
        L.append(f"    vram {bar(None if f is None else f * 100, 22, frac_color(f))} "
                 f"{pctstr}   {c(memtxt, 'grey')}")

        pw = (f"{g['power']:.0f}/{g['power_max']:.0f}W"
              if g["power"] is not None and g["power_max"] is not None
              else (f"{g['power']:.0f}W" if g["power"] is not None else "n/a"))
        # AMD hwmon reports fan RPM where NVIDIA reports duty %, so the unit travels with
        # the value rather than being assumed.
        if g["fan"] is None:
            fan = "n/a"
        elif g.get("fan_unit") == "rpm":
            fan = "%.0frpm" % g["fan"]
        else:
            fan = "%.0f%%" % g["fan"]
        hs = g.get("hotspot")
        learning = g.get("sensor_learning")
        hs_cell = c(fmt_temp(hs), temp_color(hs)) if hs is not None \
            else (c("learning", "yellow") if learning else None)
        hs_part = ("   hotspot " + hs_cell) if hs_cell else ""
        mem_cell = c("learning", "yellow") if (g["mem_temp"] is None and learning) \
            else c(fmt_temp(g["mem_temp"]), temp_color(g["mem_temp"]))
        L.append(f"    temp {c(fmt_temp(g['temp']), temp_color(g['temp']))}"
                 f"   mem-temp {mem_cell}"
                 f"{hs_part}   fan {fan:>7}   power {pw}")
        L.append("")

    pending = [g["index"] for g in gpus if g.get("sensor_learning")]
    if pending:
        done = len(gpus) - len(pending)
        L.append(f"  {c(bold('Sensor map'), 'blue')}  "
                 f"{bar(100.0 * done / max(len(gpus), 1), 22, 'yellow')}  "
                 f"{done}/{len(gpus)} GPUs identified"
                 f"   {c('learning: ' + ', '.join('GPU %d' % i for i in pending), 'yellow')}")
        L.append(c("    nvidia-gpu-sensors numbers its rows differently to nvidia-smi; a GPU is "
                   "matched once it runs", "grey"))
        L.append(c("    warmer than the others. Memory and hot-spot temps appear for it then, "
                   "and are remembered.", "grey"))
        L.append("")

    # CPU section
    L.append(f"  {c(bold('CPU'), 'blue')}  {ncpu} cores")
    agg = cpu["usage"]
    cpu_power = cpu.get("power")
    aggstr = f"{agg:3.0f}%" if agg is not None else " n/a"
    extras = []
    if cpu.get("mhz") is not None:
        extras.append(c("%.0fMHz" % cpu["mhz"], "grey"))
    extras.append("temp " + c(fmt_temp(cpu["temp"]), temp_color(cpu["temp"])))
    if cpu_power is not None:
        pwtxt = "%.0fW" % cpu_power
        if cpu.get("cores_power") is not None:
            pwtxt += " (cores %.0fW)" % cpu["cores_power"]
        extras.append("power " + c(pwtxt, "cyan"))
    else:
        extras.append("power " + c("n/a", "grey"))
    L.append(f"    usage {bar(agg, 22, frac_color(None if agg is None else agg / 100))} "
             f"{aggstr}   " + "   ".join(extras))
    if cpu["cores"]:
        L.extend(core_grid(cpu["cores"], width))

    # Coolant loop (Aquacomputer High Flow Next)
    w, fl = cooling.get("water"), cooling.get("flow")
    if w is not None or fl is not None:
        L.append("")
        wtxt = c("%.1fC" % w, temp_color(w)) if w is not None else c("n/a", "grey")
        fltxt = c("%.1f L/h" % fl, "cyan") if fl is not None else c("n/a", "grey")
        L.append(f"  {c(bold('Coolant'), 'blue')}  water {wtxt}   flow {fltxt}")

    # System memory (/proc/meminfo)
    mused, mtot, swused, swtot = (mem.get("used"), mem.get("total"),
                                  mem.get("swap_used"), mem.get("swap_total"))
    if mtot:
        f = mused / mtot if mtot else None
        L.append("")
        L.append(f"  {c(bold('Memory'), 'blue')}  "
                 f"{bar(None if f is None else f * 100, 22, frac_color(f))} "
                 f"{(f * 100) if f is not None else 0:3.0f}%"
                 f"   {c('%.1f / %.1f GiB' % (mused / 2**30, mtot / 2**30), 'grey')}"
                 + (f"   swap {c('%.1f / %.1f GiB' % (swused / 2**30, swtot / 2**30), 'cyan')}"
                    if swtot else f"   swap {c('none', 'grey')}"))
        if "available" in mem:
            L.append(c("    %.1f GiB used of %.1f GiB, %.1f GiB available"
                       % (mused / 2**30, mtot / 2**30, mem["available"] / 2**30), "grey"))
    L.append("")

    if dimms and dimms[0]:
        L.extend(dimm_lines(*dimms, width))
        L.append("")

    # total power: sum of GPU board power + CPU package power
    gpu_pw = [g["power"] for g in gpus if g["power"] is not None]
    if gpu_pw or cpu_power is not None:
        gp = sum(gpu_pw)
        parts = []
        if gpu_pw:                parts.append(f"GPU {gp:.0f}W")
        if cpu_power is not None:  parts.append(f"CPU {cpu_power:.0f}W")
        total = gp + (cpu_power or 0.0)
        parts.append(bold(f"total {total:.0f}W"))
        L.append(f"  {c(bold('Power'), 'blue')}  " + c("   ".join(parts), "cyan"))
        L.append("")

    L.append(c("  Ctrl-C to quit", "grey"))
    return L


def render(lines):
    # cursor home, redraw each line clearing to EOL, then clear below
    out = "\033[H" + "".join(line + "\033[K\n" for line in lines) + "\033[J"
    sys.stdout.write(out); sys.stdout.flush()


def main():
    global COLOR
    args = parse_args()
    tty = sys.stdout.isatty()
    COLOR = tty and not args.no_color
    once = args.once or not tty

    if args.enable_dimms:
        try:
            setup_dimms(args.probe_dimms)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            sys.exit(f"{PROG}: {error}")
        temps, expected = read_dimm_temps()
        print("\n".join(dimm_lines(temps, expected, shutil.get_terminal_size().columns)))
        if not temps or None in temps.values() or len(temps) < expected:
            sys.exit(f"{PROG}: incomplete DIMM readings")
        return

    meter = CpuMeter()
    rapl = RaplMeter()
    turbo = TurbostatMeter(args.interval)
    gpu_sensors = find_gpu_sensors(args.gpu_sensors)
    gs_fails = 0   # disable the helper after repeated empties (unsupported / not root)
    busy_cache = {}  # per-bus fdinfo differencers, kept across frames (AMD utilisation)
    if not args.no_autolearn:
        # One-time: work out which sensor row is which GPU, then remember it. No-op
        # once the map is complete, so only the first run on a machine pays for it.
        # In the live view the frame carries the progress; only speak up when there
        # is no frame to repeat it (--once, or piped output).
        autolearn(gpu_sensors, quiet=not once, vendor=args.vendor)
    # prime CPU/power deltas so the first frame shows real values, not noise
    time.sleep(min(args.interval, 0.3))
    if once and turbo.snapshot() is None:
        deadline = time.monotonic() + args.interval + 1.0   # let turbostat emit one row
        while turbo.snapshot() is None and time.monotonic() < deadline:
            time.sleep(0.1)

    if not once:
        sys.stdout.write("\033[2J\033[?25l")  # clear screen, hide cursor
    try:
        while True:
            width = shutil.get_terminal_size((100, 40)).columns
            gpus = read_gpus(vendor=args.vendor, busy=busy_cache)
            extra = read_gpu_extra(gpu_sensors, gpus)  # mem/hot-spot temps nvidia-smi lacks
            if gpu_sensors and gpus:
                if extra is None:                 # binary unusable, not merely unaligned
                    gs_fails += 1
                    if gs_fails >= 3:             # never works here — stop spawning it
                        gpu_sensors = None
                else:
                    gs_fails = 0
            extra = extra or {}
            pending = set(_unknown(gpus)) if (gpu_sensors and gpus) else set()
            for g in gpus:
                g["sensor_learning"] = g["index"] in pending and g["index"] not in extra
                ex = extra.get(g["index"])
                if not ex:
                    continue
                if g["mem_temp"] is None and ex["mem"] is not None:
                    g["mem_temp"] = ex["mem"]
                if ex.get("hotspot") is not None:
                    g["hotspot"] = ex["hotspot"]
            agg, cores = meter.update()
            water, flow = read_flow_sensor()
            # prefer turbostat for package power (accurate); fall back to RAPL
            snap = turbo.snapshot()
            if snap and snap.get("pkg") is not None:
                pkg_w, cor_w, mhz = snap["pkg"], snap.get("cor"), snap.get("mhz")
            else:
                pkg_w, cor_w, mhz = rapl.watts(), None, None
            cpu = {"usage": agg, "cores": cores, "temp": read_cpu_temp(),
                   "power": pkg_w, "cores_power": cor_w, "mhz": mhz}
            cooling = {"water": water, "flow": flow}
            mem = read_meminfo()
            frame = build_frame(gpus, cpu, cooling, mem, args.interval, width, read_dimm_temps())
            if once:
                print("\n".join(frame))
                break
            render(frame)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        turbo.stop()
        if not once:
            sys.stdout.write("\033[?25h\n")  # show cursor
            sys.stdout.flush()


if __name__ == "__main__":
    main()

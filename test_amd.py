#!/usr/bin/env python3
"""Fixture checks for supersensor's AMD/NVIDIA sysfs readers.

Builds a throwaway sysfs-shaped tree (real symlinks, as the kernel has) and points the
module's path roots at it, so the readers are exercised on cards that are not present --
an RX 9700 AI PRO among them -- without needing the hardware."""
import importlib.util, glob as globmod, os, shutil, sys, tempfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load():
    spec = importlib.util.spec_from_file_location("ss", os.path.join(HERE, "supersensor.py"))
    m = importlib.util.module_from_spec(spec)
    argv = sys.argv
    sys.argv = ["supersensor"]
    try:
        spec.loader.exec_module(m)
    except SystemExit:
        pass
    sys.argv = argv
    return m


def mk(path, val):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(str(val))


def symlink(target, link):
    os.makedirs(os.path.dirname(link), exist_ok=True)
    os.symlink(target, link)


def build_tree(root):
    """A sysfs fragment: two NVIDIA cards (one healthy, one with only /proc) and an
    R9700 with the full amdgpu sensor set."""
    devices = []

    def card(bus, vendor, device, subv, subd, driver, cards=(), hwmon=None):
        dev = os.path.join(root, "pci", bus)
        mk(os.path.join(dev, "class"), "0x030000")
        mk(os.path.join(dev, "vendor"), hex(vendor))
        mk(os.path.join(dev, "device"), hex(device))
        mk(os.path.join(dev, "subsystem_vendor"), hex(subv))
        mk(os.path.join(dev, "subsystem_device"), hex(subd))
        # driver symlink exactly as the kernel exposes it
        drv = os.path.join(root, "bus", "pci", "drivers", driver)
        os.makedirs(drv, exist_ok=True)
        symlink(drv, os.path.join(dev, "driver"))
        if hwmon:
            # Real layout: device/hwmon/hwmonN is the sensor node, /sys/class/hwmon/hwmonN
            # links to it, and hwmonN/device links back to the owning PCI device.
            hw = os.path.join(dev, "hwmon", hwmon)
            mk(os.path.join(hw, "name"), driver)
            symlink(hw, os.path.join(root, "hwmon", hwmon))
            symlink(dev, os.path.join(hw, "device"))
        for cname, attrs in cards:
            cd = os.path.join(dev, "drm", cname)
            # cardN/device -> PCI device; attributes therefore live on the PCI device dir
            symlink(dev, os.path.join(cd, "device"))
            for k, v in attrs.items():
                mk(os.path.join(dev, k), v)
        devices.append(dev)
        return dev

    # Healthy NVIDIA card. The kernel exposes no mem_info_vram_* for the nvidia driver
    # (nvidia-smi gets VRAM over libnvidia-ml ioctls), so the fixture must not write
    # them either. Two labelled channels, with junction on temp1, so a reader that
    # blindly treats temp1_input as the core temperature is caught reporting one sensor
    # as both core and hot spot.
    nv = card("0000:41:00.0", 0x10DE, 0x2B85, 0x10DE, 0x16A1, "nvidia", hwmon="hwmon7",
              cards=[("card5", {})])
    nhw = os.path.join(nv, "hwmon", "hwmon7")
    mk(os.path.join(nhw, "temp2_input"), 44000)
    mk(os.path.join(nhw, "temp2_label"), "edge")
    mk(os.path.join(nhw, "temp1_input"), 52000)
    mk(os.path.join(nhw, "temp1_label"), "junction")
    mk(os.path.join(nhw, "power1_input"), 350000000)
    # NVIDIA card with the driver wedged: no hwmon at all.
    card("0000:01:00.0", 0x10DE, 0x2B85, 0x10DE, 0x16A1, "nvidia")
    # A card bound to vfio-pci for passthrough: display class, NVIDIA vendor ids, but
    # neither nvidia nor amdgpu bound, so it must not show as an all-n/a phantom.
    card("0000:02:00.0", 0x10DE, 0x2B85, 0x10DE, 0x16A1, "vfio-pci")
    # A nouveau card. No nvidia-smi exists on such a host, so this reader is the only
    # source; nouveau's hwmon node is an *unlabelled* temp1_input.
    nov = card("0000:04:00.0", 0x10DE, 0x1B80, 0x10DE, 0x11A3, "nouveau", hwmon="hwmon8")
    mk(os.path.join(nov, "hwmon", "hwmon8", "temp1_input"), 61000)

    # AMD Radeon AI PRO R9700 (1002:7551) with every sensor amdgpu can expose.
    r9 = card("0000:03:00.0", 0x1002, 0x7551, 0x1DA2, 0xE490, "amdgpu", hwmon="hwmon9",
              cards=[("card6", {"gpu_busy_percent": 87,
                                "mem_info_vram_used": 12884901888,
                                "mem_info_vram_total": 34359738368})])
    hw = os.path.join(root, "hwmon", "hwmon9")
    for chan, (label, val) in {"1": ("edge", 48000), "2": ("junction", 61000),
                               "3": ("mem", 58000)}.items():
        mk(os.path.join(hw, "temp%s_input" % chan), val)
        mk(os.path.join(hw, "temp%s_label" % chan), label)
    mk(os.path.join(hw, "power1_input"), 215000000)
    mk(os.path.join(hw, "power1_cap"), 300000000)
    mk(os.path.join(hw, "fan1_input"), 1750)
    mk(os.path.join(hw, "freq1_input"), 2400000000)
    del r9

    # An old radeon card: same vendor, but an unlabelled temp1_input, no junction/mem/fan
    # channels, and a DRM node with no gpu_busy_percent -- so it is also the card that
    # exercises the fdinfo fallback.
    rd = card("0000:05:00.0", 0x1002, 0x67DF, 0x1002, 0x0B37, "radeon", hwmon="hwmon10",
              cards=[("card7", {"mem_info_vram_used": 1073741824,
                                "mem_info_vram_total": 8589934592})])
    mk(os.path.join(rd, "hwmon", "hwmon10", "temp1_input"), 73000)
    return devices


def patch(m, root, devices):
    real_glob = globmod.glob
    m._PCI_IDS_FILES = (os.path.join(root, "pci.ids"),)
    mk(m._PCI_IDS_FILES[0], "1002  AMD\n\t7551  Navi 48\n\t\t1da2 e490  Radeon AI PRO R9700\n")
    m._state_dir = lambda: root

    def fake_glob(pat, *a, **k):
        if pat == "/sys/bus/pci/devices/*":
            return list(devices)
        if pat == "/proc/driver/nvidia/gpus/*/information":
            return []
        if pat == "/sys/class/hwmon/hwmon*":
            return real_glob(os.path.join(root, "hwmon", "hwmon*"))
        if pat == "/sys/class/drm/card[0-9]*":
            return [p for p in real_glob(os.path.join(root, "pci", "*", "drm", "card*"))
                    if real_glob(p)]
        if os.path.isabs(pat) and not pat.startswith(root) and not pat.startswith("/sys"):
            return real_glob(pat)
        return real_glob(pat, *a, **k)

    m.glob = type("G", (), {"glob": staticmethod(fake_glob)})()
    return m


def load_stress_reader():
    """stress.py's read_gpu_temps, with torch stubbed out (it need not be installed)."""
    src = open(os.path.join(HERE, "stress.py")).read().split("class Sampler")[0]
    src = src.replace("import torch", "")
    ns = {}
    exec(compile(src, "stress.py", "exec"), ns)
    return ns["read_gpu_temps"]


def main():
    root = tempfile.mkdtemp(prefix="supersensor-fixture-")
    try:
        m = patch(load(), root, build_tree(root))
        fails = []

        def check(cond, msg):
            print(("  ok   " if cond else "  FAIL ") + msg)
            if not cond:
                fails.append(msg)

        print("AMD R9700 (autodetected from sysfs):")
        with mock.patch.object(m.subprocess, "run", side_effect=FileNotFoundError) as query:
            amd = m.read_amd_sysfs()
            check(query.call_count == 1 and query.call_args[0][0][-1].endswith("05:00.0"),
                  "only the card absent from pci.ids needs a udev lookup")
        check(len(amd) == 2, "the amdgpu and radeon cards, and nothing else (%d)" % len(amd))
        rd = [g for g in amd if g["bus"] == "0000:05:00.0"]
        check(bool(rd), "the radeon card is collected")
        if rd:
            check(rd[0]["name"] == "AMD GPU", "generic name when udev is unavailable")
            check(rd[0]["temp"] == 73.0,
                  "radeon's unlabelled temp1_input -> temp (%s)" % rd[0]["temp"])
            check(rd[0]["hotspot"] is None and rd[0]["mem_temp"] is None,
                  "radeon invents no junction/mem channel it does not have")
        amd = [g for g in amd if g["bus"] == "0000:03:00.0"]
        if amd:
            g = amd[0]
            check(g["vendor"] == "amd", "vendor tagged amd")
            check("R9700" in g["name"], "name from pci.ids: %r" % g["name"])
            check(g["temp"] == 48.0, "edge temp -> temp (%s)" % g["temp"])
            check(g["hotspot"] == 61.0, "junction -> hotspot (%s)" % g["hotspot"])
            check(g["mem_temp"] == 58.0, "mem channel -> mem_temp (%s)" % g["mem_temp"])
            check(abs(g["power"] - 215.0) < 1e-6, "power1_input -> W (%s)" % g["power"])
            check(g["power_max"] == 300.0, "power1_cap -> limit (%s)" % g["power_max"])
            check(g["fan"] == 1750 and g["fan_unit"] == "rpm", "fan in rpm")
            check(g["util"] == 87, "gpu_busy_percent -> util")
            check(abs(g["mem_total"] - 32768) < 1, "vram total MiB (%s)" % g["mem_total"])
            check(g["clock"] == 2400.0, "clock MHz (%s)" % g["clock"])

        print("AMD model missing from an older pci.ids:")
        model = "Navi 48 [Radeon AI PRO R9700]"
        props = mock.Mock(stdout="DRIVER=amdgpu\nID_MODEL_FROM_DATABASE=" + model + "\n")
        with mock.patch.object(m, "_pci_name", return_value=""), \
                mock.patch.object(m.subprocess, "run", return_value=props) as query:
            for _ in range(2):
                by_bus = {g["bus"]: g["name"] for g in m.read_amd_sysfs()}
                check(by_bus["0000:03:00.0"] == "Radeon AI PRO R9700",
                      "model from udev without the chip codename")
            check(query.call_count == 1 and query.call_args[0][0][-1].endswith("03:00.0"),
                  "udev results are cached across refreshes")
        with mock.patch.object(m, "_pci_name", return_value=model):
            check(m._amd_name("", 0x1002, 0x7551, None, None) == "Radeon AI PRO R9700",
                  "the same model formatting applies to pci.ids")
        with mock.patch.object(m, "_pci_name", return_value="Sapphire Radeon [OC]"):
            check(m._amd_name("", 0x1002, 0x7551, None, None) == "Sapphire Radeon [OC]",
                  "non-model brackets leave a board name intact")

        print("NVIDIA sysfs fallback:")
        nv = m.read_nvidia_sysfs()
        check(len(nv) == 3, "both bound NVIDIA cards plus the nouveau card (%d)" % len(nv))
        check(all(g["bus"] != "0000:02:00.0" for g in nv),
              "the vfio-pci passthrough card is not a phantom GPU")
        nov = [g for g in nv if g["bus"] == "0000:04:00.0"]
        check(bool(nov), "a nouveau host (no nvidia-smi at all) still lists its card")
        if nov:
            check(nov[0]["temp"] == 61.0,
                  "nouveau's unlabelled temp1_input -> temp (%s)" % nov[0]["temp"])
            check(nov[0]["hotspot"] is None, "unlabelled channel does not invent a hot spot")
        healthy = [g for g in nv if g["bus"] == "0000:41:00.0"]
        if healthy:
            g = healthy[0]
            check(g["hotspot"] == 52.0, "junction -> hotspot (%s)" % g["hotspot"])
            # junction sits on temp1, so this catches temp being read from temp1_input
            # unconditionally and mirroring the hot spot.
            check(g["temp"] == 44.0, "edge -> temp, not temp1 (%s)" % g["temp"])
            check(abs(g["power"] - 350.0) < 1e-6, "power -> W (%s)" % g["power"])
            check(g["mem_total"] is None and g["mem_used"] is None,
                  "nvidia has no mem_info_vram_* in sysfs, so VRAM stays n/a")

        print("combined read_gpus (smi unavailable):")
        m.read_gpu_info = lambda: []
        allg = m.read_gpus()
        # 3 readable NVIDIA-vendor cards (nvidia x2, nouveau) + 2 AMD (amdgpu, radeon);
        # the vfio card is out.
        check(len(allg) == 5, "every readable card collected (%d)" % len(allg))
        check([g["index"] for g in allg] == [0, 1, 2, 3, 4], "indices are unique and dense")
        check([g["vendor"] for g in allg] == ["nvidia"] * 3 + ["amd"] * 2,
              "NVIDIA-vendor cards first, AMD numbered after")
        check(all(g["bus"] != "0000:02:00.0" for g in allg),
              "the vfio-pci card is excluded from every vendor")
        check(len(m._nvidia_only(allg)) == 3, "_nvidia_only filters AMD out of row alignment")
        # The NVIDIA-vendor fixture cards have no /proc/driver/nvidia, so they are
        # legitimately unknown; the AMD card is not, because its hwmon needs no row
        # alignment at all.
        check(m._unknown(allg) == [0, 1, 2], "only NVIDIA cards are ever 'unknown' (%s)"
              % m._unknown(allg))
        check(3 not in m._unknown(allg), "the AMD card is never 'unknown'")
        check(m.read_gpus(vendor="amd") and
              all(g["vendor"] == "amd" for g in m.read_gpus(vendor="amd")),
              "--vendor amd restricts to AMD")
        check(set(g["bus"] for g in m.read_gpus(vendor="nvidia")) ==
              {"0000:41:00.0", "0000:01:00.0", "0000:04:00.0"},
              "--vendor nvidia includes the nouveau card")

        print("fdinfo utilisation fallback (kernels without gpu_busy_percent):")
        clock = [1000.0]
        counter = {"ns": 0}
        real_mono = m.time.monotonic
        m.time = type("T", (), {"monotonic": staticmethod(lambda: clock[0])})()
        try:
            b = m._FdinfoBusy()
            check(b.update(None) is None, "unreadable counter -> n/a")
            check(b.update(counter["ns"]) is None, "first sample has no interval -> n/a")
            clock[0] += 1.0
            counter["ns"] += 500000000                    # 0.5s busy in 1s wall
            check(abs(b.update(counter["ns"]) - 50.0) < 0.01, "half a second busy -> 50%")
            clock[0] += 1.0
            counter["ns"] += 2000000000                   # 2s busy in 1s wall
            check(abs(b.update(counter["ns"]) - 100.0) < 0.01,
                  "over-subscribed clamps to 100%")
            counter["ns"] = 0                             # counter reset
            clock[0] += 1.0
            check(b.update(counter["ns"]) is None, "counter reset is not negative")
        finally:
            m.time = type("T", (), {"monotonic": staticmethod(real_mono)})()

        # The scan is keyed by canonical bus and covers every card in one walk.
        print("fdinfo scan maps cards by bus:")
        real_ns, real_canon = m._fdinfo_engine_ns, m._canon_bus
        try:
            seen = []

            def fake_scan(cards):
                seen.append(len(cards))
                return {"0000:79:00.0": 4242}

            m._fdinfo_engine_ns = fake_scan
            amd = m.read_amd_sysfs()
            # The R9700 has gpu_busy_percent (87) and must keep it; the radeon card has
            # no such attribute, so it is the one card that needs the scan.
            by_bus = {g["bus"]: g["util"] for g in amd}
            check(seen == [1], "exactly one scan, covering only the card that needs it (%s)"
                  % seen)
            check(by_bus.get("0000:03:00.0") == 87,
                  "gpu_busy_percent still wins where present")
            check(by_bus.get("0000:05:00.0") is None,
                  "first fallback sample has no interval yet -> n/a")
        finally:
            m._fdinfo_engine_ns, m._canon_bus = real_ns, real_canon

        print("power underflow repair (unsigned sysfs counter carrying a signed value):")
        check(abs(m._power_watts(215000000) - 215.0) < 1e-9, "a normal reading is unchanged")
        check(abs(m._power_watts(4294967235)) < 1e-6,
              "4294967235 uW (-61 uW) is ~0W, not 4295W (%s)" % m._power_watts(4294967235))
        check(abs(m._power_watts(4294967295)) < 1e-6, "-1 uW does not read as 4295W")
        check(m._power_watts(4294967235) >= 0, "no -0W reaches the frame")
        check(abs(m._power_watts(600000000) - 600.0) < 1e-9,
              "a genuine 600W board is not mistaken for a negative")

        print("CPU temp ignores GPU/disk sensors and prefers a CPU driver:")
        real_glob_hw = m.glob.glob
        try:
            fsroot = os.path.join(root, "fakehw")
            for name, val in (("nvme", 38000), ("mt7925_phy0", 44000), ("amdgpu", 99000)):
                d = os.path.join(fsroot, name)
                mk(os.path.join(d, "name"), name)
                mk(os.path.join(d, "temp1_input"), val)
            names = sorted(os.listdir(fsroot))
            m.glob = type("G", (), {"glob": staticmethod(
                lambda pat, *a, **k: ([os.path.join(fsroot, n) for n in names]
                                      if pat == "/sys/class/hwmon/hwmon*"
                                      else real_glob_hw(pat, *a, **k)))})()
            got = m.read_cpu_temp()
            # amdgpu is a GPU and must not win; the hottest remaining sensor is the NIC.
            check(got == 44.0, "%s: GPU sensor excluded, falls back to a real sensor (%s)"
                  % ("read_cpu_temp", got))
            # A disk alone must not be mistaken for the CPU either.
            os.remove(os.path.join(fsroot, "mt7925_phy0", "temp1_input"))
            check(m.read_cpu_temp() == 38.0, "the only remaining sensor is used (%s)"
                  % m.read_cpu_temp())
            # The real regression: a CPU-ish sensor alongside a *hotter* disk. The old
            # code lumped both into one list and took max(), reporting the 70C nvme as
            # the CPU temperature instead of the 30C SoC sensor.
            d = os.path.join(fsroot, "soc_thermal")
            mk(os.path.join(d, "name"), "soc_thermal")
            mk(os.path.join(d, "temp1_input"), 30000)
            mk(os.path.join(fsroot, "nvme", "temp1_input"), 70000)
            names = sorted(os.listdir(fsroot))
            check(m.read_cpu_temp() == 30.0,
                  "a CPU-ish sensor beats a hotter disk (%s)" % m.read_cpu_temp())
            # And a real CPU driver beats both.
            d = os.path.join(fsroot, "k10temp")
            mk(os.path.join(d, "name"), "k10temp")
            mk(os.path.join(d, "temp1_input"), 25000)
            mk(os.path.join(d, "temp1_label"), "Tctl")
            names = sorted(os.listdir(fsroot))
            check(m.read_cpu_temp() == 25.0, "a CPU hwmon driver wins outright")
        finally:
            m.glob = type("G", (), {"glob": staticmethod(real_glob_hw)})()

        print("system memory (/proc/meminfo):")
        mem = m.read_meminfo()
        check(bool(mem) and mem["total"] > 0, "meminfo parsed (%s)" % (sorted(mem) or "empty"))
        if mem:
            check(mem["used"] + mem["available"] <= mem["total"] + 1,
                  "used is total-available, so it never exceeds total")
            check(mem["used"] < mem["total"], "a live host is not reported as 100% used")
            check(mem.get("swap_total", 0) >= mem.get("swap_used", 0), "swap used <= total")
        else:
            check(False, "no meminfo")

        # Feed both readers the same mixed host even on GPU-free build runners.
        print("stress.py index agreement:")
        try:
            stress = load_stress_reader()
            smi = "0, N/A, N/A\n1, 61, N/A\n2, 44, N/A\n"
            with mock.patch.dict(stress.__globals__, {"glob": m.glob}), \
                    mock.patch("subprocess.run", return_value=mock.Mock(stdout=smi)):
                temps = stress()
            check(sorted(temps) == [g["index"] for g in allg], "same indices for all devices")
            r9 = next(g for g in allg if g["bus"] == "0000:03:00.0")
            check(temps[r9["index"]] == (r9["temp"], r9["mem_temp"]),
                  "same R9700 core and memory readings at the same index")
        except Exception as err:
            check(False, "stress.py reader raised: %r" % err)

        print("\n%d check(s) failed" % len(fails))
        return 1 if fails else 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

# supersensor

A mini-[nvtop](https://github.com/Syllo/nvtop)-style **live terminal monitor** that puts your
GPUs, CPU, DIMMs, and liquid-cooling loop on one screen — including sensors the usual tools can't reach
(GPU **memory** temps on Blackwell, CPU **package power**, coolant **temp + flow**).

It's a single dependency-free Python script (stdlib only) and **degrades gracefully**: every data
source is optional, and anything unsupported on your machine simply shows `n/a` instead of failing.

**NVIDIA and AMD GPUs are both detected automatically**, in any combination, with no configuration
and no ROCm/rocm-smi install.

![supersensor in action](supersensor.gif)

*Four GPUs under a live vLLM workload while a CPU load ramps across all cores. Values are
color-coded by load/temperature (green → yellow → red); each GPU shows core/memory/hot-spot temps
and power, the CPU shows aggregate + per-core usage, and the loop shows coolant temp + flow.*

## What it shows

- **Per GPU** — name, utilization, SM clock, VRAM used/total, **core temp**, **memory temp**,
  **hot spot**, fan, power draw/limit. Works for NVIDIA and AMD cards at the same time.
- **CPU** — aggregate usage, average frequency, package temp, **package power** (+ core power),
  and a **per-core usage grid** (index · bar · %).
- **Memory** — system RAM used/total, a usage bar, and swap. "Used" is `total - MemAvailable`,
  so reclaimable page cache is not counted as used (this is what `free`'s used column reports).
- **DDR5 DIMMs** — live temperature per module, the hottest slot and the number of valid readings.
- **Coolant** — water temperature and flow rate (L/h), if a supported loop sensor is present.
- **Total power** — sum of GPU board power + CPU package power.

## Requirements

- **Python 3.7+** and Linux with GNU coreutils. The monitor uses the Python standard library.
- Everything below is **optional**; supersensor uses whatever is available:

| Source | Provides | Needs | If unavailable |
|---|---|---|---|
| `nvidia-smi` | NVIDIA GPU util, VRAM, core temp, power, fan, clock | NVIDIA driver | falls back to sysfs: name/temp/power only |
| sysfs `/sys/class/drm`, hwmon | **AMD** (`amdgpu`, `radeon`) GPU util, VRAM, temps, power, fan, clock | either driver | AMD cards absent |
| sysfs + `/proc/driver/nvidia` | NVIDIA fallback when `nvidia-smi` fails, and `nouveau` cards | `nvidia`/`nouveau` driver | NVIDIA cards absent |
| [`nvidia-gpu-sensors`](https://github.com/philipl/nvidia-gpu-sensors) | NVIDIA GPU **memory** & **hot-spot** temp | binary + root | those columns show `n/a` (nvidia-smi's mem temp still used if it has one) |
| `turbostat` | CPU **package**/core power, avg freq | `turbostat` + root + MSR | falls back to RAPL |
| RAPL (`/sys/class/powercap`) | CPU package power | powercap + root | power shows `n/a` |
| `/proc/stat` | CPU usage (aggregate + per-core) | Linux | usage shows `n/a` |
| `/proc/meminfo` | system RAM used/total + swap | Linux | Memory section is hidden |
| Linux `spd5118` hwmon | DDR5 DIMM temperatures | [bound temperature sensors](#ddr5-dimm-temperatures) | DIMMs section is hidden |
| hwmon (`/sys/class/hwmon`) | CPU package temp | `lm-sensors`/kernel | temp shows `n/a` |
| Aquacomputer `highflownext` | coolant temp + flow | `aquacomputer` kernel module | Coolant section is hidden |

## Install on Linux

The [latest Linux release](https://github.com/Cloud-Exit/supersensor/releases/latest)
includes static x86-64 and ARM64 builds of the patched NVIDIA helper. Download the
release archive and its checksum on the machine you want to monitor.

```sh
(set -e
 cd "$(mktemp -d)"
 base=https://github.com/Cloud-Exit/supersensor/releases/latest/download
 curl -fLO "$base/supersensor-linux.tar.gz"
 curl -fLO "$base/SHA256SUMS"
 sha256sum -c SHA256SUMS
 tar -xzf supersensor-linux.tar.gz
 python3 supersensor/install.py
)
sudo supersensor --once --no-autolearn
```

The installer checks NVIDIA driver information and PCI display controllers.
An NVIDIA GPU selects the helper for the host CPU, including on mixed AMD/NVIDIA
systems. An AMD-only or CPU-only machine gets the monitor alone. The installer
verifies the selected helper and installs it beside `supersensor` in `/usr/local/bin`.
Replacing a different helper keeps a numbered backup. No downloads or compilation
are needed after extracting the archive.

Use `--bindir "$HOME/.local/bin"` for a user install, `--gpu-sensors no` to skip
the helper, or `--gpu-sensors yes` when staging for an NVIDIA machine. If the
CPU architecture is unsupported, use `--source /path/to/nvidia-gpu-sensors`
with your own build or skip the helper.

### From a source checkout

Git checkouts and GitHub's automatic source archives include the patched C source.
Installing on an NVIDIA machine from source requires a C11 compiler.

```sh
make install                     # auto-detect GPUs
make install GPU_SENSORS=no      # monitor only
make install-gpu-sensors         # force a helper-only installation
```

`PREFIX`, `BINDIR`, `DESTDIR` and `GPU_SENSORS_SRC` are supported.
`make uninstall` removes the monitor and leaves the shared helper in place.

## Usage

```sh
sudo supersensor              # full data (package power + GPU mem temps need root)
supersensor                   # works too — those root-only sources show n/a
supersensor --interval 2      # refresh every 2s (default 1s)
supersensor --once            # print a single frame and exit (good for logs/pipes)
supersensor --no-color        # plain text
supersensor --vendor amd      # only AMD cards (default: auto-detect both vendors)
supersensor --gpu-sensors /path/to/nvidia-gpu-sensors
```

You can also run it without installing: `make monitor` (= `sudo python3 supersensor.py`), or
directly with `python3 supersensor.py`.

### Why sudo?

CPU package power and NVIDIA hot-spot temperature can require elevated access.
The bundled helper reads NVIDIA thermal registers through the driver's ioctl
interface. AMD sensors come from sysfs and need no privileges.

## DDR5 DIMM temperatures

Run `supersensor` for live readings or `supersensor --once` for one sample. Any board with
DDR5 hubs already bound to the Linux `spd5118` driver can report temperatures. Monitoring
reads sysfs without root. It never loads DIMM drivers, probes I2C addresses or reads module
serial numbers, even under `sudo`.

```text
  DIMMs  8/8   hottest 59.25°C  C1
    A1 52.50°C  B1 58.25°C  C1 59.25°C  D1 50.50°C
    E1 48.00°C  F1 50.25°C  G1 49.50°C  H1 44.00°C
```

SuperSensor uses Linux bus-address IDs such as `2-0050` wherever it cannot confirm a slot.
Disabled, unreadable or suspect sensors show `n/a` and do not contribute to the peak.
The count compares valid readings with the known module or slot count when available.

### Optional WRX90 setup

If sensors or slot names are missing after a reboot, run `sudo supersensor --enable-dimms`
once. This command loads `spd5118` if needed, prints a sample and exits. It supports two boards.

- **ASUS Pro WS WRX90E-SAGE SE** uses `dmidecode` and the DDR5 SPD EEPROM to match unique
  module serials. The file `/run/wrx90-dimms.json` is compatible with `wrx90-dimms.py`.
  It stores the boot ID, sensor IDs, slot labels and module count. Serial numbers stay
  in memory. A changed boot ID or sensor set invalidates the labels.
- **Gigabyte WRX90 AI TOP with BIOS F4a** uses the verified ACPI controller paths and UIDs
  for slots A1–H1. Setup registers missing sensors on those routes and stops if an existing
  client is unbound or belongs to another driver.

If the ASUS board still has missing sensors, `sudo supersensor --enable-dimms --probe-dimms`
also checks unregistered addresses `0x50`–`0x53` on AMD DesignWare controller UIDs 1 and 2.
This optional step uses `i2c-dev` and registers only hubs that report the SPD5118 identity
and temperature capability. Both boards check two readings from each newly registered
sensor and remove that registration if validation fails.

## AMD GPUs

AMD cards are read straight from **sysfs** — no `rocm-smi`/`amd-smi`, no ROCm install. Cards are
found by walking `/sys/bus/pci` for display-class devices with the `amdgpu` or older `radeon` driver,
which works on integrated APUs and headless compute hosts as well as discrete cards (RX 9000 series,
**RX 9700 AI PRO / Radeon AI PRO R9700**, Radeon Pro, Instinct, …). A host with both vendors shows
both, side by side, with each card tagged by vendor.

SuperSensor looks up the model in `pci.ids`. If that file lacks the card's ID, SuperSensor
asks `udevadm` for the model at the same PCI address and caches the result. If neither source
has a name, the card still appears as `AMD GPU` with its available readings.
For names like `Navi 48 [Radeon AI PRO R9700]`, the heading shows `Radeon AI PRO R9700 [amd]`.

**Physical PCIe slots** come from occupied, numbered PCIe entries in the motherboard's
SMBIOS slot table. SuperSensor matches the PCI domain, bus and device, so firmware can
identify the card by its HDMI audio function. It hides ambiguous matches. Running
`sudo supersensor --once` with `dmidecode` installed saves the mapping for unprivileged
use until reboot in `/run/supersensor-pcie-slots.json`.

Temperatures come from the driver's hwmon channels, matched by **label** rather than index so a
kernel that orders them differently still lines up: `edge` → core temp, `junction` → hot spot,
`mem` → memory temp. `radeon` exposes only an unlabelled `temp1_input`, which is read as the core
temp. Power is `power1_input` against `power1_cap`, VRAM is `mem_info_vram_*`, utilization is
`gpu_busy_percent` (falling back to DRM `fdinfo` engine counters on kernels that do not expose it),
and the clock is the current `pp_dpm_sclk` state. **Fan is shown in RPM** for AMD where NVIDIA
reports duty %.

Sensors are tied to a card by resolving the hwmon/DRM node's real sysfs path against that card's
PCI device, so a multi-AMD-card host attributes every reading correctly rather than handing every
card the first one's numbers.

AMD needs none of the row-alignment machinery the NVIDIA memory/hot-spot path uses: sysfs is exact,
so AMD never shows `learning`.

Some SMU/firmware combinations publish a signed power counter through an unsigned sysfs attribute,
so a value a hair below zero arrives as `4294967235`. Read literally that is 4295 W — larger than the
card's own cap — so anything past a plausible board power is reinterpreted as the signed value it
was meant to be, and reported as ~0 W instead. Where only `power1_average` exists (some firmware
exposes no instantaneous counter), that is used instead.

`--vendor nvidia` or `--vendor amd` restricts collection to one vendor; the default `auto` detects
both. The filter also scopes the one-time sensor-row learning, so `--vendor amd` on a mixed host
does not spin up CUDA loads for cards the frame will not show.

## NVIDIA: when `nvidia-smi` cannot reach the driver

A driver/userspace version mismatch, a container without the device nodes, or a wedged module makes
`nvidia-smi` fail outright — indistinguishable from "no GPU here", which is why the GPU section
used to vanish. `nvidia-smi` is still preferred when it works, but if it returns nothing the card is
read from sysfs instead: name (from `/proc/driver/nvidia`, falling back to `pci.ids`), temperature
and power. **VRAM, SM utilization, clock and fan duty stay `n/a`** in that state, because the kernel
exposes none of them for this driver — nvidia-smi obtains those over `libnvidia-ml` ioctls, so unlike
amdgpu there is no `mem_info_vram_*` to fall back to.

The open-source **`nouveau`** driver is covered by the same path. Such a host has no `nvidia-smi` at
all, so this is its only source; nouveau's hwmon node is an unlabelled `temp1_input`, which is read
as the core temperature.

Only cards actually bound to `nvidia` or `nouveau` are read, so a card handed to `vfio-pci` for
passthrough does not appear as a phantom all-`n/a` GPU.

## NVIDIA GPU memory & hot-spot temps (nvidia-gpu-sensors)

`nvidia-smi` reports `temperature.memory` as `N/A` on many cards (e.g. RTX PRO 6000 Blackwell).
The [bundled helper](third_party/nvidia-gpu-sensors/) reads GPU memory temperature
via NVIDIA's driver and hot spot on supported Blackwell GPUs. Check the detected
devices with `sudo nvidia-gpu-sensors --mapping` and available sensors with
`sudo nvidia-gpu-sensors --sensors`.

The `--gpu-sensors` option and `$SUPERSENSOR_GPU_SENSORS` take priority.
SuperSensor then checks for a helper next to its own executable before
searching `$PATH` and the local build directories.

**Memory and hot spot** use the helper's `--mapping` output from the same
sample. SuperSensor joins Linux minor labels to full PCI addresses, then to
the NVIDIA display indices. RM device instances and Linux minors can differ.
Incomplete or conflicting mappings leave the extra readings unavailable.

**NVIDIA PCIe slots** appear in the GPU heading when the optional
`/etc/gpu-watch/cards.json` inventory maps the current driver UUID to a
matching `pci` address and a unique positive integer `slot`. A moved or
unconfirmed card has no slot label. Slot numbers come from the inventory.

For legacy helpers without mapping output, SuperSensor tries the NVIDIA
procfs device minors. If that fails, the legacy code falls back to
matching rows by core temperature, which only distinguishes a card while it sits at a temperature
no other card shares. Each sample then pins whichever cards it can, the result accumulates in
`~/.cache/supersensor/rowmap.json` keyed by the set of PCI bus ids present, and the last row
falls out by elimination. Unidentified cards show `learning` and a progress line until their turn
comes; identified ones show real readings straight away. On startup supersensor will also load
each unidentified GPU briefly via `stress.py` to force the issue, if a CUDA-capable torch is
present -- often it is not, even on a machine running GPUs, and it says so rather than waiting.
`--no-autolearn` skips that; `$SUPERSENSOR_STATE` relocates the cache.

## CPU package power

Best data comes from `turbostat` (part of `linux-cpupower` / `linux-tools`); supersensor streams it
in the background and shows `PkgWatt`, `CorWatt`, and `Bzy_MHz`. If turbostat isn't installed it
falls back to RAPL powercap counters, and if neither is readable, power shows `n/a`. CPU **usage**
(aggregate and per-core) comes from `/proc/stat` and needs no privileges.

## Coolant loop

Water temperature and flow are read from the kernel `aquacomputer` hwmon driver
(Aquacomputer **High Flow Next**: coolant temp + flow in dL/h, converted to L/h). If no such sensor
is present the Coolant section is simply omitted.

---

## GPU stress test (secondary)

The repo also ships a small CUDA burn-in used to exercise the GPUs while you watch temps in
supersensor. It's a Dockerized PyTorch fp16 matmul loop with built-in temp sampling (`stress.py`),
and it samples **AMD cards too** (via sysfs) when run against a ROCm torch.

```sh
make build                          # build the image (nvcr.io/nvidia/pytorch base)
make run                            # stress ALL GPUs for 5 min
make run TIMEOUT=600 GPUS='"device=0,1"'
make run ARGS="--size 8192 --interval 2"
```

Run it in one terminal and `sudo supersensor` in another to watch the loop heat up.

## Project layout

| File | Role |
|---|---|
| `supersensor.py` | **the monitor** (primary) — single-file, stdlib only |
| `stress.py` | GPU stress test (secondary) |
| `test_amd.py` | fixture tests for the AMD / NVIDIA-sysfs readers (no hardware needed) |
| `test_dimms.py` | tests for DDR5 readings, WRX90 slot mapping and setup with simulated hardware |
| `Makefile` | `install` / `monitor` (supersensor) and `build` / `run` (stress test) |
| `Dockerfile` | image for the stress test |

`python3 test_amd.py` builds a throwaway sysfs tree — including a Radeon AI PRO R9700 — and checks
that each sensor lands in the right field, so the AMD path is exercised without an AMD card.

## Building a Linux release

Run `make test` and `bash scripts/build-linux.sh` on native x86-64 and ARM64
Ubuntu hosts with `musl-tools`. Combine their `native/` outputs and run
`bash scripts/package-linux.sh` on x86-64. The release workflow runs these
steps when `VERSION` changes on main. Keep the script's `__version__`, release
notes and `VERSION` in sync.

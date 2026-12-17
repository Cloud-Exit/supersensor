Download **supersensor-linux.tar.gz** for x86-64 or ARM64 Linux. It contains both
static NVIDIA helpers. The installer detects NVIDIA GPUs and installs the matching
helper alongside SuperSensor. AMD-only and CPU-only systems get the monitor alone.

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

- Fixes missing NVIDIA cards when Linux device minors differ from RM instances.
- Maps memory and hot-spot readings by PCI address, including identical core temperatures.
- Shows physical PCIe slots when a local gpu-watch inventory confirms the UUID and PCI address.

Use Python 3.7+ and GNU coreutils. NVIDIA sensor availability depends on the driver
and GPU model. The installer leaves drivers, power limits and cooling controls alone.
The automatic GitHub source archives require a compiler for NVIDIA installs.

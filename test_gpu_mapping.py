"""Driver and slot identity tests. No GPU or elevated privileges required."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import supersensor as ss


GPUS = [{"index": 0, "bus": "00000001:F1:00.0", "temp": 55},
        {"index": 1, "bus": "00000000:F1:00.0", "temp": 55},
        {"index": 2, "bus": "0000:03:00.0", "vendor": "amd"}]
SLOT = """System Slot Information
    Designation: PCIE3
    Type: PCI Express x16
    Current Usage: In Use
    ID: 3
    Bus Address: 0000:03:00.1
"""
TABLE = """  GPU    Core Temp    Hot Spot    Mem Temp    NVVDD    MSVDD
  2     55.0 C   71.0 C   62.0 C   0.940 V   n/a
  9     55.0 C   83.0 C   52.0 C   0.920 V   n/a
"""
MAP = """mapping: minor=9 pci=0001:f1:00.0 id=0x0001f100 device=0 subdevice=0 probe=0
mapping: minor=2 pci=0000:f1:00.0 id=0x0000f100 device=1 subdevice=0 probe=1
"""


class MappingTest(unittest.TestCase):
    def read(self, mapping=MAP, table=TABLE):
        result = subprocess.CompletedProcess([], 0, table, mapping)
        with patch.object(ss.subprocess, "run", return_value=result) as run:
            values = ss.read_gpu_extra("/bin/helper", GPUS)
            self.assertEqual(run.call_args[0][0], ["/bin/helper", "--mapping"])
            return values

    def test_driver_mapping_beats_temperature_and_cache(self):
        with patch.object(ss, "_align", side_effect=AssertionError):
            data = self.read()
        self.assertEqual(set(data), {0, 1})
        self.assertEqual((data[0]["mem"], data[0]["hotspot"]), (52, 83))
        self.assertEqual((data[1]["mem"], data[1]["hotspot"]), (62, 71))

    def test_bad_or_partial_mapping(self):
        for mapping in (MAP.replace("minor=9", "minor=2"), MAP.replace("0000:", "0001:"),
                        MAP.splitlines()[0], MAP.replace("0001:", "0002:"), "mapping: bad"):
            self.assertEqual(self.read(mapping), {})
        self.assertEqual(self.read(table=TABLE.rsplit("  9 ", 1)[0]), {})

    @patch.object(ss, "_firmware_slots", return_value={})
    def test_slots_require_live_uuid_and_address(self, firmware):
        cards = {"GPU-aaa": {"slot": 1, "pci": "0001:f1:00.0"},
                 "GPU-bbb": {"slot": 3, "pci": "0000:f1:00.0"}}
        def contents(path):
            if path == "/etc/gpu-watch/cards.json":
                return json.dumps(cards)
            return "GPU UUID: GPU-aaa" if "0001:" in path else "GPU UUID: GPU-bbb"

        with patch.object(ss, "_read_text", side_effect=contents):
            self.assertEqual(ss.confirmed_slots(GPUS), {0: 1, 1: 3})
            cards["GPU-aaa"]["slot"] = 3
            self.assertEqual(ss.confirmed_slots(GPUS), {})
            cards["GPU-aaa"]["pci"] = "0000:f1:00.0"
            self.assertEqual(ss.confirmed_slots(GPUS), {1: 3})
            cards["GPU-ccc"] = cards.pop("GPU-bbb")
            self.assertEqual(ss.confirmed_slots(GPUS), {})
        for data in (None, "bad json", "[]"):
            with patch.object(ss, "_read_text", return_value=data):
                self.assertEqual(ss.confirmed_slots(GPUS), {})

    def test_firmware_slots_ignore_function_but_keep_domain_and_device(self):
        self.assertEqual(ss._pcie_slots(SLOT), {"0000:03:00": 3})
        for invalid in ("Available", "Unknown"):
            self.assertEqual(ss._pcie_slots(SLOT.replace("In Use", invalid)), {})
        for other in (SLOT.replace("PCIE3", "PCIE4"), SLOT.replace("03:00", "03:01")):
            self.assertEqual(ss._pcie_slots(SLOT + "\n" + other), {})
        self.assertEqual(ss._pcie_slots(SLOT.replace("03:00.1", "ff:1f.7")), {})
        with patch.object(ss, "_firmware_slots", return_value=ss._pcie_slots(SLOT)), \
                patch.object(ss, "_read_text", return_value=None):
            self.assertEqual(ss.confirmed_slots(GPUS), {2: 3})
            for bus in ("0001:03:00.0", "0000:03:01.0", "03:00.0"):
                self.assertEqual(ss.confirmed_slots([dict(GPUS[2], bus=bus)]), {})
        with patch.object(ss, "_firmware_slots", return_value=ss._pcie_slots(SLOT)), \
                patch.object(ss, "_nvidia_slots", return_value={0: 3, 1: 1}):
            self.assertEqual(ss.confirmed_slots(GPUS), {1: 1})

    def test_firmware_cache_only_for_current_boot(self):
        ss._firmware_slots.cache_clear()
        self.addCleanup(ss._firmware_slots.cache_clear)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(ss, "_BOOT_ID", Path(tmp) / "boot"), \
                patch.object(ss, "_PCIE_MAP", Path(tmp) / "slots"), \
                patch.object(ss.os, "geteuid", return_value=0) as uid, \
                patch.object(ss.subprocess, "check_output", return_value=SLOT) as query:
            ss._BOOT_ID.write_text("first")
            for _ in range(2):
                self.assertEqual(ss._firmware_slots(), {"0000:03:00": 3})
            uid.return_value = 1000
            ss._firmware_slots.cache_clear()
            self.assertEqual(ss._firmware_slots(), {"0000:03:00": 3})
            ss._BOOT_ID.write_text("next")
            ss._firmware_slots.cache_clear()
            self.assertEqual(ss._firmware_slots(), {})
            query.assert_called_once()

    def test_colocated_binary_precedes_path_and_respects_override(self):
        with patch.dict(os.environ, {"SUPERSENSOR_GPU_SENSORS": ""}), \
                patch.object(ss, "__file__", "/opt/bin/supersensor"), \
                patch.object(ss.shutil, "which", return_value="/usr/bin/nvidia-gpu-sensors"), \
                patch.object(ss.os.path, "isfile", return_value=True), \
                patch.object(ss.os, "access", return_value=True):
            self.assertEqual(ss.find_gpu_sensors(), "/opt/bin/nvidia-gpu-sensors")
            self.assertEqual(ss.find_gpu_sensors("/tmp/helper"), "/tmp/helper")


if __name__ == "__main__":
    unittest.main()

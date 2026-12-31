"""DDR5 sensor discovery, slot identity, display and opt-in setup on a fake sysfs."""
import ctypes
import errno
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch, mock_open

import supersensor as ss


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(value) + "\n")


class DimmTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.devices = root / "sys/bus/i2c/devices"
        self.devices.mkdir(parents=True)
        self.patch(ss, "_SYS", root / "sys")
        self.patch(ss, "_BOOT_ID", root / "boot_id")
        self.patch(ss, "_DIMM_MAP", root / "map.json")
        self.patch(ss, "COLOR", False)
        self.patch(ss.os, "geteuid", return_value=0)
        self.run = self.patch(ss.subprocess, "run")
        self.dmi = self.patch(ss.subprocess, "check_output", return_value="")
        self.stdout = self.patch(ss.sys, "stdout", io.StringIO())
        write(ss._BOOT_ID, "boot")

    def patch(self, obj, key, *args, **kwargs):
        p = patch.object(obj, key, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def board(self, vendor="ASUSTeK COMPUTER INC.", name="Pro WS WRX90E-SAGE SE", bios="1405"):
        dmi = ss._SYS / "class/dmi/id"
        write(dmi / "board_vendor", vendor)
        write(dmi / "board_name", name)
        write(dmi / "bios_version", bios)

    def adapter(self, number, uid, path):
        port = ss._SYS / f"bus/platform/devices/AMDI0010:{number:02d}"
        write(port / "firmware_node/path", path)
        write(port / "firmware_node/uid", uid)
        driver = ss._SYS / "bus/platform/drivers/i2c_designware"
        driver.mkdir(parents=True, exist_ok=True)
        (port / "driver").symlink_to(driver)
        bus = port / f"i2c-{number}"
        bus.mkdir()
        (self.devices / bus.name).symlink_to(bus)
        return bus

    def hub(self, name, temp=48250, driver="spd5118", serial=None):
        bus = self.devices / ("i2c-" + name.split("-")[0])
        bus.mkdir(exist_ok=True)
        dev = bus / name
        write(dev / "name", "spd5118")
        (self.devices / name).symlink_to(dev)
        if driver:
            target = ss._SYS / "bus/i2c/drivers" / driver
            target.mkdir(parents=True, exist_ok=True)
            (dev / "driver").symlink_to(target)
        if serial:
            (dev / "eeprom").write_bytes(bytes(517) + bytes.fromhex(serial))
        hw = dev / "hwmon/hwmon37"
        if temp is not None:
            write(hw / "name", "spd5118")
            write(hw / "temp1_input", temp)
        return hw

    def test_only_bound_sensors_and_no_cpu_fallback(self):
        self.hub("1-0050", driver=None)
        self.hub("1-0051", driver="eeprom")
        self.hub("1-0052", temp=None)
        self.hub("1-0058")
        self.hub("xyz-0053")
        self.assertEqual(ss.read_dimm_temps(), ({}, 0))
        hw = self.hub("12-0057")
        self.assertEqual(ss.read_dimm_temps(), ({"12-0057": 48.25}, 0))
        with patch.object(ss.glob, "glob", return_value=[str(hw)]):
            self.assertIsNone(ss.read_cpu_temp())
        self.run.assert_not_called()
        self.dmi.assert_not_called()

    def test_invalid_disabled_and_recovered_channel(self):
        self.hub("4-0050")
        hw = self.hub("5-0050")
        for value in (0, -250, -40250, 125250, 56001, "bad", ""):
            write(hw / "temp1_input", value)
            self.assertEqual(ss.read_dimm_temps()[0], {"4-0050": 48.25, "5-0050": None})
        write(hw / "temp1_input", 125000)
        write(hw / "temp1_enable", 0)
        self.assertIsNone(ss.read_dimm_temps()[0]["5-0050"])
        write(hw / "temp1_enable", 1)
        self.assertEqual(ss.read_dimm_temps()[0]["5-0050"], 125.0)
        write(hw.parent / "hwmon38/temp1_input", 56000)
        self.assertIsNone(ss.read_dimm_temps()[0]["5-0050"])

    def test_asus_checks_boot_clients_and_labels(self):
        self.board()
        self.hub("1-0050")
        self.hub("2-0050", 60500)
        names = ["1-0050", "2-0050"]
        key = ["boot", names]
        labels = {"1-0050": "E1", "2-0050": "A1"}
        raw = ({"1-0050": 48.25, "2-0050": 60.5}, 0)
        for bad in (None, [], [["other", names], labels, 8], [key, labels, 9],
                    [key, {"1-0050": "A1", "2-0050": "A1"}, 8], [key, labels, 1],
                    [key, {"9-0050": "H1"}, 8], [key, {"1-0050": "X1"}, 8],
                    [key, {"1-0050": []}, 8], [key, {}, True]):
            write(ss._DIMM_MAP, json.dumps(bad))
            self.assertEqual(ss.read_dimm_temps(), raw)
        write(ss._DIMM_MAP, "bad json")
        self.assertEqual(ss.read_dimm_temps(), raw)
        write(ss._DIMM_MAP, json.dumps([key, {"2-0050": "A1"}, 8]))
        self.assertEqual(ss.read_dimm_temps(), ({"1-0050": 48.25, "A1": 60.5}, 8))
        write(ss._DIMM_MAP, json.dumps([key, labels, 8]))
        self.assertEqual(list(ss.read_dimm_temps()[0].items()), [("A1", 60.5), ("E1", 48.25)])
        self.hub("2-0051")
        self.assertEqual(set(ss.read_dimm_temps()[0]), set(names + ["2-0051"]))
        self.run.assert_not_called()
        self.dmi.assert_not_called()

    def test_gigabyte_uses_unique_firmware_routes_and_exact_bios(self):
        self.adapter(21, 1, r"\_SB_.I2CB")
        self.adapter(7, 2, r"\_SB_.I2CC")
        self.hub("7-0053", 52750)
        self.hub("21-0050")
        raw = ({"7-0053": 52.75, "21-0050": 48.25}, 0)
        self.board("Gigabyte Technology Co., Ltd.", "WRX90 AI TOP", "F4b")
        self.assertEqual(ss.read_dimm_temps(), raw)
        with self.assertRaises(RuntimeError):
            ss.setup_dimms()
        self.board("Gigabyte Technology Co., Ltd.", "WRX90 AI TOP", "F4a")
        temps, expected = ss.read_dimm_temps()
        self.assertEqual(list(temps), [c + "1" for c in "ABCDEFGH"])
        self.assertEqual((temps["D1"], temps["E1"], temps["A1"], expected), (52.75, 48.25, None, 8))
        self.adapter(9, 2, r"\_SB_.I2CC")
        self.assertEqual(ss.read_dimm_temps(), raw)
        with self.assertRaises(RuntimeError):
            ss.setup_dimms()
        self.run.assert_not_called()

    def test_frame_with_and_without_memory_or_sensors(self):
        cpu = {"usage": 0, "temp": None, "cores": []}
        frame = ss.build_frame([], cpu, {}, {}, 1, 80, ({}, 0))
        self.assertFalse(any("DIMM" in line for line in frame))
        data = ({"A1": 62.75, "B1": None, "C1": 62.75, "D1": 48.25}, 8)
        frame = ss.build_frame([], cpu, {}, {}, 1, 40, data)
        i = next(i for i, line in enumerate(frame) if "DIMMs" in line)
        self.assertIn("3/8", frame[i])
        self.assertIn("hottest 62.75°C  A1, C1", frame[i])
        self.assertIn("n/a", frame[i + 1])
        self.assertIn("D1 48.25°C", frame[i + 2])
        self.assertNotIn("hottest", ss.dimm_lines({"A1": None}, 1, 80)[0])
        ss.COLOR = True
        colored = ss.dimm_lines(*data, 40)
        self.assertEqual([re.sub(r"\033\[\d+m", "", line) for line in colored], frame[i:i + 3])

    def test_dimms_fit_the_terminal(self):
        temps = {letter + "1": 47.25 for letter in "ABCDEFGH"}
        temps["G1"] = 60.5
        lines = ss.dimm_lines(temps, 8, 80)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[2].startswith("    E1 "))
        for width in (24, 40, 80, 100):
            lines = ss.dimm_lines(temps, 8, width)
            self.assertTrue(all(len(line) <= width for line in lines))
            self.assertIn("hottest 60.50°C  G1", "\n".join(lines))
        self.assertIn("1 sensor ", ss.dimm_lines({"7-0050": 60.5}, 0, 80)[0])

    def test_probe_flag_requires_explicit_setup(self):
        with patch.object(ss.sys, "argv", ["ss", "--probe-dimms"]), \
                patch.object(ss.sys, "stderr", io.StringIO()), self.assertRaises(SystemExit) as error:
            ss.main()
        self.assertEqual(error.exception.code, 2)
        self.run.assert_not_called()
        self.dmi.assert_not_called()

    def test_setup_asus_matches_unique_serials_without_probing(self):
        self.board("ASUS")
        self.hub("1-0050", serial="1234ABCD")
        self.hub("2-0050", 52750, serial="1234DEAD")
        self.dmi.return_value = (
            "Memory Device\n\tSize: 64 GB\n\tBank Locator: P0 CHANNEL E\n\tSerial Number: 0x1234abcd\n\n"
            "Memory Device\n\tSize: 64 GB\n\tLocator: DIMM_A1\n\tSerial Number: 1234DEAD\n\n"
            "Memory Device\n\tSize: No Module Installed\n\tLocator: DIMM_B1\n")
        with patch.object(ss, "_probe_asus") as probe, patch.object(ss.sys, "argv", ["ss", "--enable-dimms"]):
            ss.main()
            probe.assert_not_called()
        self.assertIn("hottest 52.75°C  A1", self.stdout.getvalue())
        self.assertEqual(ss.read_dimm_temps(), ({"A1": 52.75, "E1": 48.25}, 2))
        self.assertNotIn("1234", ss._DIMM_MAP.read_text())
        self.hub("2-0051", serial="1234ABCD")
        modules = {"A1": "1234DEAD", "B1": "1234DEAD", "E1": "1234ABCD"}
        self.assertEqual(ss._match_dimm_slots(ss._dimm_clients().values(), modules), {})
        self.run.assert_not_called()

    def test_setup_guards_and_gigabyte_preflight(self):
        with self.assertRaises(RuntimeError):
            ss.setup_dimms()
        self.board()
        with patch.object(ss.os, "geteuid", return_value=1000), self.assertRaises(RuntimeError):
            ss.setup_dimms()
        self.board("Gigabyte Technology Co., Ltd.", "WRX90 AI TOP", "F4a")
        self.adapter(1, 1, r"\_SB_.I2CB")
        self.adapter(2, 2, r"\_SB_.I2CC")
        self.hub("1-0053", driver=None)
        with patch.object(ss, "_register_dimm") as register:
            with self.assertRaises(RuntimeError):
                ss.setup_dimms(probe=True)
            with self.assertRaisesRegex(RuntimeError, "unbound"):
                ss.setup_dimms()
            register.assert_not_called()
        self.run.assert_not_called()

    def test_failed_registration_rolls_back_only_new_client(self):
        bus = self.adapter(5, 1, r"\_SB_.I2CB")
        self.hub("5-0050")
        ss._register_dimm(bus / "5-0050")
        self.assertFalse((bus / "new_device").exists())

        def bind(dev):
            self.hub(dev.name)
            return True

        with patch.object(ss, "_spd5118", side_effect=bind), patch.object(ss.time, "sleep"), \
                patch.object(ss, "_dimm_temp", side_effect=[42, 63]), self.assertRaises(RuntimeError):
            ss._register_dimm(bus / "5-0051")
        self.assertEqual((bus / "new_device").read_text(), "spd5118 0x51\n")
        self.assertEqual((bus / "delete_device").read_text(), "0x51\n")

    def test_probe_only_unclaimed_addresses_and_verified_ids(self):
        bus = self.adapter(7, 2, r"\_SB_.I2CC")
        self.adapter(8, 4, r"\_SB_.I2CE")
        self.hub("7-0051", driver=None)
        adapters = list(ss._dimm_adapters())
        with patch.object(ss, "_dimm_adapters", return_value=adapters), \
                patch("builtins.open", mock_open()) as opened, patch.object(ss.os, "fstat") as stat, \
                patch.object(ss, "_hub_identity", side_effect=[False, True, False]) as check, \
                patch.object(ss, "_register_dimm") as register:
            stat.return_value.st_rdev = os.makedev(89, 7)
            ss._probe_asus(0)
            opened.assert_called_once_with("/dev/i2c-7", "rb", buffering=0)
            self.assertEqual([call[0][1] for call in check.call_args_list], [0x50, 0x52, 0x53])
            register.assert_called_once_with(bus / "7-0052")

    def test_hub_identity_requires_repeatable_id_and_temperature_capability(self):
        def ioctl(fd, command, arg):
            if command == 0x0703:
                self.assertEqual(arg, 0x52)
            else:
                self.assertEqual((command, arg.direction), (0x0720, 1))
                reg, data = next(reads)
                self.assertEqual(arg.command, reg)
                ctypes.memmove(arg.data, data, len(data))

        with patch("fcntl.ioctl", side_effect=ioctl):
            hub = b"\x51\x18"
            for identity, feature, repeat, ok in ((hub, b"\x02", hub, True),
                                                   (b"xx", b"\x02", b"xx", False),
                                                   (hub, b"\0", hub, False),
                                                   (hub, b"\x02", b"xx", False)):
                reads = iter([(0, identity), (5, feature), (0, repeat)])
                self.assertEqual(ss._hub_identity(42, 0x52), ok)
        with patch("fcntl.ioctl", side_effect=OSError(errno.EBUSY, "busy")):
            self.assertFalse(ss._hub_identity(42, 0x52))


if __name__ == "__main__":
    unittest.main()

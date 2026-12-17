"""Exercise package selection and installation without root or physical GPUs."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import install


class InstallerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "system with spaces" / "bin"
        self.monitor = self.dest / "supersensor"
        self.helper = self.dest / install.HELPER
        self.pci = self.root / "pci"
        self.proc = self.root / "proc"
        (self.root / "supersensor.py").write_text("monitor")
        self.binaries = self.root / "bin"
        self.binaries.mkdir()
        checksums = []
        for arch in ("x86_64", "aarch64"):
            binary = self.binaries / f"nvidia-gpu-sensors-linux-{arch}"
            binary.write_text(arch)
            checksums.append(f"{hashlib.sha256(binary.read_bytes()).hexdigest()}  {binary.name}")
        (self.binaries / "SHA256SUMS").write_text("\n".join(checksums) + "\n")

    def device(self, num, vendor, cls):
        path = self.pci / str(num)
        path.mkdir(parents=True)
        (path / "vendor").write_text(vendor)
        (path / "class").write_text(cls)

    def deploy(self, arch="x86_64", **kwargs):
        with patch.object(install, "has_nvidia", return_value=install.has_nvidia(self.pci, self.proc)), \
                patch.object(install.platform, "machine", return_value=arch):
            install.install(self.dest, root=self.root, **kwargs)

    def test_cpu_amd_audio_and_unreadable_devices(self):
        self.deploy()
        self.assertTrue(self.monitor.is_file())
        self.assertFalse(self.helper.exists())
        self.device(0, "0x1002", "0x030000")
        self.device(1, "0x10de", "0x040300")
        self.device(2, "0x10de", "0x0c0330")
        self.device(3, "bad", "bad")
        self.deploy()
        self.assertFalse(self.helper.exists())

    def test_mixed_headless_machine_and_reinstall(self):
        self.device(0, "0x1002", "0x030000")
        self.device(1, "0x10DE", "0x030200")
        self.dest.mkdir(parents=True)
        self.helper.write_text("original")
        self.deploy()
        self.deploy()
        self.assertEqual(self.helper.read_text(), "x86_64")
        self.assertEqual(self.helper.stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.monitor.stat().st_mode & 0o777, 0o755)
        self.assertEqual([f.read_text() for f in self.dest.glob("*~")], ["original"])

    def test_arm_driver_inventory_without_sysfs(self):
        info = self.proc / "0000:01:00.0" / "information"
        info.parent.mkdir(parents=True)
        info.touch()
        self.deploy("arm64")
        self.assertEqual(self.helper.read_text(), "aarch64")

    def test_overrides(self):
        self.deploy("amd64", mode="yes")
        self.assertEqual(self.helper.read_text(), "x86_64")
        self.device(0, "0x10de", "0x030000")
        self.deploy("aarch64", mode="no")
        self.assertEqual(self.helper.read_text(), "x86_64")
        other = self.root / "alternate"
        other.write_text("user build")
        self.monitor.unlink()
        self.deploy(source=str(other), helper_only=True)
        self.assertEqual(self.helper.read_text(), "user build")
        self.assertFalse(self.monitor.exists())

    def test_never_install_a_damaged_or_unsupported_helper(self):
        self.device(0, "0x10de", "0x030000")
        with self.assertRaisesRegex(SystemExit, "No bundled helper"):
            self.deploy("riscv64")
        (self.binaries / "nvidia-gpu-sensors-linux-x86_64").write_text("damaged")
        with self.assertRaisesRegex(SystemExit, "Checksum mismatch"):
            self.deploy()
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()

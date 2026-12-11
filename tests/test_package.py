from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
from package_client import package_all


class ClientPackagesTest(unittest.TestCase):
    def test_downloads_work_when_built_on_either_operating_system(self):
        site = "https://board.example.com/codex-usage/"
        with TemporaryDirectory() as directory:
            windows, mac = package_all(ROOT / "app/client", Path(directory), site)
            with ZipFile(windows) as archive:
                self.assertIn("安装同步.cmd", archive.namelist())
                self.assertEqual(archive.read("server-url.txt").decode().strip(), site)
                self.assertFalse(any(name.endswith(".command") for name in archive.namelist()))
            with ZipFile(mac) as archive:
                prefix = "Codex-Usage-macOS/"
                self.assertIsNone(archive.testzip())
                self.assertEqual(archive.read(prefix + "server-url.txt").decode().strip(), site)
                for helper in ("collector.py", "mac_setup.py", "install.sh", "run.sh", "使用说明.md"):
                    self.assertIn(prefix + helper, archive.namelist())
                for action in ("安装同步", "启动看板", "确认看板登录", "显示登录码", "停止同步", "卸载同步"):
                    entry = archive.getinfo(prefix + action + ".command")
                    self.assertEqual(entry.create_system, 3)
                    self.assertEqual((entry.external_attr >> 16) & 0o777, 0o755)
                    script = archive.read(entry)
                    self.assertTrue(script.startswith(b"#!"))
                    self.assertNotIn(b"\r", script)
                self.assertFalse(any(name.endswith((".cmd", ".ps1")) for name in archive.namelist()))

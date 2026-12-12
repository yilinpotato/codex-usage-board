import hashlib
import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
import install
from package_client import bundled_version, package_all


class ClientPackagesTest(unittest.TestCase):
    def test_downloads_work_when_built_on_either_operating_system(self):
        site = "https://board.example.com/codex-usage/"
        with TemporaryDirectory() as directory:
            directory=Path(directory)
            windows, mac = package_all(ROOT / "app/client", directory, site)
            manifest=json.loads((directory/"collector-release.json").read_bytes())
            version=bundled_version((ROOT/"app/client/updater.py").read_bytes())
            self.assertEqual(manifest["version"],version)
            self.assertEqual(set(manifest["files"]),{"collector.py","updater.py"})
            release=directory/"releases"/str(version)
            for name, facts in manifest["files"].items():
                data=(release/name).read_bytes()
                self.assertEqual(facts,{"size":len(data),"sha256":hashlib.sha256(data).hexdigest()})
            with ZipFile(windows) as archive:
                self.assertIn("安装同步.cmd", archive.namelist())
                for member in archive.namelist():
                    if member.endswith((".cmd", ".ps1")):
                        self.assertNotIn(b"\n", archive.read(member).replace(b"\r\n", b""))
                for name in manifest["files"]:
                    self.assertEqual(archive.read(name),(release/name).read_bytes())
                self.assertEqual(archive.read("server-url.txt").decode().strip(), site)
                self.assertFalse(any(name.endswith(".command") for name in archive.namelist()))
            with ZipFile(mac) as archive:
                prefix = "Codex-Usage-macOS/"
                self.assertIsNone(archive.testzip())
                self.assertEqual(archive.read(prefix + "server-url.txt").decode().strip(), site)
                for name in manifest["files"]:
                    self.assertEqual(archive.read(prefix+name),(release/name).read_bytes())
                for helper in ("mac_setup.py", "install.sh", "run.sh", "使用说明.md"):
                    self.assertIn(prefix + helper, archive.namelist())
                for action in ("安装同步", "启动看板", "确认看板登录", "显示登录码", "停止同步", "卸载同步"):
                    entry = archive.getinfo(prefix + action + ".command")
                    self.assertEqual(entry.create_system, 3)
                    self.assertEqual((entry.external_attr >> 16) & 0o777, 0o755)
                    script = archive.read(entry)
                    self.assertTrue(script.startswith(b"#!"))
                    self.assertNotIn(b"\r", script)
                self.assertFalse(any(name.endswith((".cmd", ".ps1")) for name in archive.namelist()))

    def test_republish_never_replaces_files_under_an_existing_version(self):
        with TemporaryDirectory() as tmp:
            client=Path(tmp)/"client"
            downloads=Path(tmp)/"downloads"
            shutil.copytree(ROOT/"app/client",client,ignore=shutil.ignore_patterns("__pycache__"))
            (client/"updater.py").write_bytes(b"BUNDLED_VERSION = 7\r\n")
            site="https://board.example.com/"
            package_all(client,downloads,site)
            old_manifest=(downloads/"collector-release.json").read_bytes()
            old_source=(downloads/"releases/7/collector.py").read_bytes()
            package_all(client,downloads,site)
            with (client/"collector.py").open("ab") as source:
                source.write(b"\n# release fixture\n")
            with self.assertRaisesRegex(ValueError,"BUNDLED_VERSION"):
                package_all(client,downloads,site)
            self.assertEqual((downloads/"collector-release.json").read_bytes(),old_manifest)
            self.assertEqual((downloads/"releases/7/collector.py").read_bytes(),old_source)
            (client/"updater.py").write_bytes(b"BUNDLED_VERSION = 8\r\n")
            package_all(client,downloads,site)
            self.assertEqual(json.loads((downloads/"collector-release.json").read_bytes())["version"],8)
            self.assertEqual((downloads/"releases/7/collector.py").read_bytes(),old_source)
            self.assertEqual((downloads/"releases/8/updater.py").read_bytes(),b"BUNDLED_VERSION = 8\n")

    def test_deployment_keeps_previous_release_and_checks_all_current_downloads(self):
        site="https://board.example.com/codex-usage/"
        with TemporaryDirectory() as tmp:
            previous=Path(tmp)/"current"
            historical=previous/"app/downloads/releases/1"
            historical.mkdir(parents=True)
            (historical/"collector.py").write_bytes(b"old release")
            release=Path(tmp)/"release"
            release.mkdir()
            with patch.object(install,"CURRENT",previous), patch.object(install,"run"):
                downloads=install.build(release,site)
            self.assertEqual((downloads/"releases/1/collector.py").read_bytes(),b"old release")
            version=json.loads((downloads/"collector-release.json").read_bytes())["version"]
            visited=[]
            def fetch(url,timeout):
                relative=url.removeprefix(site)
                visited.append(relative)
                data=b'{"user":null}' if relative=="api/me" else (release/"app"/relative).read_bytes()
                response=io.BytesIO(data)
                response.geturl=lambda:url
                return response
            with patch.object(install,"urlopen",side_effect=fetch):
                install.health(site,downloads)
            self.assertCountEqual(visited,["api/me","downloads/codex-usage-client.zip","downloads/codex-usage-macos.zip",
                                           "downloads/collector-release.json",f"downloads/releases/{version}/collector.py",
                                           f"downloads/releases/{version}/updater.py"])

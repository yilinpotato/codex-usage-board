import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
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
                self.assertEqual(archive.namelist(),["安装同步.cmd"])
                script=archive.read("安装同步.cmd")
                self.assertNotIn(b"\n",script.replace(b"\r\n",b""))
                payload=json.loads(script.split(b"\r\n:CUB_FILES\r\n",1)[1])
                for name in manifest["files"]:
                    self.assertEqual(payload[name].encode(),(release/name).read_bytes())
                self.assertEqual(payload["server-url.txt"].strip(), site)
                self.assertTrue(payload["install.ps1"].startswith("\ufeff"))
                self.assertNotIn(".Save()",payload["install.ps1"])
                self.assertIn("previous-shortcuts",payload["install.ps1"])
            with ZipFile(mac) as archive:
                self.assertEqual(archive.namelist(),["安装同步.command"])
                self.assertIsNone(archive.testzip())
                entry = archive.getinfo("安装同步.command")
                self.assertEqual(entry.create_system, 3)
                self.assertEqual((entry.external_attr >> 16) & 0o777, 0o755)
                script = archive.read(entry)
                self.assertTrue(script.startswith(b"#!/bin/bash\n"))
                self.assertNotIn(b"\r", script)
                tokens=shlex.split(script.decode())
                files={tokens[i+4].split('/')[-1]:tokens[i+2]
                       for i,token in enumerate(tokens) if token=='printf'}
                self.assertEqual(files["server-url.txt"].strip(),site)
                for name in manifest["files"]:
                    self.assertEqual(files[name].encode(),(release/name).read_bytes())
                for helper in ("mac_setup.py", "install.sh", "run.sh"):
                    self.assertIn(helper,files)
                self.assertNotIn("write(SHORTCUTS",files["mac_setup.py"])

    def test_single_launcher_extracts_exact_files_then_cleans_up(self):
        # Substitute harmless probes for the OS installers. Never pair a real
        # device, create shortcuts or register a background task from a test.
        with TemporaryDirectory(prefix="board check ") as tmp:
            root=Path(tmp)
            client=root/"client"
            shutil.copytree(ROOT/"app/client",client,ignore=shutil.ignore_patterns("__pycache__"))
            (client/"install.ps1").write_text("""
param([switch]$ShowMenu)
if (-not $ShowMenu) {exit 4}
foreach ($name in @('collector.py','updater.py','server-url.txt')) {
    [IO.File]::Copy((Join-Path $PSScriptRoot $name),(Join-Path $env:FIXTURE_OUTPUT $name))
}
exit 0
""",encoding="utf-8-sig")
            (client/"macos/install.sh").write_text("""#!/bin/bash
set -eu
for file in collector.py updater.py server-url.txt; do
    cp "$(dirname "$0")/$file" "$FIXTURE_OUTPUT/$file"
done
""",encoding="utf-8")
            site="https://board.example.com/it's-a-$test/"
            windows,mac=package_all(client,root/"downloads",site)
            folder=root/"运行 & check!"
            folder.mkdir()
            with ZipFile(windows if os.name=='nt' else mac) as archive:
                launcher=Path(archive.extract(archive.namelist()[0],folder))
            env=dict(os.environ,TMPDIR=tmp,TEMP=tmp,TMP=tmp,FIXTURE_OUTPUT=tmp)
            command=(["cmd.exe","/d","/v:off","/c",launcher.name] if os.name=='nt'
                     else ["/bin/bash",launcher.name])
            result=subprocess.run(command,cwd=folder,env=env,input=b"\n",capture_output=True,timeout=30)
            self.assertEqual(result.returncode,0,(result.stdout,result.stderr))
            for name in ("collector.py","updater.py"):
                self.assertEqual((root/name).read_bytes(),(client/name).read_bytes().replace(b"\r\n",b"\n"))
            self.assertEqual((root/"server-url.txt").read_text().strip(),site)
            self.assertEqual(list(root.glob("CodexUsage*")),[])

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

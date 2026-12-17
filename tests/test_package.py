import hashlib
import io
import json
import os
from pathlib import Path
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

BASH = (Path(os.getenv("ProgramFiles", "C:/Program Files"))/"Git/bin/bash.exe"
        if os.name == "nt" else Path("/bin/bash"))


class ClientPackagesTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows PowerShell")
    def test_legacy_pause_and_cancel_never_start_a_sync(self):
        # A v1 device has no updater. Stop before any installation code and
        # isolate all possible integrations, including the Windows task name.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            device = root / "CodexUsageSync"
            device.mkdir()
            binding = device / "device.json"
            binding.write_bytes(b"fixture")
            source = (ROOT / "app/client/install.ps1").read_text(encoding="utf-8-sig")
            source = source.split("$existingTask = Get-CollectorTask", 1)
            mock = r"""
function Get-ScheduledTask {
    [CmdletBinding()]param($TaskName,$TaskPath)
    if ($TaskName -ne 'CodexUsageSync-fixture' -or $TaskPath -ne '\') {throw 'wrong task'}
    if (-not $bound) {return}
    $disabled = Test-Path -LiteralPath (Join-Path $installDir 'disabled')
    $action = @{Execute=$pythonw;Arguments=('"{0}" sync' -f $collector)}
    return @{Actions=@($action);State='Ready';Settings=@{Enabled=(-not $disabled)}}
}
function Disable-ScheduledTask {
    param($TaskName,$TaskPath)
    if ($TaskName -ne 'CodexUsageSync-fixture' -or $TaskPath -ne '\') {throw 'wrong task'}
    New-Item -ItemType File -Path (Join-Path $installDir 'disabled')
}
function Unregister-ScheduledTask {throw 'unexpected uninstall'}
"""
            code = source[0] + mock + "$existingTask = Get-CollectorTask" + source[1].split(
                "if (-not $bound -and -not $Server)", 1)[0] + "\nthrow 'unexpected install'"
            code = code.replace("[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value", "'fixture'")
            code = code.replace("HKCU:",tmp).replace(
                "[Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)", "$env:LOCALAPPDATA")
            script = root / "install.ps1"
            script.write_text(code, encoding="utf-8-sig")
            for flag, answer in (("-ShowMenu",b"6\nn\n"), ("-PauseSync",b""), ("-PauseSync",b""),
                                 ("-ShowMenu",b"\n"), ("-ShowMenu",b"5\n")):
                result = subprocess.run(["powershell.exe","-NoProfile","-ExecutionPolicy","Bypass","-File",
                                         str(script),flag], env=dict(os.environ,LOCALAPPDATA=tmp),
                                        cwd=root, input=answer, capture_output=True,timeout=20)
                self.assertEqual(result.returncode, 0, (result.stdout,result.stderr))
                self.assertEqual(binding.read_bytes(), b"fixture")
                self.assertEqual((device/"disabled").exists(), answer != b"6\nn\n")
            empty = root / "uninstalled"
            empty.mkdir()
            result = subprocess.run(["powershell.exe","-NoProfile","-ExecutionPolicy","Bypass","-File",
                                     str(script),"-PauseSync"], env=dict(os.environ,LOCALAPPDATA=str(empty)),
                                    cwd=empty, input=b"", capture_output=True,timeout=20)
            self.assertEqual(result.returncode, 0, (result.stdout,result.stderr))
            self.assertEqual(list(empty.iterdir()), [])

    @unittest.skipUnless(BASH.is_file(), "requires bash")
    def test_mac_legacy_menu_before_runtime_or_network(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            device = root / ".local/share/CodexUsageSync"
            device.mkdir(parents=True)
            binding = device / "device.json"
            binding.write_bytes(b"fixture")
            app = root / "Library/Application Support/CodexUsageSync"
            app.mkdir(parents=True)
            (app / "mac_setup.py").touch()
            (app / "run.sh").write_bytes(b'echo "$1" >> "$HOME/actions"\n')
            source = (ROOT / "app/client/macos/install.sh").read_text(encoding="utf-8")
            menu = source[source.index('root="$HOME'):source.index('mkdir -p "$root"')]
            script = menu.replace("-t 0", "1 == 1") + '\nexit 9\n'
            actions = []
            for args, answer, action in ((["--stop"],"","stop"), (["--stop"],"","stop"),
                                         ([],"5","stop"), ([],"6","uninstall"), ([],"",""), ([],"1","")):
                result = subprocess.run([str(BASH),"-c",script,"install.sh",*args],env=dict(os.environ,HOME=tmp),
                                        cwd=root,input=(answer+"\n").encode(),capture_output=True,timeout=10)
                self.assertEqual(result.returncode, 9 if answer=="1" else 0, result.stderr)
                if action:
                    actions.append(action)
                self.assertEqual((root/"actions").read_text().splitlines(), actions)
                self.assertEqual(binding.read_bytes(), b"fixture")
            empty = root / "uninstalled"
            empty.mkdir()
            result = subprocess.run([str(BASH),"-c",script,"install.sh","--stop"],
                                    env=dict(os.environ,HOME=str(empty)),cwd=empty,input=b"",
                                    capture_output=True,timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(empty.iterdir()), [])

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
            for package, suffix, folder, helpers in (
                (windows, ".cmd", ROOT/"app/client", ("install.ps1",)),
                (mac, ".command", ROOT/"app/client/macos", ("install.sh","mac_setup.py","run.sh")),
            ):
                launchers = ["安装同步"+suffix, "关闭同步"+suffix]
                with self.subTest(package=package.name), ZipFile(package) as archive:
                    self.assertIsNone(archive.testzip())
                    expected = ["README.md", *launchers, "src/server-url.txt",
                                *("src/"+name for name in (*manifest["files"], *helpers))]
                    self.assertCountEqual([name for name in archive.namelist() if name!="src/"], expected)
                    self.assertEqual(archive.read("src/server-url.txt").decode().strip(), site)
                    for name in manifest["files"]:
                        self.assertEqual(archive.read("src/"+name), (release/name).read_bytes())
                    for name in ["README.md", *helpers]:
                        path = folder / ("使用说明.md" if name=="README.md" else name)
                        data = archive.read(name if name=="README.md" else "src/"+name)
                        self.assertEqual(data.decode("utf-8-sig").replace("\r\n","\n"),
                                         path.read_text(encoding="utf-8-sig"))
                    for name in launchers:
                        script = archive.read(name)
                        self.assertLess(len(script), 2048)
                        self.assertNotIn(b"CUB_FILES", script)
                        self.assertNotIn(site.encode(), script)
                        if package == windows:
                            self.assertNotIn(b"\n", script.replace(b"\r\n",b""))
                        else:
                            entry = archive.getinfo(name)
                            self.assertEqual(entry.create_system, 3)
                            self.assertEqual((entry.external_attr >> 16) & 0o777, 0o755)
                            self.assertTrue(script.startswith(b"#!/bin/bash\n"))
                    if package == windows:
                        installer = archive.read("src/install.ps1")
                        self.assertTrue(installer.startswith(b"\xef\xbb\xbf"))
                        self.assertNotIn(b"\n", installer.replace(b"\r\n",b""))
                        self.assertNotIn(b".Save()", installer)
                        self.assertIn(b"previous-shortcuts", installer)
                    else:
                        for name in archive.namelist():
                            self.assertNotIn(b"\r", archive.read(name))
                        self.assertNotIn(b"write(SHORTCUTS", archive.read("src/mac_setup.py"))

    def test_launchers_call_separate_installer_with_the_right_action(self):
        # Package harmless probes. No real installer can run, even if the
        # launcher stops using the src directory in a future change.
        with TemporaryDirectory(prefix="board check ") as tmp:
            root = Path(tmp)
            client = root/"client"
            shutil.copytree(ROOT/"app/client",client,ignore=shutil.ignore_patterns("__pycache__"))
            (client/"install.ps1").write_text("""
param([switch]$ShowMenu,[switch]$PauseSync)
if ($ShowMenu -eq $PauseSync -or $args.Count) {exit 4}
$action = if ($PauseSync) {'stop'} else {'start'}
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'probe'),$action)
exit 0
""", encoding="utf-8-sig")
            (client/"macos/install.sh").write_bytes(b"""#!/bin/bash
set -eu
if [[ $# == 0 ]]; then action=start
elif [[ $# == 1 && "$1" == --stop ]]; then action=stop
else exit 4
fi
echo "$action" > "$(dirname "$0")/probe"
""")
            site = "https://board.example.com/it's-a-$test/"
            windows,mac = package_all(client,root/"downloads",site)
            systems = []
            if os.name == 'nt':
                systems.append((windows, ".cmd", ["cmd.exe","/d","/v:off","/c"]))
            if BASH.is_file():
                systems.append((mac, ".command", [str(BASH)]))
            for package, suffix, command in systems:
                folder = root/("运行 & check!"+suffix)
                with ZipFile(package) as archive:
                    archive.extractall(folder)
                for name, action in (("安装同步","start"), ("关闭同步","stop")):
                    with self.subTest(launcher=name+suffix):
                        result = subprocess.run([*command,name+suffix],cwd=folder,input=b"\n",
                                                capture_output=True,timeout=30)
                        self.assertEqual(result.returncode,0,(result.stdout,result.stderr))
                        self.assertEqual((folder/"src/probe").read_text().strip(), action)
                        self.assertEqual((folder/"src/server-url.txt").read_text().strip(), site)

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

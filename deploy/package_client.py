"""Build site-specific Windows and macOS installers and the shared collector update."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import shlex
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
from urllib.parse import urlsplit
from stat import S_IFREG
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


UPDATE_FILES = ("collector.py", "updater.py")
MANIFEST = "collector-release.json"


def read_sources(client):
    # Canonical bytes keep ZIP members and manifest hashes identical across build hosts.
    return {name: (client / name).read_bytes().replace(b"\r\n", b"\n") for name in UPDATE_FILES}


def bundled_version(source):
    versions = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "BUNDLED_VERSION" for t in node.targets):
            versions.append(ast.literal_eval(node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "BUNDLED_VERSION":
            versions.append(ast.literal_eval(node.value))
    if len(versions) != 1 or type(versions[0]) is not int or versions[0] < 1:
        raise ValueError("updater.py 需要一个正整数 BUNDLED_VERSION")
    return versions[0]


def replace_file(source, destination):
    # Windows antivirus sometimes holds a just-created archive for a short time.
    for attempt in range(6):
        try:
            os.replace(source, destination)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 5:
                raise
            time.sleep(.05 * 2**attempt)


def windows_installer(files):
    # The downloaded script is self-contained. PowerShell reads the trailing
    # JSON as data, never interpolating the board URL or download path as code.
    bootstrap = r"""@echo off
setlocal DisableDelayedExpansion
set "CUB_INSTALLER=%~f0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
 "$ErrorActionPreference='Stop'; $status=1;" ^
 "$base=[IO.Path]::GetTempPath(); $dir=Join-Path $base ('CodexUsage-'+[guid]::NewGuid().ToString('N'));" ^
 "$names=@('collector.py','updater.py','server-url.txt','install.ps1');" ^
 "try {" ^
 " $text=[IO.File]::ReadAllText($env:CUB_INSTALLER);" ^
 " $files=ConvertFrom-Json -InputObject (($text -split '(?m)^:CUB_FILES\r?\n',2)[1]);" ^
 " $null=New-Item -ItemType Directory -Path $dir;" ^
 " foreach($name in $names){[IO.File]::WriteAllText((Join-Path $dir $name),$files.$name)};" ^
 " & (Join-Path $dir 'install.ps1') -ShowMenu; $status=$LASTEXITCODE;" ^
 "} catch {Write-Host $_.Exception.Message} finally {" ^
 " foreach($name in $names){[IO.File]::Delete((Join-Path $dir $name))};" ^
 " if([IO.Directory]::Exists($dir)){[IO.Directory]::Delete($dir)}" ^
 "}; exit $status"
set "status=%errorlevel%"
pause
exit /b %status%
:CUB_FILES
"""
    payload = {name: data.decode("utf-8") for name, data in files.items()}
    return (bootstrap.replace("\n", "\r\n") + json.dumps(payload, ensure_ascii=False) + "\r\n").encode()


def mac_installer(archive, files):
    # Text literals are shell-quoted, including any special characters in the URL.
    script = """#!/bin/bash
set -euo pipefail
umask 077
stage="$(mktemp -d "${TMPDIR:-/tmp}/CodexUsage.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
"""
    for name, data in files.items():
        value = shlex.quote(data.decode("utf-8").replace("\r\n", "\n"))
        script += f"""printf '%s' {value} > "$stage/{name}"\n"""
    script += '/bin/bash "$stage/install.sh" "$@"\n'
    info = ZipInfo("安装同步.command")
    info.create_system = 3
    info.external_attr = (S_IFREG | 0o755) << 16
    archive.writestr(info, script.encode(), compress_type=ZIP_DEFLATED)


def package(client, destination, url, platform="windows", *, sources=None):
    site = urlsplit(url)
    if (site.scheme != "https" or not site.hostname or site.username or site.password
            or site.query or site.fragment or any(c.isspace() for c in url)):
        raise ValueError("请提供看板的完整 HTTPS 地址")
    if sources is None:
        sources = read_sources(client)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            address = (url.rstrip("/") + "/\n").encode()
            files = {**sources, "server-url.txt": address}
            if platform == "windows":
                installer = (client / "install.ps1").read_text(encoding="utf-8-sig")
                files["install.ps1"] = installer.replace("\n", "\r\n").encode("utf-8-sig")
                archive.writestr("安装同步.cmd", windows_installer(files))
            elif platform == "macos":
                folder = client / "macos"
                for name in ("mac_setup.py", "install.sh", "run.sh"):
                    files[name] = (folder / name).read_bytes()
                mac_installer(archive, files)
            else:
                raise ValueError(f"未知客户端平台 {platform}")
        temporary.chmod(0o644)
        replace_file(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def package_all(client, directory, url):
    sources = read_sources(client)
    version = bundled_version(sources["updater.py"])
    manifest = {"version": version, "files": {
        name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in sources.items()
    }}
    windows = directory / "codex-usage-client.zip"
    macos = directory / "codex-usage-macos.zip"
    directory.mkdir(parents=True, exist_ok=True)
    releases = directory / "releases"
    releases.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=directory) as tmp:
        stage = Path(tmp)
        package(client, stage / windows.name, url, sources=sources)
        package(client, stage / macos.name, url, platform="macos", sources=sources)
        release = releases / str(version)
        ready = stage / str(version)
        ready.mkdir(mode=0o755)
        ready.chmod(0o755)
        for name, data in sources.items():
            (ready / name).write_bytes(data)
            (ready / name).chmod(0o644)
        try:
            ready.rename(release)
        except OSError:
            if not release.is_dir():
                raise
            if any(not (release/name).is_file() or (release/name).read_bytes() != data
                   for name, data in sources.items()):
                raise ValueError(f"采集器版本 {version} 已发布。如需更新文件，请递增 BUNDLED_VERSION。") from None
        (stage / MANIFEST).write_bytes((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
        (stage / MANIFEST).chmod(0o644)
        # Publish the manifest last so readers can always fetch its versioned assets.
        for name in (windows.name, macos.name, MANIFEST):
            replace_file(stage / name, directory / name)
    return windows, macos


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--client", type=Path, default=root / "app/client")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--out", type=Path, help="仅生成 Windows 下载包（兼容原有命令）")
    target.add_argument("--out-dir", type=Path, default=root / "app/downloads", help="安装包和自动更新文件的下载目录")
    args = parser.parse_args()
    if args.out:
        package(args.client, args.out, args.url)
    else:
        package_all(args.client, args.out_dir, args.url)

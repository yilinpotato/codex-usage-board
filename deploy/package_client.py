"""Build site-specific Windows and macOS installers and the shared collector update."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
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


def mac_file(archive, name, data, executable=False):
    info = ZipInfo("Codex-Usage-macOS/" + name)
    info.create_system = 3
    info.external_attr = (S_IFREG | (0o755 if executable else 0o644)) << 16
    archive.writestr(info, data.replace(b"\r\n", b"\n"), compress_type=ZIP_DEFLATED)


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
            if platform == "windows":
                for name, data in sources.items():
                    archive.writestr(name, data)
                files = [client / "install.ps1", client / "使用说明.md",
                         *sorted(client.glob("*.cmd"))]
                for path in files:
                    data = path.read_bytes()
                    if path.suffix in (".cmd", ".ps1"):
                        data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                    archive.writestr(path.name, data)
                archive.writestr("server-url.txt", address)
            elif platform == "macos":
                folder = client / "macos"
                for name, data in sources.items():
                    mac_file(archive, name, data)
                files = [folder / "mac_setup.py", folder / "install.sh",
                         folder / "run.sh", folder / "使用说明.md"]
                files.extend(folder / (name + ".command") for name in
                             ("安装同步", "启动看板", "确认看板登录", "显示登录码", "停止同步", "卸载同步"))
                for path in files:
                    mac_file(archive, path.name, path.read_bytes(), path.suffix in (".command", ".sh"))
                mac_file(archive, "server-url.txt", address)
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

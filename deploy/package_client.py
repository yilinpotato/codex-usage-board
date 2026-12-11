"""Build site-specific Windows and macOS downloads."""
import argparse
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from stat import S_IFREG
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


def mac_file(archive, name, data, executable=False):
    info = ZipInfo("Codex-Usage-macOS/" + name)
    info.create_system = 3
    info.external_attr = (S_IFREG | (0o755 if executable else 0o644)) << 16
    archive.writestr(info, data.replace(b"\r\n", b"\n"), compress_type=ZIP_DEFLATED)


def package(client, destination, url, platform="windows"):
    site = urlsplit(url)
    if (site.scheme != "https" or not site.hostname or site.username or site.password
            or site.query or site.fragment or any(c.isspace() for c in url)):
        raise ValueError("请提供看板的完整 HTTPS 地址")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            address = (url.rstrip("/") + "/\n").encode()
            if platform == "windows":
                files = [client / "collector.py", client / "install.ps1", client / "使用说明.md",
                         *sorted(client.glob("*.cmd"))]
                for path in files:
                    archive.write(path, path.name)
                archive.writestr("server-url.txt", address)
            elif platform == "macos":
                folder = client / "macos"
                files = [client / "collector.py", folder / "mac_setup.py", folder / "install.sh",
                         folder / "run.sh", folder / "使用说明.md"]
                files.extend(folder / (name + ".command") for name in
                             ("安装同步", "启动看板", "确认看板登录", "显示登录码", "停止同步", "卸载同步"))
                for path in files:
                    mac_file(archive, path.name, path.read_bytes(), path.suffix in (".command", ".sh"))
                mac_file(archive, "server-url.txt", address)
            else:
                raise ValueError(f"未知客户端平台 {platform}")
        temporary.chmod(0o644)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def package_all(client, directory, url):
    windows = directory / "codex-usage-client.zip"
    macos = directory / "codex-usage-macos.zip"
    package(client, windows, url)
    package(client, macos, url, platform="macos")
    return windows, macos


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--client", type=Path, default=root / "app/client")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--out", type=Path, help="仅生成 Windows 下载包（兼容原有命令）")
    target.add_argument("--out-dir", type=Path, default=root / "app/downloads", help="两个平台的下载目录")
    args = parser.parse_args()
    if args.out:
        package(args.client, args.out, args.url)
    else:
        package_all(args.client, args.out_dir, args.url)

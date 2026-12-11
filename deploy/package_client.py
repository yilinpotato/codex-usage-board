"""Build the Windows download for one installation."""
import argparse
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile


def package(client, destination, url):
    site = urlsplit(url)
    if (site.scheme != "https" or not site.hostname or site.username or site.password
            or site.query or site.fragment or any(c.isspace() for c in url)):
        raise ValueError("请提供看板的完整 HTTPS 地址")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            files = [client / "collector.py", client / "install.ps1", client / "使用说明.md",
                     *sorted(client.glob("*.cmd"))]
            for path in files:
                archive.write(path, path.name)
            archive.writestr("server-url.txt", url.rstrip("/") + "/\n")
        temporary.chmod(0o644)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--client", type=Path, default=root / "app/client")
    parser.add_argument("--out", type=Path, default=root / "app/downloads/codex-usage-client.zip")
    args = parser.parse_args()
    package(args.client, args.out, args.url)

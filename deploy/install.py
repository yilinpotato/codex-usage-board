"""Install or upgrade a Codex Usage Board on a Debian or Ubuntu server."""
import argparse
from contextlib import contextmanager
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from package_client import MANIFEST, UPDATE_FILES, package_all


REPO = Path(__file__).resolve().parents[1]
APP = Path("/opt/codex-usage-board")
DATA = Path("/var/lib/codex-usage-board")
CURRENT = APP / "current"
USER = "codexboard"
UNIT = "codex-usage-board.service"
UNIT_FILE = Path("/etc/systemd/system") / UNIT
NGINX = Path("/etc/nginx/conf.d/codex-usage-board.conf")
WEBROOT = Path("/var/www/codex-usage-board-acme")
RENEW = Path("/etc/letsencrypt/renewal-hooks/deploy/60-codex-usage-board-nginx")
MARK = "# Managed by codex-usage-board"


def run(*args, output=False, **kwargs):
    return subprocess.run([str(arg) for arg in args], check=True, text=True,
                          stdout=subprocess.PIPE if output else None, **kwargs)


def active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def host_arg(value):
    host = value.lower().rstrip(".")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(host) > 253 or not re.fullmatch(rf"{label}(\.{label})+", host):
        raise argparse.ArgumentTypeError("请填写域名，例如 board.example.com")
    return host


def write_owned(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            tmp.chmod(mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def saved(path):
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file() or MARK.encode() not in path.read_bytes().splitlines()[:2]:
        raise RuntimeError(f"已有其他配置占用 {path}")
    return path.read_bytes()


def restore(path, data, mode=0o644):
    if data is None:
        path.unlink(missing_ok=True)
    else:
        write_owned(path, data, mode)


def link_current(release):
    temporary = APP / (".switch-" + secrets.token_hex(8))
    try:
        temporary.symlink_to(release, target_is_directory=True)
        os.replace(temporary, CURRENT)
    finally:
        temporary.unlink(missing_ok=True)


def service(port):
    current = CURRENT.as_posix()
    return f"""{MARK}
[Unit]
Description=Codex Usage Board
After=network.target

[Service]
User={USER}
Group={USER}
WorkingDirectory={current}/app
Environment=TOKEN_DB={DATA.as_posix()}/stats.sqlite
Environment=TOKEN_COOKIE_PATH=/codex-usage/
Environment=TOKEN_COOKIE_SECURE=1
Environment=PYTHONDONTWRITEBYTECODE=1
StateDirectory=codex-usage-board
StateDirectoryMode=0750
UMask=0077
ExecStartPre={current}/venv/bin/python server.py init
ExecStart={current}/venv/bin/python -m gunicorn --bind 127.0.0.1:{port} --workers 2 --threads 4 server:app
Restart=on-failure
RestartSec=3
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
""".encode()


def nginx_site(host, port, tls):
    http = f"""{MARK}
server {{
    listen 80;
    listen [::]:80;
    server_name {host};
    location ^~ /.well-known/acme-challenge/ {{ root {WEBROOT.as_posix()}; }}
    location / {{ return 301 https://{host}$request_uri; }}
}}
"""
    if tls:
        http += f"""
server {{
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name {host};
    ssl_certificate /etc/letsencrypt/live/{host}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{host}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    location = / {{ return 302 /codex-usage/; }}
    location = /codex-usage {{ return 301 /codex-usage/; }}
    location ^~ /codex-usage/ {{
        proxy_pass http://127.0.0.1:{port}/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 1m;
    }}
    location / {{ return 404; }}
}}
"""
    return http.encode()


def reload_nginx():
    run("nginx", "-t")
    if active("nginx"):
        run("systemctl", "reload", "nginx")
    else:
        run("systemctl", "start", "nginx")


def check_host_available(host):
    config = run("nginx", "-T", output=True).stdout
    for section in config.split("# configuration file ")[1:]:
        path, _, body = section.partition(":\n")
        if Path(path).resolve() == NGINX:
            continue
        body = re.sub(r"#[^\n]*", "", body)
        for names in re.findall(r"(?:^|[;{}\s])server_name\s+([^;{}]+);", body):
            if host in [n.strip("\"'").lower() for n in names.split()]:
                raise RuntimeError(f"{host} 已由 {path} 配置，请使用 --existing-proxy")
    renewal = Path(f"/etc/letsencrypt/renewal/{host}.conf")
    if renewal.exists() and str(WEBROOT) not in renewal.read_text() and not NGINX.exists():
        raise RuntimeError(f"{host} 已有证书续期配置，请使用 --existing-proxy")


def packages(proxy):
    wanted = ["python3-venv", "ca-certificates"]
    if not proxy:
        wanted.extend(["nginx", "certbot"])
    missing = []
    for pkg in wanted:
        result = subprocess.run(["dpkg-query","-W","-f=${Status}",pkg],
                                text=True, capture_output=True)
        if result.stdout != "install ok installed":
            missing.append(pkg)
    if missing:
        run("apt-get", "update")
        run("apt-get", "install", "-y", "--no-install-recommends", *missing,
            env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))


def prepare_user():
    import grp
    import pwd
    try:
        account = pwd.getpwnam(USER)
    except KeyError:
        run("useradd", "--system", "--user-group", "--home-dir", str(DATA),
            "--no-create-home", "--shell", "/usr/sbin/nologin", USER)
        account = pwd.getpwnam(USER)
    if (Path(account.pw_dir) != DATA or grp.getgrgid(account.pw_gid).gr_name != USER
            or account.pw_shell not in ("/sbin/nologin","/usr/sbin/nologin","/bin/false")):
        raise RuntimeError(f"已有不同用途的账户 {USER}")
    if DATA.is_symlink() or (DATA.exists() and DATA.stat().st_uid != account.pw_uid):
        raise RuntimeError(f"已有其他数据目录占用 {DATA}")
    DATA.mkdir(mode=0o750, exist_ok=True)
    os.chown(DATA,account.pw_uid,account.pw_gid)


def build(release, url):
    # The venv must be built at its final path because its scripts use absolute shebangs.
    app = release / "app"
    app.mkdir()
    for filename in ("server.py", "attribution.py"):
        shutil.copyfile(REPO / "app" / filename, app / filename)
    static_source = REPO / "app/static"
    (app / "static").mkdir()
    for asset in static_source.rglob("*"):
        dest = app / "static" / asset.relative_to(static_source)
        if asset.is_dir():
            dest.mkdir(exist_ok=True)
        else:
            shutil.copyfile(asset,dest)
    (release / "deploy").mkdir()
    shutil.copyfile(REPO / "deploy/first_admin.py", release / "deploy/first_admin.py")
    downloads = app / "downloads"
    old_releases = CURRENT / "app/downloads/releases"
    if old_releases.is_dir():
        # A sync may have read the previous manifest just before this deployment.
        shutil.copytree(old_releases, downloads / "releases")
    package_all(REPO / "app/client", downloads, url)
    run("/usr/bin/python3", "-m", "venv", release / "venv")
    run(release / "venv/bin/python", "-m", "pip", "install", "--disable-pip-version-check",
        "-r", REPO / "requirements.txt")
    run(release / "venv/bin/python", "-c", "import gunicorn, server", cwd=app)
    return downloads


def health(url, downloads=None):
    paths = []
    if downloads is not None:
        version = json.loads((downloads / MANIFEST).read_bytes())["version"]
        paths = ["codex-usage-client.zip", "codex-usage-macos.zip", MANIFEST,
                 *(f"releases/{version}/{name}" for name in UPDATE_FILES)]
    error = None
    for i in range(12):
        try:
            with urlopen(url + "api/me", timeout=5) as response:
                if response.geturl() != url + "api/me" or json.loads(response.read(1024)) != {"user": None}:
                    raise ValueError("健康检查返回异常")
            for relative in paths:
                path = downloads / relative
                download = url + "downloads/" + relative
                with urlopen(download, timeout=10) as response:
                    if (response.geturl() != download
                            or response.read(path.stat().st_size + 1) != path.read_bytes()):
                        raise ValueError(f"{relative} 与本次安装不一致")
            return
        except (OSError, ValueError) as exc:
            error = exc
            if i < 11:
                time.sleep(1)
    raise RuntimeError(f"{url} 未通过检查：{error}")


@contextmanager
def install_lock():
    import fcntl
    with open("/run/lock/codex-usage-board.lock","a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("另一个安装进程正在运行") from None
        yield


def install(args):
    url = "https://" + args.host + "/codex-usage/"
    old_unit = saved(UNIT_FILE)
    was_running = active(UNIT)
    if old_unit is None:
        query = subprocess.run(["systemctl","show","--property=FragmentPath","--value",UNIT],
                               capture_output=True,text=True)
        if query.returncode not in (0,4):
            raise RuntimeError(query.stderr.strip() or "无法检查 systemd 服务")
        other = query.stdout.strip()
        if other:
            raise RuntimeError(f"已有服务占用 {other}")
    if not (old_unit and was_running and f"--bind 127.0.0.1:{args.port} ".encode() in old_unit):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1",args.port))
            except OSError as exc:
                raise RuntimeError(f"端口 {args.port} 已被占用，请使用 --port 指定空闲端口") from exc
    if APP.is_symlink() or (APP.is_dir() and any(APP.iterdir()) and not (APP / ".managed").is_file()):
        raise RuntimeError(f"已有其他文件占用 {APP}")
    APP.mkdir(mode=0o755,exist_ok=True)
    (APP / ".managed").touch()
    releases = APP / "releases"
    releases.mkdir(exist_ok=True)
    previous = CURRENT.resolve() if CURRENT.is_symlink() else None
    if (previous and previous.parent != releases) or (CURRENT.exists() and not CURRENT.is_symlink()):
        raise RuntimeError(f"请检查 {CURRENT} 的目标")
    packages(args.existing_proxy)
    prepare_user()
    old_nginx = old_hook = None
    if not args.existing_proxy:
        old_nginx, old_hook = saved(NGINX), saved(RENEW)
        check_host_available(args.host)
    release = Path(tempfile.mkdtemp(prefix="release-",dir=releases))
    release.chmod(0o755)
    switched = changed_nginx = changed_hook = False
    was_enabled = subprocess.run(["systemctl","is-enabled","--quiet",UNIT]).returncode == 0
    try:
        downloads = build(release,url)
        link_current(release)
        switched = True
        write_owned(UNIT_FILE,service(args.port))
        run("systemctl", "daemon-reload")
        run("systemctl", "restart", UNIT)
        health(f"http://127.0.0.1:{args.port}/")
        if not args.existing_proxy:
            WEBROOT.mkdir(mode=0o755,parents=True,exist_ok=True)
            if old_nginx is None or f"server_name {args.host};".encode() not in old_nginx:
                write_owned(NGINX,nginx_site(args.host,args.port,False))
                changed_nginx = True
                reload_nginx()
            run("certbot", "certonly", "--webroot", "--webroot-path", WEBROOT,
                "--keep-until-expiring", "--cert-name", args.host, "-d", args.host,
                "--non-interactive", "--agree-tos", "--register-unsafely-without-email")
            write_owned(NGINX,nginx_site(args.host,args.port,True))
            changed_nginx = True
            reload_nginx()
            hook = f'#!/bin/sh\n{MARK}\n[ "$RENEWED_LINEAGE" = "/etc/letsencrypt/live/{args.host}" ] || exit 0\nsystemctl reload nginx\n'
            write_owned(RENEW,hook.encode(),0o755)
            changed_hook = True
            run("systemctl", "enable", "--now", "certbot.timer", "nginx")
        health(url,downloads)
        run("systemctl", "enable", UNIT)
        run("runuser", "-u", USER, "--", "env", f"TOKEN_DB={DATA}/stats.sqlite", "PYTHONDONTWRITEBYTECODE=1",
            release / "venv/bin/python", release / "deploy/first_admin.py", args.admin_name)
        print(f"看板已就绪  {url}")
    except (Exception,KeyboardInterrupt):
        if switched:
            if not was_enabled:
                subprocess.run(["systemctl","disable",UNIT],check=False)
            subprocess.run(["systemctl","stop",UNIT],check=False)
            if previous:
                link_current(previous)
            else:
                CURRENT.unlink(missing_ok=True)
            restore(UNIT_FILE,old_unit)
            run("systemctl","daemon-reload")
            try:
                if was_running:
                    run("systemctl","start",UNIT)
            finally:
                if changed_hook:
                    restore(RENEW,old_hook,0o755)
                if changed_nginx:
                    restore(NGINX,old_nginx)
                    reload_nginx()
        if CURRENT.resolve() != release:
            shutil.rmtree(release)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=host_arg, required=True)
    parser.add_argument("--admin-name", default="管理员")
    parser.add_argument("--port", type=int, default=18761)
    parser.add_argument("--existing-proxy", action="store_true", help="使用已配置好的 HTTPS 反向代理")
    parser.add_argument("--dry-run", action="store_true", help="查看配置，不修改服务器")
    args = parser.parse_args()
    args.admin_name = args.admin_name.strip()
    if not 1024 <= args.port <= 65535 or not 1 <= len(args.admin_name) <= 64 or any(ord(c)<32 for c in args.admin_name):
        parser.error("端口须为 1024 至 65535，管理员名称须为 1 至 64 个可见字符")
    if not args.existing_proxy:
        try:
            ipaddress.ip_address(args.host)
        except ValueError:
            pass
        else:
            parser.error("申请证书请使用域名")
    if args.dry_run:
        print(service(args.port).decode())
        if args.existing_proxy:
            print(f"已有 HTTPS 代理应将 /codex-usage/ 转发到 http://127.0.0.1:{args.port}/")
        else:
            print(nginx_site(args.host,args.port,True).decode())
        return
    if sys.platform != "linux" or os.geteuid() != 0 or sys.version_info < (3,10):
        parser.error("请在 Debian/Ubuntu 上以 root 使用 Python 3.10 或更新版本运行")
    os.umask(0o022)
    with install_lock():
        install(args)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.CalledProcessError, ValueError) as error:
        sys.exit(str(error))

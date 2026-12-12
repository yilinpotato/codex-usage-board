"""Install the current user's collector and LaunchAgent, or remove them."""
import argparse
from contextlib import contextmanager, suppress
import fcntl
import importlib.util
import os
from pathlib import Path
import plistlib
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time

HOME = Path.home()
ROOT = HOME / "Library/Application Support/CodexUsageSync"
DATA = HOME / ".local/share/CodexUsageSync"
SHORTCUTS = HOME / "Applications/Codex 额度看板"
LABEL = "io.github.codex-usage-board.sync"
PLIST = HOME / "Library/LaunchAgents" / (LABEL + ".plist")
DOMAIN = f"gui/{os.getuid()}"
JOB = DOMAIN + "/" + LABEL
LAUNCHERS = ("启动看板", "确认看板登录", "显示登录码", "停止同步", "卸载同步")


def write(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            tmp.chmod(mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


@contextmanager
def install_lock():
    if ROOT.is_symlink():
        raise RuntimeError("请检查程序目录，它应当是当前账户自己的文件夹。")
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (ROOT / ".install.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("另一个安装或卸载程序正在运行。") from None
        yield


def ca_bundle():
    # Apple's public roots also cover an isolated Python that lacks a default CA path.
    candidates = [os.environ.get("SSL_CERT_FILE"), "/etc/ssl/cert.pem",
                  ssl.get_default_verify_paths().cafile]
    for module, relative in (("certifi", "cacert.pem"), ("pip", "_vendor/certifi/cacert.pem")):
        spec = importlib.util.find_spec(module)
        if spec and spec.origin:
            candidates.append(Path(spec.origin).parent / relative)
    for source in candidates:
        if source and Path(source).is_file():
            try:
                if ssl.create_default_context(cafile=str(source)).cert_store_stats()["x509_ca"]:
                    return Path(source).resolve()
            except ssl.SSLError:
                pass
    raise RuntimeError("找不到可用的 HTTPS 根证书，请检查系统证书或指定 SSL_CERT_FILE。")


def agent_config():
    return {"Label": LABEL, "ProgramArguments": ["/bin/bash", str(ROOT / "run.sh"), "sync"],
            "EnvironmentVariables": {"HOME": str(HOME)}, "StartInterval": 900,
            "RunAtLoad": True, "ProcessType": "Background"}


def launchctl(*args, check=False):
    result = subprocess.run(["/bin/launchctl", *args], text=True, capture_output=True)
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"launchctl {args[0]} 未成功。{detail}")
    return result


def check_agent():
    if PLIST.is_symlink():
        raise RuntimeError(f"已有其他配置占用 {PLIST}")
    if PLIST.exists():
        with PLIST.open("rb") as handle:
            existing = plistlib.load(handle)
        if existing.get("Label") != LABEL or existing.get("ProgramArguments") != agent_config()["ProgramArguments"]:
            raise RuntimeError(f"已有其他配置占用 {PLIST}")
    elif launchctl("print", JOB).returncode == 0:
        raise RuntimeError("已有同名后台任务，请检查 LaunchAgents 配置。")


def stop_live_job():
    check_agent()
    if launchctl("print", JOB).returncode == 0:
        launchctl("bootout", JOB, check=True)


def configure_agent():
    previous = PLIST.read_bytes() if PLIST.exists() else None
    stop_live_job()
    write(PLIST, plistlib.dumps(agent_config()))
    if launchctl("print", DOMAIN).returncode:
        # With no Aqua login, launchd will load the plist at the next GUI login.
        print("已保存定时任务，登录 Mac 桌面后会自动运行。")
        result = subprocess.run(["/bin/bash", ROOT / "run.sh", "sync"])
        print("首次同步完成。" if not result.returncode else "首次同步尚未成功，登录桌面后会重试。")
        return
    try:
        launchctl("enable", JOB, check=True)
        launchctl("bootstrap", DOMAIN, str(PLIST), check=True)
    except RuntimeError:
        if previous is None:
            PLIST.unlink(missing_ok=True)
        else:
            write(PLIST, previous)
            launchctl("bootstrap", DOMAIN, str(PLIST))
        raise
    # RunAtLoad starts the first sync. Let longer initial history imports finish in the background.
    for _ in range(6):
        result = launchctl("print", JOB)
        last = re.search(r"last exit (?:code|status) = (\d+)", result.stdout)
        if last:
            print("首次同步完成。" if int(last[1]) == 0 else "首次同步尚未成功，15 分钟后会再试。")
            break
        time.sleep(0.5)
    else:
        print("首次同步已在后台启动。")


def install(source, server, codex_home):
    check_agent()
    source = source.resolve()
    collector = source / "collector.py"
    if not collector.is_file() and source.name == "macos" and source.parent.name == "client":
        collector = source.parent / "collector.py"
    files = {"collector.py": collector, "updater.py": collector.with_name("updater.py"),
             "mac_setup.py": source / "mac_setup.py", "run.sh": source / "run.sh"}
    for name in LAUNCHERS:
        filename = name + ".command"
        files[filename] = source / filename
    for path in files.values():
        if not path.is_file():
            raise RuntimeError(f"缺少 {path.name}，请完整解压下载包后运行。")
    settings = DATA / "device.json"
    if not settings.exists() and server is None:
        try:
            server = (source / "server-url.txt").read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            raise RuntimeError("请从自己的看板下载 Mac 安装包，里面含有服务器地址。") from None
        if not server:
            raise RuntimeError("安装包中的服务器地址为空。")
    ca = ca_bundle()
    write(ROOT / "python-path", (sys.executable + "\n").encode())
    write(ROOT / "ca-path", (str(ca) + "\n").encode())
    for name in ("collector.py", "updater.py", "mac_setup.py", "run.sh"):
        write(ROOT / name, files[name].read_bytes())
    if not settings.exists():
        command = [sys.executable, "-I", str(ROOT / "updater.py"), "pair", "--server", server]
        if codex_home:
            command.extend(["--codex-home", codex_home])
        pairing = subprocess.run(command, env=dict(os.environ, SSL_CERT_FILE=str(ca)))
        if pairing.returncode:
            raise RuntimeError("设备尚未绑定。处理上方提示后，再运行安装同步即可继续。")
    for name in LAUNCHERS:
        filename = name + ".command"
        write(SHORTCUTS / filename, (source / filename).read_bytes(), 0o700)
    # The first administrator confirms the shared Codex login in Terminal.
    # Later installs find the server's pinned account without asking again.
    scope = subprocess.run([sys.executable, "-I", str(ROOT / "updater.py"), "bind-account"],
                           env=dict(os.environ, SSL_CERT_FILE=str(ca)))
    if scope.returncode:
        print("共用账号尚未确认。管理员可登录共用账号后再次运行安装。")
    configure_agent()
    print(f"同步间隔为 15 分钟。启动看板和确认登录可在 Finder 中打开 {SHORTCUTS}。")


def stop():
    stop_live_job()
    PLIST.unlink(missing_ok=True)
    print("定时同步已停止。重新运行「安装同步.command」可恢复。")


def uninstall():
    print("卸载会清除本机绑定、待上传的用量记录、日志和已安装的客户端。")
    if input("要继续，请输入「卸载」：").strip() != "卸载":
        print("已取消。")
        return
    if DATA.is_symlink() or SHORTCUTS.is_symlink():
        raise RuntimeError("本机数据或快捷方式目录指向了其他位置，请先检查此链接。")
    stop()
    subprocess.run([sys.executable, "-I", str(ROOT / "updater.py"), "forget-local"], check=True)
    for name in ("queue.sqlite3", "queue.sqlite3-wal", "queue.sqlite3-shm", "queue.sqlite3-journal",
                 "sync.log", "sync.log.1", "sync.lock"):
        (DATA / name).unlink(missing_ok=True)
    for name in LAUNCHERS:
        (SHORTCUTS / (name + ".command")).unlink(missing_ok=True)
    for file in DATA.glob("queue-v2-*.sqlite3*"):
        if re.fullmatch(r"queue-v2-[a-f0-9]{64}\.sqlite3(?:-wal|-shm|-journal)?",file.name):
            file.unlink(missing_ok=True)
    update_cache = DATA / "collector-updates"
    if update_cache.is_dir() and not update_cache.is_symlink():
        shutil.rmtree(update_cache)
    for name in ("collector.py", "updater.py", "mac_setup.py", "run.sh", "ca-path", "python-path"):
        (ROOT / name).unlink(missing_ok=True)
    # Only the private interpreter directory created by install.sh is eligible for removal.
    runtimes = ROOT / "runtimes"
    if runtimes.is_dir() and not runtimes.is_symlink():
        for version in runtimes.glob("*"):
            if not version.is_symlink() and re.fullmatch(r"\d{8}-(x86_64|aarch64)", version.name):
                for build in version.glob("build.*"):
                    if build.is_dir() and not build.is_symlink():
                        shutil.rmtree(build)
                with suppress(OSError):
                    version.rmdir()
        with suppress(OSError):
            runtimes.rmdir()
    for path in (DATA, SHORTCUTS):
        with suppress(OSError):
            path.rmdir()
    print("本机客户端已卸载。如要使该设备已登录的浏览器退出，请在网页的设备列表撤销此设备。")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    setup = commands.add_parser("install")
    setup.add_argument("source", type=Path)
    setup.add_argument("--server")
    setup.add_argument("--codex-home")
    commands.add_parser("stop")
    commands.add_parser("uninstall")
    args = parser.parse_args()
    if sys.platform != "darwin":
        raise RuntimeError("请在 macOS 上运行。")
    os.umask(0o077)
    with install_lock():
        if args.action == "install":
            install(args.source, args.server, args.codex_home)
        elif args.action == "stop":
            stop()
        else:
            uninstall()


if __name__ == "__main__":
    try:
        main()
    except (OSError, EOFError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))

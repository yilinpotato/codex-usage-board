#!/bin/bash
set -euo pipefail
umask 077
[[ "$(uname -s)" == Darwin ]] || { echo '请在 Mac 上运行此安装包。' >&2; exit 1; }
[[ "$(id -u)" != 0 ]] || { echo '请用自己的 Mac 账户运行，无需 sudo。' >&2; exit 1; }
here="$(cd "$(dirname "$0")" && pwd)"
root="$HOME/Library/Application Support/CodexUsageSync"
if [[ "${1:-}" == --stop ]]; then
    if [[ ! -f "$root/run.sh" ]]; then
        echo '本机没有已安装的采集器。'
        exit 0
    fi
    exec /bin/bash "$root/run.sh" stop
fi
if [[ $# == 0 && -t 0 && -f "$HOME/.local/share/CodexUsageSync/device.json" && -f "$root/mac_setup.py" && -f "$root/run.sh" ]]; then
    plist="$HOME/Library/LaunchAgents/io.github.codex-usage-board.sync.plist"
    if [[ -f "$plist" ]]; then
        printf '%s\n' '定时同步已开启。' '1  更新并同步（回车）'
    else
        printf '%s\n' '定时同步已暂停。' '1  恢复同步'
    fi
    printf '%s\n' '2  打开看板' '3  确认浏览器登录' '4  显示登录码' '5  暂停同步，保留绑定' '6  卸载本机采集器' '0  退出'
    read -r -p '请选择：' choice
    case "$choice" in
        '') [[ -f "$plist" ]] || exit 0 ;;
        1) ;;
        2) exec /bin/bash "$root/run.sh" open ;;
        3) exec /bin/bash "$root/run.sh" approve ;;
        4) exec /bin/bash "$root/run.sh" login-code ;;
        5) exec /bin/bash "$root/run.sh" stop ;;
        6) exec /bin/bash "$root/run.sh" uninstall ;;
        *) echo '已取消。'; exit 0 ;;
    esac
fi
mkdir -p "$root"

probe() {
    [[ -x "$1" ]] || return 1
    "$1" -I -c 'import ctypes, sqlite3, ssl, sys; assert sys.version_info >= (3,10); __import__("compression.zstd" if sys.version_info >= (3,14) else "zstandard")' >/dev/null 2>&1
}

select_python() {
    local previous="" candidate
    if [[ -f "$root/python-path" ]]; then IFS= read -r previous < "$root/python-path" || true; fi
    for candidate in "$previous" "$(command -v python3 || true)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
        # Avoid opening Apple's developer tools installation dialog for its stub.
        if [[ "$candidate" == /usr/bin/python3 ]] && ! /usr/bin/xcode-select -p >/dev/null 2>&1; then continue; fi
        if probe "$candidate"; then
            "$candidate" -I -c 'import sys; print(sys.executable)'
            return
        fi
    done
    return 1
}

if ! python="$(select_python)"; then
    arch="$(uname -m)"
    if [[ "$(/usr/sbin/sysctl -in hw.optional.arm64 2>/dev/null || true)" == 1 ]]; then arch=arm64; fi
    # https://github.com/astral-sh/python-build-standalone/releases/tag/20261210
    case "$arch" in
        arm64) target=aarch64; hash=4c7cca8b18841a8eff308650f91a5655ec32671a09e8a15551f388aefc93f85e ;;
        x86_64) target=x86_64; hash=d1c2536b981cf825890ee90c5bcaedfd372fd459524c967d6527b9bb4622a9cd ;;
        *) echo "不支持此处理器 ($arch)。" >&2; exit 1 ;;
    esac
    builds="$root/runtimes/20261210-$target"
    mkdir -p "$builds"
    python=""
    for candidate in "$builds"/build.*/python/bin/python3; do
        if probe "$candidate"; then python="$candidate"; break; fi
    done
    if [[ -z "$python" ]]; then
        build="$(mktemp -d "$builds/build.XXXXXXXX")"
        # Only an incomplete runtime created by this invocation may be discarded.
        trap 'if [[ -n "${build:-}" ]]; then rm -rf "$build"; fi' EXIT
        url="https://github.com/astral-sh/python-build-standalone/releases/download/20261210/cpython-3.14.11%2B20261210-$target-apple-darwin-install_only_stripped.tar.gz"
        echo '正在下载本机专用 Python 运行环境（约 24 MB）……'
        /usr/bin/curl --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSL --retry 2 --connect-timeout 10 --max-time 180 -o "$build/archive.tgz" "$url" ||
            { echo '运行环境下载失败，请联网后重试。' >&2; exit 1; }
        actual="$(/usr/bin/shasum -a 256 "$build/archive.tgz")"
        [[ "${actual%% *}" == "$hash" ]] || { echo 'Python 下载校验失败，请重新安装。' >&2; exit 1; }
        /usr/bin/tar -xzf "$build/archive.tgz" -C "$build"
        rm "$build/archive.tgz"
        python="$build/python/bin/python3"
        probe "$python" || { echo 'Python 无法在此系统上运行，请确认系统版本。' >&2; exit 1; }
        build=""
    fi
fi
exec "$python" -I "$here/mac_setup.py" install "$here" "$@"

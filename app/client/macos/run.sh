#!/bin/bash
set -eu
umask 077
root="$HOME/Library/Application Support/CodexUsageSync"
python=""
IFS= read -r python < "$root/python-path"
[[ -x "$python" ]] || { echo 'Python 运行环境已移动，请从下载包重新运行「安装同步.command」。' >&2; exit 1; }
if [[ -z "${SSL_CERT_FILE:-}" && -f "$root/ca-path" ]]; then
    IFS= read -r cafile < "$root/ca-path"
    if [[ -r "$cafile" ]]; then export SSL_CERT_FILE="$cafile"; fi
fi
case "${1:-}" in
    stop|uninstall) exec "$python" -I "$root/mac_setup.py" "$1" ;;
    open|approve|login-code|sync|account) exec "$python" -I "$root/updater.py" "$1" ;;
    *) echo '请从启动器中选择一项操作。' >&2; exit 1 ;;
esac

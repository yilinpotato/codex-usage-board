#!/bin/bash
set -eu
runner="$HOME/Library/Application Support/CodexUsageSync/run.sh"
[[ -f "$runner" ]] || { echo '请先运行「安装同步.command」。'; exit 1; }
exec /bin/bash "$runner" login-code

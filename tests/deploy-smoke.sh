#!/usr/bin/env bash
# Run on a disposable Ubuntu machine. Installs Nginx and a local test certificate.
set -euo pipefail
if [[ "${WSL_DISTRO_NAME:-}" != CodexUsageBoard-Smoke-* && "${RUNNER_ENVIRONMENT:-}" != github-hosted ]]; then
    echo 'This test requires an isolated CodexUsageBoard-Smoke-* WSL instance or a GitHub-hosted runner.' >&2
    exit 2
fi
host=codex-board.example.test
sudo apt-get update -qq
sudo apt-get install -y -qq nginx python3-venv
sudo tee -a /etc/hosts <<< "127.0.0.1 $host" > /dev/null
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=$host" \
  -addext "subjectAltName=DNS:$host" -keyout /etc/nginx/board-test.key \
  -out /usr/local/share/ca-certificates/board-test.crt 2>/dev/null
sudo update-ca-certificates >/dev/null
sudo tee /etc/nginx/conf.d/board-test.conf >/dev/null <<'NGINX'
server {
    listen 443 ssl;
    server_name codex-board.example.test;
    ssl_certificate /usr/local/share/ca-certificates/board-test.crt;
    ssl_certificate_key /etc/nginx/board-test.key;
    location /codex-usage/ {
        proxy_pass http://127.0.0.1:18761/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
    }
}
NGINX
sudo nginx -t
sudo systemctl restart nginx
umask 077
log=$(mktemp)
trap 'rm -f "$log"' EXIT
for pass in 1 2; do
    if ! sudo env no_proxy="$host,localhost,127.0.0.1" python3 deploy/install.py \
        --host "$host" --existing-proxy --admin-name 'fixture' >"$log"; then
        echo "Installer failed on pass $pass" >&2
        exit 1
    fi
    sudo systemctl is-active --quiet codex-usage-board
    python3 - "$pass" "$log" <<'PY'
import sys
from pathlib import Path
assert ("管理员 fixture 的首次设备邀请码" in Path(sys.argv[2]).read_text()) == (sys.argv[1] == "1")
PY
done
curl --noproxy '*' -fsS "https://$host/codex-usage/api/me" | python3 -c 'import json,sys; assert json.load(sys.stdin) == {"user": None}'
sudo python3 -c 'import sqlite3; db=sqlite3.connect("/var/lib/codex-usage-board/stats.sqlite"); assert db.execute("select count(*) from users").fetchone()[0] == 1; assert db.execute("select count(*) from codes").fetchone()[0] == 1'

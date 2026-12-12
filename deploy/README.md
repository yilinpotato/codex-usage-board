# 部署

服务器需要 Python 3.10+、systemd，以及可用的 80 和 443 端口。下文以 `board.example.com` 为例。域名的 A 和 AAAA 记录都要指向实际能接收请求的服务器。

## 新域名

```sh
git clone https://github.com/yilinpotato/codex-usage-board
cd codex-usage-board
sudo python3 deploy/install.py --host board.example.com --admin-name '管理员'
```

脚本安装依赖、启动服务，用 Nginx 和 Let's Encrypt 配好 HTTPS，再校验网页接口和两个平台的下载包。首次成功时，终端会打印管理员的设备邀请码。打开 `https://board.example.com/codex-usage/`，下载并解压对应系统的采集器。Windows 运行 **安装同步.cmd**，Mac 运行 **安装同步.command**，然后输入这个码。邀请码有效期为 24 小时，请私下保存。

## 已有 HTTPS 网站

在负责该域名的 Nginx `server` 块中加入下面两段，然后运行 `sudo nginx -t && sudo systemctl reload nginx`。

```nginx
location = /codex-usage { return 301 /codex-usage/; }
location ^~ /codex-usage/ {
    proxy_pass http://127.0.0.1:18761/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

```sh
sudo python3 deploy/install.py --host board.example.com --existing-proxy --admin-name '管理员'
```

如果本机端口 18761 已被占用，使用 `--port` 指定空闲端口，并同步调整 Nginx 的 `proxy_pass`。已有反代模式沿用站点原来的证书和续期方式。

## 更新与备份

拉取新版后，按原参数再运行安装命令。成员、设备和历史记录保存在 `/var/lib/codex-usage-board/stats.sqlite`。服务状态可用 `systemctl status codex-usage-board` 查看。

首次绑定管理员设备前，先在这台电脑上登录要统计的共用 ChatGPT 账号，再按安装提示确认。已有看板升级后沿用之前绑定的账号。较早版本的成员用量如果缺少扣费账号，升级后将从统计中排除。

Windows 与 Mac 从本看板的 `downloads/collector-release.json` 检查采集器更新。发布修改过的采集器时，递增 `app/client/updater.py` 中的 `BUNDLED_VERSION`，再重新部署。旧版设备首次升级需手动运行新版安装程序。

如果服务器已经运行旧版 `codex-usage.service`，请先用 `systemctl cat codex-usage` 确认原程序目录、虚拟环境及 `TOKEN_DB`。备份原程序和 SQLite 数据库，在数据库副本上用新版 `server.py init` 验证迁移。将新版 `app/server.py`、`app/attribution.py` 和 `app/static/` 放回原程序目录，再用 `python3 deploy/package_client.py https://board.example.com/codex-usage/ --out-dir 原程序目录/downloads` 生成 Windows 与 macOS 下载包。沿用原服务和数据库，重启后检查 `/codex-usage/api/me` 和两个安装包，并用原来的设备登录确认成员还在。

管理员更换电脑且旧设备无法登录时，可以在服务器上重新领取设备邀请码。将「管理员」替换为原成员名称。

```sh
sudo -u codexboard env TOKEN_DB=/var/lib/codex-usage-board/stats.sqlite \
  /opt/codex-usage-board/current/venv/bin/python \
  /opt/codex-usage-board/current/deploy/first_admin.py --recover '管理员'
```

下面的命令会在当前目录创建一份 SQLite 一致性备份，包含成员和设备身份记录。请放在仅管理员可读的位置。

```sh
sudo python3 -c 'import os, sqlite3, time; os.umask(0o077); source=sqlite3.connect("file:/var/lib/codex-usage-board/stats.sqlite?mode=ro", uri=True); target=sqlite3.connect("board-backup-%s.sqlite" % time.time_ns()); source.backup(target); target.close(); source.close()'
```

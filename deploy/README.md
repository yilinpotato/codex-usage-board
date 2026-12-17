# 部署

服务器需要 Python 3.10+、systemd，以及可用的 80 和 443 端口。下文以 `board.example.com` 为例。域名的 A 和 AAAA 记录都要指向实际能接收请求的服务器。

## 新域名

```sh
git clone https://github.com/yilinpotato/codex-usage-board
cd codex-usage-board
sudo python3 deploy/install.py --host board.example.com --admin-name '管理员'
```

脚本安装依赖、启动服务，用 Nginx 和 Let's Encrypt 配好 HTTPS，再校验网页接口和两个平台的下载包。首次成功时，终端会打印管理员的设备邀请码。打开 `https://board.example.com/codex-usage/`，下载对应系统的采集器并完整解压。Windows 运行 **安装同步.cmd**，Mac 运行 **安装同步.command**，然后输入这个码。邀请码有效期为 24 小时，请私下保存。

v6 下载包顶层有 **安装同步**、**关闭同步**、`README.md` 和 `src/`。两个入口调用 `src/` 里的脚本，分发时请保留完整目录。双击 **关闭同步** 可直接暂停旧版，保留绑定。打开 **安装同步** 选 **1** 恢复，选 **6** 并确认卸载。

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

首次绑定管理员设备前，先在这台电脑上登录要统计的共用 ChatGPT 账号，再按安装提示确认。已有看板升级后沿用之前绑定的账号。

Windows 与 Mac 从 v2 起每 6 小时从本看板的 `downloads/collector-release.json` 检查更新。自动更新只更新采集程序，已解压的入口文件保持原样。v1 缺少账号校验字段，可能提示 `Shared-account mismatch`。下载新包并完整解压到新文件夹，打开 **安装同步** 选 **1** 即可升级并沿用原绑定。发布新版时同步更新 `BUNDLED_VERSION`、`COLLECTOR_VERSION` 和下载文件名中的版本号。

升级后可在 **设备接入** 查看上报的版本。v3 补录历史用量时优先看逐次请求的扣费账号。缺少账号时，只有会话由共用账号创建、同一请求相邻两条记录的用量完全相同、重置时间与共用账号实测值一致，才会标为「估算归属」并计入。信息冲突或不足就跳过。无需手动导入旧表。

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

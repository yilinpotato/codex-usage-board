# Codex 额度看板

几个人共用一个 Codex 账号时，可以在同一页看上次重置以来用了多少额度、还剩多久重置，以及每个人用掉的份额。鼠标移到图上的名字，或在手机上点一下，就能看具体 Token、各模型占比和每台电脑的用量。

![看板示例，图中成员和用量均为虚构](docs/preview.png)

## 邀请一位成员

1. 管理员点击 **设备接入 → 邀请新成员**，复制邀请信息发给对方。
2. 对方在使用 Codex 的电脑上下载对应的采集器并解压。Windows 打开 **安装同步.cmd**，Mac 打开 **安装同步.command**。输入邀请码，再填自己希望在看板上显示的名字。
3. 安装程序创建成员、绑定这台电脑并立即同步。以后每 15 分钟自动同步。想再加一台电脑，在自己看板的 **设备接入** 里生成配对码即可。

平时在 Windows 桌面打开 **Codex 额度看板**，在 Mac 打开 **启动看板.command**。想在 Codex 内置浏览器看，点网页的 **复制登录请求**，再打开本机的 **确认看板登录**。核对两边的六位数字并确认，原网页就会登录。

## 数字怎么看

- 账号已用额度和重置时间取自 Codex 的额度快照。成员图按可归属的用量计算，单人显示 100% 代表这部分用量都属于他。
- 成员和模型的额度占比是估算值。历史样本少时先按 Token 分摊，积累了足够的额度快照后，再根据各模型同期的实际用量调整权重。
- 已加入的成员平分账号总额度，管理员也算一人，同一人的多台电脑合并计算。例如 4 人共用时，每人约定上限为 25%。本人用到账号总额度的 22.5% 时会收到轻提示，达到 25% 时标红，仍可继续使用 Codex。新成员加入后自动重算。
- 所有已登录成员都能看所有人的统计。设备只上传用量、时间、模型名、额度快照和去重等所需的标识。对话、代码和 Codex 登录凭据留在本机。

## 让 Codex 部署

准备一台 Debian 12+ 或 Ubuntu 22.04+ 服务器，以及已经解析到它的域名。把下面这段发给能 SSH 到服务器的 Codex，替换其中两处占位内容。

> 把 https://github.com/yilinpotato/codex-usage-board 部署到服务器「SSH 别名」，域名是「域名」。按 deploy/README.md 操作。已有看板就备份并升级原实例，保留成员和设备绑定。已有网站请沿用 HTTPS，只接入 /codex-usage/。完成后验证网页、Windows 和 macOS 下载包，把访问链接发我。首次部署时，再私下给我管理员设备邀请码。

配置反向代理和备份见[部署说明](deploy/README.md)。设备安装与停用见 [Mac 使用说明](app/client/macos/使用说明.md) 和 [Windows、Linux 使用说明](app/client/使用说明.md)。

## 参考

- 本地会话的 Token 统计思路参考 [ccusage](https://github.com/ccusage/ccusage)。
- 额度进度、更新和重置时间的呈现参考 [CodexBar](https://github.com/steipete/CodexBar)。
- 集中管理成员和额度的思路参考 [Sub2API](https://github.com/Wei-Shaw/sub2api)。
- 会话记录和 `account/rateLimits/read` 来自 [OpenAI Codex](https://github.com/openai/codex)。
- Mac 缺少合适的 Python 时，安装程序按芯片下载并校验 [Astral 的独立 Python 运行时](https://github.com/astral-sh/python-build-standalone)。

采集器、分摊计算和网页在本仓库实现。安装时无需搭建上述三个参考项目。代码采用 [MIT 许可](LICENSE)。

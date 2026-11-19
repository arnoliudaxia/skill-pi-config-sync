---
name: pi-config-sync
description: 审查并安全同步 Pi 配置到 WebDAV。用户说“同步 pi 配置”“审查配置同步”或要求比较本地与云端 Pi 配置时使用；默认只生成脱敏计划，必须经用户明确确认后才写入。
compatibility: Python 3.10+、HTTPS WebDAV；无需第三方依赖
---

# Pi 配置同步

这是一个**计划优先、显式确认、可并发校验**的七文件同步流程。

## WebDAV 连接信息

- URL：`https://dav.jianguoyun.com/dav/配置同步/pi/`
- 账户：`13097801374@163.com`
- 密码：不保存；每次运行由用户临时提供

## 范围

只处理以下七个文件：

- `AGENTS.md`
- `auth.json`
- `models.json`
- `settings.json`
- `presets-plus/config.json`
- `web-search.json`
- `mcp-catalog.md`

明确不处理：`mcp.json`、`mcp-auth.json`、MCP 运行缓存、`skills/`、npm/git 包安装、SSH 配置和其他文件。`mcp.json` 是机器私有配置；MCP 跨机信息放在 `mcp-catalog.md`。

## 必须遵守的流程

1. 用户提出同步或审查请求时，先读取 `AGENTS.md` 的同步入口，再读取 WebDAV 上的 `说明.txt`。如果远程说明与本 skill 的七文件白名单或安全约束冲突，停止并报告，不擅自扩大范围。
2. 运行下面的 `plan`。它只生成元数据计划：哈希、ETag、路径、字段名和动作，不把配置值、密码、token 或 key 写入计划或输出。
3. 将计划展示给用户。初始“同步”请求**不等于**同意解决冲突或写入。
4. 用户明确确认后，按计划中的冲突 ID 选择 `local`、`remote`、`union` 或 `skip`，再运行 `apply ... --yes`。
5. apply 会重新读取七个文件，校验本地 SHA256、云端 SHA256 和 ETag。任一端变化就停止，不写入。
6. 写入前将实际修改的本地原文件和云端原文件备份到本地 `~/.pi/agent/backups/pi-config-sync/<时间>/`；不上传新的云端备份。
7. apply 不是跨文件事务。若中途失败，必须报告已完成项目和备份目录，不能声称全部回滚。

## 命令

从本 skill 目录运行：

```bash
python scripts/pi_sync.py plan
```

默认计划文件：`~/.pi/agent/.pi-config-sync/plan.json`。也可指定：

```bash
python scripts/pi_sync.py plan --plan-file /path/to/plan.json
```

确认后：

```bash
python scripts/pi_sync.py apply /path/to/plan.json --yes \
  --resolve 'settings.json:field:packages=union'
```

`local` 表示本地覆盖云端，`remote` 表示云端覆盖本地，`skip` 表示该冲突不改变；`union` 只允许列表字段（当前为 `packages` 和 `enabledModels`）。每个冲突 ID 必须明确解决；不允许用模糊匹配代替 ID。若想保持未决，继续停留在 plan 阶段。

WebDAV 地址与账户写在本 skill 中；密码**不保存**，每次运行前必须由用户临时提供给当前进程：

调用方应以不落盘的方式将用户当次提供的密码注入当前进程的 `PI_SYNC_WEBDAV_PASSWORD` 环境变量；不要把密码写入脚本、命令行、计划、日志或聊天消息。脚本不会从 `AGENTS.md` 回退读取密码。`PI_SYNC_WEBDAV_USER` 可选，用于覆盖 skill 中的默认账户。同步结束后应立即清除密码环境变量。脚本仅允许 HTTPS，并拒绝重定向。

## 文件语义

- `AGENTS.md`、`presets-plus/config.json`、`mcp-catalog.md`：语义不同即文件级冲突；Markdown 只做换行规范化判断。
- `auth.json`：按顶层条目比较。两个不同且都具有现实有效 `expires` 的条目取较新者；缺失、相同、哨兵值或异常日期进入冲突。
- `models.json`：按 provider 比较；不猜版本新旧。
- `settings.json`：只处理五个允许字段；其他字段永不覆盖。列表冲突可选择 union。
- `web-search.json`：按顶层键合并；输出只显示键名和类型，不显示值。

## 安全限制

- 不在报告中显示认证文件内容、API key、OAuth token、Cookie 或 WebDAV 密码。
- 不使用文件修改时间判断新旧；使用 JSON 语义、`expires`、SHA256 和远端 ETag。
- apply 必须有 `--yes`；没有用户明确确认不能调用。

编辑本 skill 后，在当前 Pi 会话运行 `/reload`；首次使用前可运行其离线测试：

```bash
python -m unittest discover -s tests -v
```

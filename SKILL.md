---
name: pi-config-sync
description: 审查并安全同步 Pi 配置到 WebDAV。用户说“同步 pi 配置”“审查配置同步”或要求比较本地与云端 Pi 配置时使用；计划会输出逐块可决策的脱敏差异，默认不写入，必须经用户明确确认后才 apply。
compatibility: Python 3.10+、HTTPS WebDAV；无需第三方依赖
---

# Pi 配置同步

这是一个**计划优先、细粒度差异决策、显式确认、可并发校验**的七文件同步流程。

计划会把差异拆成“差异块”（unit）：JSON 按最小可决策路径拆、Markdown 按行级 hunk 拆、整文件级差异单独成块。每块都有稳定 ID，可单独决定取本地、取云端、合并或保持不变。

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

1. 用户提出同步或审查请求时，直接读取 WebDAV 上的 `说明.txt`。如果远程说明与本 skill 的七文件白名单或安全约束冲突，停止并报告，不擅自扩大范围。
2. 运行 `plan`。它生成只含元数据的计划（哈希、ETag、差异块 ID、定位符、类型、方向），并把差异渲染成脱敏的细粒度视图。计划文件本身不含任何配置值。必要时用 `--diff-out` 存完整报告、`--decisions-out` 生成决策模板。
3. 把差异视图展示给用户，逐块让用户判断。初始“同步”请求**不等于**同意解决差异或写入。
4. 逐块决策：带建议的块（仅单侧存在的新增项、`auth.json` 中 `expires` 更新的条目）默认按建议执行，也可用 `--resolve` 推翻；没有建议的块必须用 `--resolve` / `--skip` / `--resolve-file` 明确决策。用户明确确认后再运行 `apply ... --yes`。
5. apply 会重新读取七个文件，校验本地 SHA256、云端 SHA256、ETag，并重新计算整份差异结构；任一端变化就停止，不写入。
6. 写入前将实际修改的本地原文件和云端原文件备份到本地 `~/.pi/agent/backups/pi-config-sync/<时间>/`；不上传新的云端备份。
7. apply 不是跨文件事务。若中途失败，必须报告已完成项目和备份目录，不能声称全部回滚。

## 命令

从本 skill 目录运行：

```bash
python scripts/pi_sync.py plan
```

默认计划文件：`~/.pi/agent/.pi-config-sync/plan.json`。常用选项：

```bash
python scripts/pi_sync.py plan --plan-file /path/to/plan.json   # 换计划路径
python scripts/pi_sync.py plan --no-values                     # 只显示差异位置与类型，不显示任何值
python scripts/pi_sync.py plan --max-lines 20 --max-units 200   # 放大屏幕视图
python scripts/pi_sync.py plan --diff-out diff.txt             # 另存完整脱敏差异报告
python scripts/pi_sync.py plan --decisions-out decisions.json  # 生成决策模板（建议已预填）
```

确认后（两种传决策方式，可混用）：

```bash
python scripts/pi_sync.py apply /path/to/plan.json --yes \
  --resolve 'models.json:json:/openai/baseURL=local' \
  --resolve 'settings.json:json:/packages=union' \
  --skip 'models.json:json:/openai/apiKey'
```

```json
{
  "models.json:json:/openai/models": "union",
  "AGENTS.md:text:2": "remote"
}
```

```bash
python scripts/pi_sync.py apply /path/to/plan.json --yes --resolve-file decisions.json
```

差异块 ID 形式：

- JSON：`<路径>:json:<JSON Pointer>`，例如 `models.json:json:/openai/models`；Pointer 中 `/` 写作 `~1`，`~` 写作 `~0`。
- Markdown：`<路径>:text:<序号>`，序号按文档顺序从 1 开始；块内带 `local_lines` / `remote_lines` 行区间。
- 整文件：`<路径>:file`。

决策语义：

- `local`：两端都取本地值；本地不存在该路径时等于删除云端该项。
- `remote`：两端都取云端值；云端不存在时等于删除本地该项。
- `union`：仅当两端都是数组时可用；按“本地在前、云端在后”去重合并。
- `skip`：该块保持两端各自原样（差异保留）。

块的粒度保证：不会出现父子重叠。当两端在同一位置结构不同（例如一边是对象、一边是字符串）时，该位置整体成块，由用户一次决定。文件内各块互相独立；任意组合都能算出确定结果。

WebDAV 地址与账户写在本 skill 中；密码**不保存**，每次运行前必须由用户临时提供给当前进程：

调用方应以不落盘的方式将用户当次提供的密码注入当前进程的 `PI_SYNC_WEBDAV_PASSWORD` 环境变量；不要把密码写入脚本、命令行、计划、日志或聊天消息。脚本不会从 `AGENTS.md` 回退读取密码。`PI_SYNC_WEBDAV_USER` 可选，用于覆盖 skill 中的默认账户。同步结束后应立即清除密码环境变量。脚本仅允许 HTTPS，并拒绝重定向。

## 文件语义

- `AGENTS.md`、`mcp-catalog.md`：先做换行规范化，再按行级 hunk 比较；每个 hunk 是一块可独立决策的差异。若各 hunk 选择不同来源，输出统一使用 `\n` 换行；若全部取同一侧，则原样保留该侧字节。
- `presets-plus/config.json`：整文件级比较，语义相同即无差异，不同则整体成一块。
- `auth.json`：按顶层条目成块（不把同一份 token 包拆散）。两端都有且 `expires` 都是现实有效值时取较新者作为建议；缺失、相同、哨兵值或异常日期没有建议，必须用户决策。
- `models.json`、`web-search.json`：按最小路径递归成块，例如 `models.json:json:/openai/apiKey` 与 `models.json:json:/openai/models` 分别决策。
- `settings.json`：只比较五个允许字段（`defaultProvider`、`defaultModel`、`packages`、`enabledModels`、`defaultThinkingLevel`），其他字段永不参与差异也永不被改写。

## 安全限制

- 计划文件和 apply 的输出不含配置值；apply 从当前快照重新计算字节，绝不从计划读取值。
- 屏幕差异视图默认脱敏：敏感键名（`key`、`apiKey`、`token`、`secret`、`password`、`credential`、`cookie`、`authorization`、`session`、`access`、`refresh`、`private*` 等）、形如令牌的字符串（≥32 位且同时含字母与数字，或 `eyJ` 开头的 JWT）、以及 Markdown 行内“密码/token：值”赋值，都只显示 `len=` 和 SHA256 前 8 位指纹。指纹足以判断两端是否相同，但不可逆。
- 需要完全不显示值时用 `--no-values`。本 skill 不提供“显示明文密钥”的开关；如确需人工比对具体值，请用户在本地编辑器里自行对比，不要把值贴进聊天或日志。
- 不使用文件修改时间判断新旧；使用 JSON 语义、`expires`、SHA256 和远端 ETag。
- apply 必须有 `--yes`；没有用户明确确认不能调用。

编辑本 skill 后，在当前 Pi 会话运行 `/reload`；首次使用前可运行其离线测试：

```bash
python -m unittest discover -s tests -v
```

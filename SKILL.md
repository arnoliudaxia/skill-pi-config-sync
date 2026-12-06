---
name: pi-config-sync
description: 审查并安全同步 Pi 配置到 WebDAV，默认还要只读对照 MCP 目录与本机配置。用户说“同步 pi 配置”“审查配置同步”或要求比较本地与云端 Pi 配置时使用；七文件计划输出逐块可决策的脱敏差异，默认不写入，必须经用户明确确认后才 apply；MCP 部署和连通性另行授权。
compatibility: Python 3.10+、HTTPS WebDAV；无需第三方依赖
---

# Pi 配置同步

这是一个两阶段流程：先按**计划优先、细粒度差异决策、显式确认、并发校验**同步七文件，再默认进行 MCP 目录与本机配置的必要只读审查。同步文件不等于 MCP 已部署或可用。

计划会把差异拆成“差异块”（unit）：JSON 按最小可决策路径拆、Markdown 按行级 hunk 拆、整文件级差异单独成块。每块都有稳定 ID，可单独决定取本地、取云端、合并或保持不变。

## WebDAV 连接信息

- URL：`https://dav.jianguoyun.com/dav/配置同步/pi/`
- 账户：`13097801374@163.com`
- 密码：不保存；每次运行由用户临时提供

## 范围

WebDAV 双向同步只处理以下七个文件：

- `AGENTS.md`
- `auth.json`
- `models.json`
- `settings.json`
- `presets-plus/config.json`
- `web-search.json`
- `mcp-catalog.md`

`mcp.json` 是机器私有配置，不参与 WebDAV 双向同步，但默认只读审查；跨机 MCP 信息放在 `mcp-catalog.md`。`mcp-auth.json`、MCP 运行缓存、`skills/`、SSH 配置和其他文件不纳入同步；安装或修改 MCP 不属于七文件流程。

## 第一阶段：七文件同步（必须遵守）

1. 用户提出同步或审查请求时，直接读取 WebDAV 上的 `说明.txt`。如果远程说明与本 skill 的七文件白名单或安全约束冲突，停止并报告，不擅自扩大范围。
2. 运行 `plan`。它生成只含元数据的计划（哈希、ETag、差异块 ID、定位符、类型、方向），并把差异渲染成脱敏的细粒度视图。计划文件本身不含任何配置值。必要时用 `--diff-out` 存完整报告、`--decisions-out` 生成决策模板。
3. 把差异视图展示给用户，逐块让用户判断。初始“同步”请求**不等于**同意解决差异或写入。
4. 逐块决策：带建议的块（仅单侧存在的新增项、`auth.json` 中 `expires` 更新的条目）默认按建议执行，也可用 `--resolve` 推翻；没有建议的块必须用 `--resolve` / `--skip` / `--resolve-file` 明确决策。用户明确确认后再运行 `apply ... --yes`。
5. apply 会重新读取七个文件，校验本地 SHA256、云端 SHA256、ETag，并重新计算整份差异结构；任一端变化就停止，不写入。
6. 写入前将实际修改的本地原文件和云端原文件备份到本地 `~/.pi/agent/backups/pi-config-sync/<时间>/`；不上传新的云端备份。
7. apply 不是跨文件事务。若中途失败，必须报告已完成项目和备份目录，不能声称全部回滚。

## 第二阶段：MCP 必要只读审查

同步审查期间，以拟采用的目录或现有 `mcp-catalog.md` 对照本机配置；目录更新后重新核对。只读审查无需安装或写入授权。目录不存在或冲突未决时标明受阻或暂定，不安装，不把下载目录称为 MCP 可用。

- 比较服务的语义身份而非仅名称，检查别名、重名、版本、transport、参数、环境变量名、本机路径适配和启用状态；身份不确定时标明待确认。按服务报告：匹配、本机缺失、本机独有、配置差异、目录过时；必要时说明不确定或多项并存。本机独有不删除，目录中存在也不自动安装。
- 只读检查用户级 `~/.pi/agent/mcp.json`；明确忽略项目级 `.pi/mcp.json`，不读取、不合并、不报告其内容。注明配置来源和有效配置的不确定性；扩展可能注册或替换 MCP 实现，单靠文件不能断言会话有效配置。名称中的 `-` 与 `_` 视为同名。
- 读取敏感配置时用程序解析并按白名单输出必要的非敏感字段或差异，绝不输出原文；参数、路径、URL 等先安全过滤，不能保证安全则只报告差异或存在性。环境变量和凭据只报告存在与否，不显示值，包括 URL 中可能含 secret 的参数；环境变量存在性须注明检查的作用域（如当前进程），不能推断其他进程或服务的环境。不要执行配置中的命令或变量插值。
- `mcp-auth.json` 和运行缓存默认不读取；确有必要时须独立授权，且只核查文件存在性，不纳入同步。文件或变量存在不能证明服务可用；不得擅自启动、连接、登录或运行会触发连接的检查（包括 `pi mcp list`）。连通性验证需单独授权。
- 目录仅记录跨机信息，不记录本机状态、路径或凭据。提出目录变更须经用户确认，并针对新差异重新 `plan`、展示并确认后才 `apply`，不能沿用旧计划。
- 本机重建或修改 `mcp.json`、安装 MCP，以及可能影响工具引用的重命名，均须独立明确授权；先列出范围和计划，写入前备份并检查并发变化，变化则停止。失败时报告已完成部分及备份，不假称全部回滚。外部修改服务配置后提示用户在会话中运行 `/reload`。
- **`mcp.json` 格式**：所有服务条目必须放在顶层 `"mcpServers"` 对象内（与主流 MCP 客户端一致，见 pi docs `docs/mcp.md`），可加 `"$schema": "https://pi.dev/schemas/mcp.schema.json"` 便于编辑器校验。`mcp-catalog.md` 中的「模板」是**单条目片段**，不是整文件结构——部署时把片段放进 `mcpServers`，严禁把服务条目直接写在文件顶层：Pi 对顶层未知字段静默忽略，不会报错但服务不会连接，排查困难。写入后必须用程序解析校验 JSON 并确认条目都在 `mcpServers` 内。

总结分别报告**目录同步、只读审查、部署、连通性验证**的状态（包括未执行、暂定或受阻及原因），不以其中一项代替其他项。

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
- **固定排除（顶层键）**：`EXCLUDED_JSON_KEYS` 里的条目不参与差异计算、不进计划、不被同步覆盖，两端各自保留原值；当前为 `auth.json` 的 `kimi*` 条目。计划视图会标出被排除的条目名（只列键名，不含值）；被排除的条目永远不需要 `--resolve`。
- **固定排除（包）**：`EXCLUDED_PACKAGES` 按文件和数组字段配置；当前只排除 `settings.json` → `packages` 中的 `npm:@companion-ai/feynman`。支持字符串及 `{ "source": "npm:@companion-ai/feynman", ... }` 对象，也识别该 source 的非空 `@版本/标签/范围` 后缀。严格按包名、大小写匹配，不把相似前缀、其他 scope、git/本地路径或 `name` 字段猜作同包。整个排除条目（含版本、资源过滤等配置）不参与比较、差异块或值展示，不从一端上传/复制到另一端，不被覆盖或删除；`local` / `remote` / `union` 只处理普通包，再保留每端自己的排除条目及其顺序，`skip` 完全保留原样。由于 WebDAV 写入整个 JSON 文件，更新普通字段时仍会重新序列化目标端已有的排除条目，而非从来源端带入。包内容不写入计划；完整文件 SHA256/ETag 仍参与并发校验，因此只修改排除条目也会使旧计划失效。
- `models.json`、`web-search.json`：按最小路径递归成块，例如 `models.json:json:/openai/apiKey` 与 `models.json:json:/openai/models` 分别决策。
- `settings.json`：只比较五个允许字段（`defaultProvider`、`defaultModel`、`packages`、`enabledModels`、`defaultThinkingLevel`），其他字段永不参与差异也永不被改写。即使文件单边缺失也按允许字段处理，不整体复制文件；被排除包不会随文件创建带入。包比较将缺失字段、空数组和仅含排除包的数组视为相同的空普通包集合；普通包仍按原数组顺序及完整 JSON 值比较、union 去重（不按包名折叠不同版本/对象）。选择空集合可能写入 `packages: []`。保留排除包时若决策会把该字段替换为非数组，则安全拒绝写入。排除条目尽量保留原数组索引，普通包数量变化时位置可能相应移动，但排除条目之间的顺序和全部配置不变。修改脚本后应重新生成计划，不沿用旧计划。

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
